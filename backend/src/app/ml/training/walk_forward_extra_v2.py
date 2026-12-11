"""Walk-forward settimanale dei mercati extra_v2 EFFETTIVAMENTE serviti.

Una sola voce ``extra_v2`` nel walk-forward ufficiale (le colonne versione sono corte); dentro ogni fold ogni
modello servito (quello in produzione nel registro, altrimenti il file nell'immagine) viene valutato con la
SUA ricetta: stesso pipeline e parametri (clonato), stesse feature, rifittato sul train del fold. I modelli
"non utili" non sono serviti e quindi non si validano. Dati: ricostruiti dal DB come nel retrain
(``production_retrain.build_dataset_from_db``), target dai punteggi set per set.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backend.src.app.ml.model_versioning import MODELS_DIR

logger = logging.getLogger(__name__)

VERSION_LABEL = "extra_v2"
TARGET_COLUMN = "target_player_1_win"  # solo per generare i fold; ogni modello usa il suo target
_CACHE: dict[str, Any] = {}


def _served_models() -> list[tuple[str, dict[str, Any]]]:
    from backend.src.app.ml.prediction.extra_markets_predictor import (
        _load_extra_model_artifact,
    )
    from backend.src.app.ml.prediction.extra_markets_v2_predictor import (
        NON_SERVABLE_DECISIONS,
    )
    from backend.src.app.ml.training.production_retrain import (
        EXTRA_DIR,
        served_extra_artifacts,
    )

    models: list[tuple[str, dict[str, Any]]] = []
    for name in served_extra_artifacts():
        try:
            artifact = _load_extra_model_artifact(EXTRA_DIR, name, str(MODELS_DIR))
        except Exception:
            logger.exception("walk-forward extra_v2: modello %s non caricabile", name)
            continue
        if artifact.get("decision") in NON_SERVABLE_DECISIONS:
            continue
        models.append((name, artifact))
    return models


def load_extra_v2_dataframe(db, processed_dir: str | Path) -> tuple[pd.DataFrame, Path]:
    """Dataset best-of-3 con target dai punteggi del DB (cache per giorno: il walk-forward lo chiede due volte)."""
    from backend.src.app.ml.training.production_retrain import (
        SCORE_COLUMN,
        build_dataset_from_db,
    )
    from backend.src.app.ml.training.train_extra_markets_v2 import load_frames

    today = datetime.now(UTC).date().isoformat()
    if _CACHE.get("day") == today:
        return _CACHE["frame"], _CACHE["path"]
    out = Path(processed_dir) / "extra_v2_walk_forward"
    built = build_dataset_from_db(db, out)
    frame = load_frames(built["csv_path"], score_column=SCORE_COLUMN)["S"]
    frame = frame.sort_values("match_date").reset_index(drop=True)
    _CACHE.update(day=today, frame=frame, path=Path(built["csv_path"]))
    return frame, Path(built["csv_path"])


def evaluate_fold_extra_v2(train: pd.DataFrame, test: pd.DataFrame, *, dataset_path: str, fold, config, **_kwargs):
    from sklearn.base import clone

    from backend.src.app.ml.training.train_baseline import filter_rows_with_valid_odds
    from backend.src.app.ml.training.train_extra_markets_v2 import market_specs
    from backend.src.app.ml.training.train_first_set_winner_odds import (
        _classification_and_roi_metrics,
    )
    from backend.src.app.ml.training.walk_forward import WalkForwardFoldOutcome

    specs = {spec["market"]: spec for spec in market_specs()}
    outcomes: list[WalkForwardFoldOutcome] = []
    for name, artifact in _served_models():
        columns = list(artifact.get("feature_columns") or [])
        spec = specs.get(artifact.get("market") or name.split("__", 1)[0])
        tr, te = train, test
        odds_problem = None
        if artifact.get("dataset") == "O":
            try:
                tr, te = filter_rows_with_valid_odds(train), filter_rows_with_valid_odds(test)
            except ValueError as exc:
                odds_problem = str(exc)[:500]
        base = {
            "fold": fold,
            "model_version": VERSION_LABEL,
            "model_name": name[:64],
            "dataset_path": dataset_path,
            "feature_set": columns,
            "train_rows": len(tr),
            "test_rows": len(te),
            "coverage": {"train_rows": len(tr), "test_rows": len(te), "dataset": artifact.get("dataset")},
        }
        if odds_problem:
            outcomes.append(WalkForwardFoldOutcome(**base, status="error", skip_reason=odds_problem))
            continue
        if spec is None or artifact.get("pipeline") is None or any(c not in tr.columns for c in columns):
            outcomes.append(WalkForwardFoldOutcome(**base, status="error", skip_reason="mercato o feature non disponibili"))
            continue
        if len(tr) < config.min_train_rows or len(te) < config.min_test_rows:
            outcomes.append(
                WalkForwardFoldOutcome(**base, status="skipped_insufficient_data", skip_reason="dati insufficienti nel fold")
            )
            continue
        y_tr = spec["target"](tr).astype(int)
        y_te = spec["target"](te).astype(int)
        if y_tr.nunique() < 2 or y_te.nunique() < 2:
            outcomes.append(WalkForwardFoldOutcome(**base, status="skipped_single_class", skip_reason="classe singola"))
            continue
        try:
            pipeline = clone(artifact["pipeline"]).fit(tr[columns], y_tr)
            prob = pd.Series(pipeline.predict_proba(te[columns])[:, 1], index=te.index)
            metrics = _classification_and_roi_metrics(y_te, prob, te.drop(columns=["avg_first_set_player_1_odds"], errors="ignore"))
            if metrics is None:
                outcomes.append(WalkForwardFoldOutcome(**base, status="skipped_single_class", skip_reason="metriche non calcolabili"))
                continue
            rate = float(np.clip(y_tr.mean(), 1e-6, 1 - 1e-6))
            y = y_te.to_numpy()
            baseline_ll = float(-np.mean(y * np.log(rate) + (1 - y) * np.log(1 - rate)))
            metrics["baseline_majority_log_loss"] = round(baseline_ll, 6)
            metrics["log_loss_gain_vs_majority"] = round(baseline_ll - metrics["log_loss"], 6)
            metrics["served_decision"] = artifact.get("decision")
            outcomes.append(WalkForwardFoldOutcome(**base, status="completed", metrics=metrics))
        except Exception as exc:
            logger.exception("walk-forward extra_v2 fold=%s modello=%s", getattr(fold, "fold_index", "?"), name)
            outcomes.append(WalkForwardFoldOutcome(**base, status="error", skip_reason=str(exc)[:500]))
    return outcomes
