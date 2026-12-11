"""
Pre-match feature builder and ML inference for upcoming fixtures.

Uses historical completed fixtures only (anti-leakage). v2 requires Elo/rank
state built from fixture history; ranking lookup is cached per predictor run.
"""
from __future__ import annotations

import logging
import pickle
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.src.app.ml.datasets.dataset_builder import (
    DATASET_COLUMNS,
    LegacyMatchRow,
    MISSING_RANK_VALUE,
    V2_DATASET_COLUMNS,
    PlayerHistoryItem,
    _days_since_last_match,
    _h2h_key,
    _matches_last_14_days,
    _normalise_surface,
    _surface_h2h_key,
    _win_rate_last_n,
    build_historical_ranking_lookup,
    clean_dataset_dataframe,
    clean_dataset_dataframe_v2,
    load_legacy_match_rows,
)
from backend.src.app.ml.datasets.elo_builder import EloTracker
from backend.src.app.ml.datasets.odds_builder import FixtureOddsRecord, match_winner_rows_from_record
from backend.src.app.ml.datasets.ranking_history import HistoricalRankingLookup
from backend.src.app.ml.prediction.data_sufficiency import assess_data_sufficiency
from backend.src.app.ml.model_versioning import (
    ATP_DATA_DIR,
    MATCH_MAPPING_PATH,
    MODEL_VERSIONS,
    ModelVersion,
    PROCESSED_DATA_DIR,
    REPORTS_DIR,
    select_training_dataset_path,
)
from backend.src.entity import MatchPrediction, NextFixture

logger = logging.getLogger(__name__)

DEFAULT_MODEL_NAME = "logistic_regression"
ATP_DEFAULTS: dict[str, Any] = {
    "atp_match_found": 0,
    "player_1_atp_rank": MISSING_RANK_VALUE,
    "player_2_atp_rank": MISSING_RANK_VALUE,
    "atp_rank_diff": 0,
    "player_1_atp_rank_points": 0,
    "player_2_atp_rank_points": 0,
    "atp_rank_points_diff": 0,
    "player_1_age": 0.0,
    "player_2_age": 0.0,
    "age_diff": 0.0,
    "player_1_height": 0.0,
    "player_2_height": 0.0,
    "height_diff": 0.0,
    "player_1_hand": "unknown",
    "player_2_hand": "unknown",
    "atp_surface": "unknown",
    "atp_tourney_level": "unknown",
    "atp_round": "unknown",
    "atp_best_of": 3,
}
ODDS_FEATURE_COLUMNS = (
    "avg_player_1_odds",
    "avg_player_2_odds",
    "avg_market_prob_player_1",
    "avg_market_prob_player_2",
    "avg_bookmaker_margin",
    "odds_bookmaker_count",
)


MISSING_FEATURE_POLICY_ZERO = "zero"
MISSING_FEATURE_POLICY_IMPUTE = "impute"


def missing_feature_policy() -> str:
    """Configured fill policy for feature columns unavailable at serving time."""
    from backend.src.app.core.config import get_settings

    raw = str(getattr(get_settings(), "match_winner_missing_feature_policy", "") or "").strip().lower()
    return MISSING_FEATURE_POLICY_IMPUTE if raw == MISSING_FEATURE_POLICY_IMPUTE else MISSING_FEATURE_POLICY_ZERO


def fill_missing_feature_columns(
    cleaned: pd.DataFrame,
    missing_columns: list[str],
    *,
    policy: str = MISSING_FEATURE_POLICY_ZERO,
) -> pd.DataFrame:
    """Add the feature columns the model expects but serving could not build.

    ``zero``   -> integer 0 everywhere (legacy). For the v4 artifact this means
                  age/height/best_of = 0 and an all-zero one-hot vector, values
                  never seen in training.
    ``impute`` -> NaN (``None`` for categoricals), so the artifact's own
                  imputers produce the training-time defaults. A match-found
                  flag is 0 because no enrichment row was matched.
    """
    if not missing_columns:
        return cleaned
    if policy != MISSING_FEATURE_POLICY_IMPUTE:
        for column in missing_columns:
            cleaned[column] = 0
        return cleaned

    from backend.src.app.ml.training.train_baseline import CATEGORICAL_FEATURES

    for column in missing_columns:
        if column.endswith("_match_found"):
            cleaned[column] = 0
        elif column in CATEGORICAL_FEATURES:
            cleaned[column] = pd.Series([None] * len(cleaned), index=cleaned.index, dtype=object)
        else:
            cleaned[column] = float("nan")
    return cleaned


def serving_unavailable_feature_columns(model_version: str) -> list[str]:
    """Training feature columns that serving never builds from real data.

    Static mirror of ``_clean_features`` (no artifact is loaded, so it is safe
    on read paths): the columns a model of this version may have been trained
    on, minus the columns ``_clean_features`` keeps. ``ATP_DEFAULTS`` are set
    on the raw row but dropped by the cleaning step, so these columns reach
    the model only through ``fill_missing_feature_columns``. An artifact
    trained on fewer columns can miss only a subset of them.
    """
    from backend.src.app.ml.training.train_baseline import allowed_feature_columns

    if model_version in {"v2", "v3", "v4"}:
        built = set(V2_DATASET_COLUMNS)
    else:
        built = set(DATASET_COLUMNS)
    if model_version in {"v3", "v4"}:
        built.update(ODDS_FEATURE_COLUMNS)
    trained = _trained_feature_columns(model_version)
    return [
        column
        for column in allowed_feature_columns(model_version)
        if column not in built and (trained is None or column in trained)
    ]


@lru_cache(maxsize=8)
def _trained_feature_columns(model_version: str) -> frozenset[str] | None:
    """Feature del modello pubblicato (`features_used` nel file metriche), senza caricare il pkl.

    None se il file manca o non le elenca: allora si assume l'elenco completo.
    """
    try:
        data = json.loads((Path(REPORTS_DIR) / MODEL_VERSIONS[model_version].metrics_filename).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - lettura facoltativa, mai bloccare il serving
        return None
    used = data.get("features_used")
    return frozenset(used) if isinstance(used, list) and used else None


CALIBRATION_METHODS = ("platt", "isotonic")


def calibration_artifacts_dir() -> Path:
    return Path(REPORTS_DIR) / "calibration" / "artifacts"


def _calibration_settings() -> tuple[bool, str, int | None]:
    from backend.src.app.core.config import get_settings

    settings = get_settings()
    method = str(getattr(settings, "match_winner_calibration_method", "") or "").strip().lower()
    if method not in CALIBRATION_METHODS:
        method = "platt"
    run_id = getattr(settings, "match_winner_calibration_run_id", None)
    return bool(getattr(settings, "match_winner_apply_calibration", False)), method, run_id


@lru_cache(maxsize=8)
def _load_calibrator(
    model_version: str,
    model_name: str,
    method: str,
    run_id: int | None,
    artifacts_dir: str,
) -> dict[str, Any] | None:
    """Saved calibrator payload for exactly this model, or None.

    Files are ``calibration_run_<id>_<version>_<model>_<method>.pkl`` written by
    the calibration job. With ``run_id`` None the highest run id wins. A
    calibrator is never borrowed from a different model_name.
    """
    pattern = re.compile(
        rf"^calibration_run_(\d+)_{re.escape(model_version)}_{re.escape(model_name)}_{re.escape(method)}\.pkl$"
    )
    directory = Path(artifacts_dir)
    if not directory.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    for path in directory.iterdir():
        match = pattern.match(path.name)
        if match and (run_id is None or int(match.group(1)) == run_id):
            candidates.append((int(match.group(1)), path))
    if not candidates:
        return None
    found_run_id, path = max(candidates)
    try:
        with path.open("rb") as handle:
            payload = pickle.load(handle)
    except Exception:  # noqa: BLE001 - a broken artifact must not break serving
        logger.exception("Calibrator artifact unreadable: %s", path)
        return None
    if not isinstance(payload, dict) or payload.get("calibrator") is None:
        return None
    return {"calibrator": payload["calibrator"], "method": method, "run_id": found_run_id}


def apply_saved_calibration(
    prob_raw: float,
    *,
    model_version: str,
    model_name: str,
) -> tuple[float, str]:
    """Calibrated probability and a warning tag ("calibration_applied:..." or "calibration_unavailable:...").

    Only called when ``match_winner_apply_calibration`` is on.
    """
    from backend.src.app.ml.training.calibration import apply_calibrator

    _enabled, method, run_id = _calibration_settings()
    loaded = _load_calibrator(model_version, model_name, method, run_id, str(calibration_artifacts_dir()))
    if loaded is None:
        return prob_raw, f"calibration_unavailable:{model_version}/{model_name}/{method}"
    calibrated = float(apply_calibrator(method, loaded["calibrator"], np.asarray([prob_raw], dtype=float))[0])
    calibrated = min(max(calibrated, 0.0), 1.0)
    return calibrated, f"calibration_applied:{method}:run{loaded['run_id']}"


def _ensure_logistic_regression_compat(obj: Any) -> bool:
    """Patch missing attrs on legacy pickled LogisticRegression objects."""
    if obj.__class__.__name__ != "LogisticRegression":
        return False

    patched = False
    defaults = {
        # Required by newer sklearn predict/predict_proba code paths.
        "multi_class": "auto",
    }
    for attr_name, default_value in defaults.items():
        if not hasattr(obj, attr_name):
            setattr(obj, attr_name, default_value)
            patched = True
    return patched


def _patch_artifact_for_runtime_compat(artifact: dict[str, Any]) -> None:
    """Best-effort compatibility patch for loaded model artifacts."""
    pipeline = artifact.get("pipeline")
    if pipeline is None:
        return

    # Try direct estimator first.
    if _ensure_logistic_regression_compat(pipeline):
        return

    # sklearn Pipeline stores fitted steps in named_steps.
    named_steps = getattr(pipeline, "named_steps", None)
    if not named_steps:
        return
    for step in named_steps.values():
        _ensure_logistic_regression_compat(step)


@dataclass
class PreMatchFeatureBuilder:
    """Rolling player/H2H/Elo/rank state from completed historical matches."""

    player_history: dict[int, list[PlayerHistoryItem]] = field(default_factory=dict)
    h2h: dict[tuple[int, int], dict[int, int]] = field(default_factory=dict)
    surface_h2h: dict[tuple[int, int, str], dict[int, int]] = field(default_factory=dict)
    elo_tracker: EloTracker = field(default_factory=EloTracker)
    ranking_lookup: HistoricalRankingLookup | None = None

    @classmethod
    def from_db(cls, db: Session, model_version: ModelVersion = "v2") -> PreMatchFeatureBuilder:
        builder = cls()
        matches = load_legacy_match_rows(db)
        builder._ingest_history(matches)
        if model_version in {"v2", "v3", "v4"}:
            try:
                base_path = select_training_dataset_path(PROCESSED_DATA_DIR, version=model_version)
            except FileNotFoundError:
                try:
                    base_path = (
                        select_training_dataset_path(PROCESSED_DATA_DIR, version="v2")
                        if model_version in {"v3", "v4"}
                        else None
                    )
                except FileNotFoundError:
                    base_path = None
            builder.ranking_lookup = build_historical_ranking_lookup(
                ATP_DATA_DIR,
                MATCH_MAPPING_PATH,
                base_dataset_path=base_path,
            )
        return builder

    def _ingest_history(self, matches: list[LegacyMatchRow]) -> None:
        for match in matches:
            player_1_won = match.target_player_1_win == 1
            player_2_won = not player_1_won
            self.player_history.setdefault(match.player_1_id, []).append(
                PlayerHistoryItem(
                    match_date=match.match_date,
                    surface=match.surface,
                    won=player_1_won,
                )
            )
            self.player_history.setdefault(match.player_2_id, []).append(
                PlayerHistoryItem(
                    match_date=match.match_date,
                    surface=match.surface,
                    won=player_2_won,
                )
            )

            pair_key = _h2h_key(match.player_1_id, match.player_2_id)
            self.h2h.setdefault(pair_key, {})
            winner_id = match.player_1_id if player_1_won else match.player_2_id
            self.h2h[pair_key][winner_id] = self.h2h[pair_key].get(winner_id, 0) + 1

            surface_key = _surface_h2h_key(
                match.player_1_id,
                match.player_2_id,
                match.surface,
            )
            self.surface_h2h.setdefault(surface_key, {})
            self.surface_h2h[surface_key][winner_id] = (
                self.surface_h2h[surface_key].get(winner_id, 0) + 1
            )

            self.elo_tracker.record_match(
                match.player_1_id,
                match.player_2_id,
                match.surface,
                player_1_won,
            )

    def build_feature_row(
        self,
        *,
        event_key: int,
        match_date: date,
        surface: str | None,
        player_1_id: int,
        player_2_id: int,
        model_version: ModelVersion,
        odds: Any = None,
    ) -> tuple[dict[str, Any], list[str], bool]:
        normalised_surface = _normalise_surface(surface)
        player_1_history = self.player_history.get(player_1_id, [])
        player_2_history = self.player_history.get(player_2_id, [])
        h2h_wins = self.h2h.get(_h2h_key(player_1_id, player_2_id), {})
        surface_wins = self.surface_h2h.get(
            _surface_h2h_key(player_1_id, player_2_id, normalised_surface),
            {},
        )

        row: dict[str, Any] = {
            "match_id": event_key,
            "match_date": match_date,
            "surface": normalised_surface,
            "player_1_id": player_1_id,
            "player_2_id": player_2_id,
            "player_1_last_5_win_rate": _win_rate_last_n(player_1_history, 5),
            "player_2_last_5_win_rate": _win_rate_last_n(player_2_history, 5),
            "player_1_last_10_win_rate": _win_rate_last_n(player_1_history, 10),
            "player_2_last_10_win_rate": _win_rate_last_n(player_2_history, 10),
            "player_1_surface_last_10_win_rate": _win_rate_last_n(
                player_1_history,
                10,
                surface=normalised_surface,
            ),
            "player_2_surface_last_10_win_rate": _win_rate_last_n(
                player_2_history,
                10,
                surface=normalised_surface,
            ),
            "player_1_matches_last_14_days": _matches_last_14_days(
                player_1_history,
                match_date,
            ),
            "player_2_matches_last_14_days": _matches_last_14_days(
                player_2_history,
                match_date,
            ),
            "player_1_days_since_last_match": _days_since_last_match(
                player_1_history,
                match_date,
            ),
            "player_2_days_since_last_match": _days_since_last_match(
                player_2_history,
                match_date,
            ),
            "h2h_player_1_wins": h2h_wins.get(player_1_id, 0),
            "h2h_player_2_wins": h2h_wins.get(player_2_id, 0),
            "h2h_surface_player_1_wins": surface_wins.get(player_1_id, 0),
            "h2h_surface_player_2_wins": surface_wins.get(player_2_id, 0),
            "target_player_1_win": 0,
        }

        warnings: list[str] = []
        features_available = bool(player_1_history or player_2_history)

        if model_version in {"v2", "v3", "v4"}:
            rank_features = (self.ranking_lookup or HistoricalRankingLookup(pd.DataFrame(), {})).pre_match_features(
                player_1_id,
                player_2_id,
                match_date,
            )
            elo_features = self.elo_tracker.pre_match_features(
                player_1_id,
                player_2_id,
                normalised_surface,
            )
            row.update(
                {
                    "player_1_rank": rank_features.player_1_rank,
                    "player_2_rank": rank_features.player_2_rank,
                    "rank_diff": rank_features.rank_diff,
                    "player_1_rank_points": rank_features.player_1_rank_points,
                    "player_2_rank_points": rank_features.player_2_rank_points,
                    "rank_points_diff": rank_features.rank_points_diff,
                    "player_1_elo": elo_features.player_1_elo,
                    "player_2_elo": elo_features.player_2_elo,
                    "elo_diff": elo_features.elo_diff,
                    "player_1_surface_elo": elo_features.player_1_surface_elo,
                    "player_2_surface_elo": elo_features.player_2_surface_elo,
                    "surface_elo_diff": elo_features.surface_elo_diff,
                }
            )
            if rank_features.player_1_rank == MISSING_RANK_VALUE:
                warnings.append("ranking_fallback_used")
        else:
            row.update(
                {
                    "player_1_rank": None,
                    "player_2_rank": None,
                    "rank_diff": None,
                    "player_1_elo": None,
                    "player_2_elo": None,
                    "elo_diff": None,
                    "player_1_surface_elo": None,
                    "player_2_surface_elo": None,
                    "surface_elo_diff": None,
                }
            )

        row.update(ATP_DEFAULTS)
        row["atp_surface"] = normalised_surface

        if model_version in {"v3", "v4"}:
            odds_features = odds_feature_row(
                event_key=event_key,
                match_date=match_date,
                player_1_id=player_1_id,
                player_2_id=player_2_id,
                odds=odds,
            )
            if odds_features is None:
                warnings.append("missing_odds")
                features_available = False
            else:
                row.update(odds_features)

        if not player_1_history:
            warnings.append("player_1_no_history")
        if not player_2_history:
            warnings.append("player_2_no_history")

        return row, warnings, features_available

    def prior_match_count(self, player_id: int | None) -> int:
        """Completed matches known for the player (0 when never seen)."""
        if player_id is None:
            return 0
        return len(self.player_history.get(player_id, []))


def _data_quality(
    fixture: NextFixture,
    feature_builder: PreMatchFeatureBuilder,
    warnings: list[str],
    *,
    row: dict[str, Any] | None = None,
    unavailable_feature_columns: list[str] | None = None,
) -> dict[str, Any]:
    bookmaker_count = None
    if row is not None and row.get("odds_bookmaker_count") is not None:
        bookmaker_count = int(row["odds_bookmaker_count"])
    ranking_available = None
    if row is not None and row.get("player_1_rank") is not None:
        ranking_available = not (
            row.get("player_1_rank") == MISSING_RANK_VALUE and row.get("player_2_rank") == MISSING_RANK_VALUE
        )
    return assess_data_sufficiency(
        player_1_prior_matches=feature_builder.prior_match_count(fixture.first_player_key),
        player_2_prior_matches=feature_builder.prior_match_count(fixture.second_player_key),
        surface_known=_normalise_surface(fixture.surface) != "unknown",
        ranking_available=ranking_available,
        odds_available=False if "missing_odds" in warnings else (True if bookmaker_count else None),
        bookmaker_count=bookmaker_count,
        unavailable_feature_columns=unavailable_feature_columns,
        blocking_reasons=warnings,
    )


def _clean_features(row: dict[str, Any], model_version: ModelVersion) -> pd.DataFrame:
    dataframe = pd.DataFrame([row])
    if model_version in {"v3", "v4"}:
        cleaned = clean_dataset_dataframe_v2(dataframe)
        for column in ODDS_FEATURE_COLUMNS:
            if column in dataframe.columns and not cleaned.empty:
                cleaned[column] = pd.to_numeric(dataframe[column], errors="coerce").values
        return cleaned
    if model_version == "v2":
        return clean_dataset_dataframe_v2(dataframe)
    return clean_dataset_dataframe(dataframe)


def odds_feature_row(
    *,
    event_key: int,
    match_date: date,
    player_1_id: int,
    player_2_id: int,
    odds: Any,
) -> dict[str, Any] | None:
    rows = match_winner_rows_from_record(
        FixtureOddsRecord(
            match_id=event_key,
            match_date=match_date,
            player_1_id=player_1_id,
            player_2_id=player_2_id,
            player_1_name=None,
            player_2_name=None,
            odds=odds,
        )
    )
    if not rows:
        return None
    bookmakers = {row["bookmaker"] for row in rows}
    return {
        "avg_player_1_odds": sum(row["player_1_odds"] for row in rows) / len(rows),
        "avg_player_2_odds": sum(row["player_2_odds"] for row in rows) / len(rows),
        "avg_market_prob_player_1": sum(row["market_prob_player_1"] for row in rows) / len(rows),
        "avg_market_prob_player_2": sum(row["market_prob_player_2"] for row in rows) / len(rows),
        "avg_bookmaker_margin": sum(row["bookmaker_margin"] for row in rows) / len(rows),
        "odds_bookmaker_count": len(bookmakers),
    }


def _alias_numpy_pickle_modules() -> bool:
    """Alias legacy/new NumPy internal module paths for pickle compatibility."""
    try:
        import numpy.core as np_core
        import numpy.core.numeric as np_numeric
    except ModuleNotFoundError:
        return False

    sys.modules.setdefault("numpy._core", np_core)
    sys.modules.setdefault("numpy._core.numeric", np_numeric)
    return True


def _load_model_artifact(model_version: ModelVersion, model_name: str) -> dict[str, Any]:
    """Modello servito: quello in produzione nel registro (file nel bucket, impronta verificata), altrimenti
    il file nell'immagine. La run servita fa parte della chiave di cache: una promozione si vede entro 60 s."""
    from backend.src.app.ml import model_store

    run_id = model_store.served_run_id(model_store.artifact_id(model_version, model_name))
    return _load_model_artifact_cached(model_version, model_name, run_id)


@lru_cache(maxsize=4)
def _load_model_artifact_cached(model_version: ModelVersion, model_name: str, run_id: str | None) -> dict[str, Any]:
    from backend.src.app.ml import model_store

    data = model_store.production_bytes(model_store.artifact_id(model_version, model_name)) if run_id else None
    if data is None:
        model_path = MODEL_VERSIONS[model_version].models_dir / f"{model_name}.pkl"
        if not model_path.exists():
            raise FileNotFoundError(f"Model not found: {model_path}")
        data = model_path.read_bytes()
    artifact = model_store.unpickle_bytes(data, _alias_numpy_pickle_modules)
    _patch_artifact_for_runtime_compat(artifact)
    return artifact


def predict_fixture(
    fixture: NextFixture,
    *,
    feature_builder: PreMatchFeatureBuilder,
    model_version: ModelVersion,
    model_name: str = DEFAULT_MODEL_NAME,
) -> dict[str, Any]:
    if not fixture.first_player_key or not fixture.second_player_key or not fixture.event_date:
        return {
            "event_key": fixture.event_key,
            "model_version": model_version,
            "model_name": model_name,
            "prob_player_1_win": None,
            "predicted_winner": None,
            "confidence": None,
            "features_available": False,
            "warnings": ["missing_player_keys_or_date"],
            "data_quality": assess_data_sufficiency(blocking_reasons=["missing_player_keys_or_date"]),
        }

    raw_row, warnings, features_available = feature_builder.build_feature_row(
        event_key=fixture.event_key,
        match_date=fixture.event_date,
        surface=fixture.surface,
        player_1_id=fixture.first_player_key,
        player_2_id=fixture.second_player_key,
        model_version=model_version,
        odds=fixture.odds,
    )
    if model_version in {"v3", "v4"} and "missing_odds" in warnings:
        return {
            "event_key": fixture.event_key,
            "model_version": model_version,
            "model_name": model_name,
            "prob_player_1_win": None,
            "predicted_winner": None,
            "confidence": None,
            "features_available": False,
            "warnings": warnings,
            "data_quality": _data_quality(fixture, feature_builder, warnings, row=raw_row),
        }
    cleaned = _clean_features(raw_row, model_version)
    artifact = _load_model_artifact(model_version, model_name)
    feature_columns = artifact["feature_columns"]
    pipeline = artifact["pipeline"]

    missing_columns = [column for column in feature_columns if column not in cleaned.columns]
    if model_version in {"v3", "v4"}:
        missing_odds_columns = [column for column in ODDS_FEATURE_COLUMNS if column in feature_columns and column not in cleaned.columns]
        if missing_odds_columns:
            return {
                "event_key": fixture.event_key,
                "model_version": model_version,
                "model_name": model_name,
                "prob_player_1_win": None,
                "predicted_winner": None,
                "confidence": None,
                "features_available": False,
                "warnings": [*warnings, f"missing_odds_features:{','.join(missing_odds_columns)}"],
                "data_quality": _data_quality(fixture, feature_builder, [*warnings, "missing_odds"], row=raw_row),
            }
    fill_policy = missing_feature_policy()
    cleaned = fill_missing_feature_columns(cleaned, missing_columns, policy=fill_policy)
    if missing_columns:
        warnings.append(f"missing_feature_columns:{','.join(missing_columns)}")
        warnings.append(f"missing_feature_policy:{fill_policy}")

    probabilities = pipeline.predict_proba(cleaned[feature_columns])[0]
    prob_player_1_win = float(probabilities[1])
    prob_player_1_win_raw = prob_player_1_win
    if _calibration_settings()[0]:
        prob_player_1_win, calibration_tag = apply_saved_calibration(
            prob_player_1_win_raw, model_version=model_version, model_name=model_name
        )
        warnings.append(calibration_tag)
    predicted_winner = "First Player" if prob_player_1_win >= 0.5 else "Second Player"
    confidence = max(prob_player_1_win, 1.0 - prob_player_1_win)

    return {
        "event_key": fixture.event_key,
        "model_version": model_version,
        "model_name": model_name,
        "prob_player_1_win": prob_player_1_win,
        "prob_player_1_win_raw": prob_player_1_win_raw,
        "predicted_winner": predicted_winner,
        "confidence": confidence,
        "features_available": features_available,
        "warnings": warnings,
        "data_quality": _data_quality(
            fixture,
            feature_builder,
            warnings,
            row=raw_row,
            unavailable_feature_columns=missing_columns,
        ),
    }


class PredictUpcomingCancelled(Exception):
    """Raised when fixture prediction is cancelled cooperatively."""


def predict_upcoming_fixtures(
    db: Session,
    fixtures: list[NextFixture],
    model_version: ModelVersion = "v2",
    model_name: str = DEFAULT_MODEL_NAME,
    persist: bool = True,
    progress_callback: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    if not fixtures:
        return []

    feature_builder = PreMatchFeatureBuilder.from_db(db, model_version=model_version)
    predictions: list[dict[str, Any]] = []
    predicted_at = datetime.now()

    for fixture_index, fixture in enumerate(fixtures):
        if should_cancel and should_cancel():
            if persist:
                db.commit()
            raise PredictUpcomingCancelled()

        result = predict_fixture(
            fixture,
            feature_builder=feature_builder,
            model_version=model_version,
            model_name=model_name,
        )
        predictions.append(result)

        if progress_callback is not None:
            progress_callback(fixture_index + 1, len(fixtures))

        if persist and result["prob_player_1_win"] is not None:
            row = db.scalar(
                select(MatchPrediction).where(
                    MatchPrediction.event_key == fixture.event_key,
                    MatchPrediction.model_version == model_version,
                    MatchPrediction.model_name == model_name,
                )
            )
            if row and not row.actual_winner:
                row.predicted_at = predicted_at
                row.prob_player_1_win = result["prob_player_1_win"]
                row.predicted_winner = result["predicted_winner"]
            elif row is None:
                row = MatchPrediction(
                    event_key=fixture.event_key,
                    model_version=model_version,
                    model_name=model_name,
                    predicted_at=predicted_at,
                    prob_player_1_win=result["prob_player_1_win"],
                    predicted_winner=result["predicted_winner"],
                )
                db.add(row)

    if persist:
        db.commit()

    quality_counts: dict[str, int] = {}
    for result in predictions:
        status = (result.get("data_quality") or {}).get("status", "unknown")
        quality_counts[status] = quality_counts.get(status, 0) + 1
    logger.info(
        "Match-winner predictions data quality model=%s/%s counts=%s",
        model_version,
        model_name,
        quality_counts,
    )

    return predictions


def clear_model_cache() -> None:
    """Svuota TUTTE le cache dei modelli (vincitore match, calibratori, mercati extra, feature usate):
    dopo un cambio modello il giro successivo li rilegge tutti, mai un misto di versioni vecchie e nuove."""
    _load_model_artifact_cached.cache_clear()
    _load_calibrator.cache_clear()
    _trained_feature_columns.cache_clear()
    # Import qui: extra_markets_predictor importa questo modulo.
    from backend.src.app.ml import model_store
    from backend.src.app.ml.prediction.extra_markets_predictor import clear_extra_markets_model_cache

    model_store.clear_production_cache()

    clear_extra_markets_model_cache()
