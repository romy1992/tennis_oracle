"""Serving dei mercati extra v2: parita' col training, scelta variante, rollback, API, settlement."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backend.src.app.core.config import get_settings
from backend.src.app.ml.model_versioning import MODELS_DIR
from backend.src.app.ml.prediction import extra_markets_v2_predictor as v2
from backend.src.app.ml.prediction.extra_markets_predictor import (
    EXTRA_V2_MODEL_VERSION,
    active_extra_market_versions,
)
from backend.src.app.ml.prediction.predictor import ODDS_FEATURE_COLUMNS, _clean_features
from backend.src.app.ml.training.train_extra_markets_v2 import (
    DEFAULT_CSV,
    FIRST_SET_GAMES_LINES,
    HANDICAP_LINES,
    OVER_UNDER_LINES,
    line_tag,
    load_frames,
)
from backend.src.app.schemas.published_prediction import PublishedPredictionCreate
from backend.src.app.services.extra_market_predictions import _publish_result, predictor_results
from backend.src.app.services.predictions import _extra_markets_by_event_key
from backend.src.app.services.published_live_stats import (
    _MatchContext,
    _settle_first_set_games,
    _settle_handicap_games,
    _settle_number_of_sets,
    _settle_tiebreak_in_match,
)
from backend.src.app.services.published_predictions import publish_prediction, selection_market_line
from backend.src.entity.next_fixture import NextFixture
from backend.src.entity.published_prediction import PublishedPrediction

EXTRA_V2_DIR = Path(MODELS_DIR) / EXTRA_V2_MODEL_VERSION
CSV_AVAILABLE = Path(DEFAULT_CSV).exists() and EXTRA_V2_DIR.exists()

# Colonne che PreMatchFeatureBuilder.build_feature_row produce (senza ATP_DEFAULTS, scartati dalla pulizia).
RAW_ROW_COLUMNS = [
    "match_id", "match_date", "surface", "player_1_id", "player_2_id",
    "player_1_last_5_win_rate", "player_2_last_5_win_rate", "player_1_last_10_win_rate",
    "player_2_last_10_win_rate", "player_1_surface_last_10_win_rate", "player_2_surface_last_10_win_rate",
    "player_1_matches_last_14_days", "player_2_matches_last_14_days", "player_1_days_since_last_match",
    "player_2_days_since_last_match", "h2h_player_1_wins", "h2h_player_2_wins", "h2h_surface_player_1_wins",
    "h2h_surface_player_2_wins", "player_1_rank", "player_2_rank", "rank_diff", "player_1_rank_points",
    "player_2_rank_points", "rank_points_diff", "player_1_elo", "player_2_elo", "elo_diff",
    "player_1_surface_elo", "player_2_surface_elo", "surface_elo_diff",
]


def _train_prob(artifact: dict, frame: pd.DataFrame, index: int) -> float:
    return float(artifact["pipeline"].predict_proba(frame[artifact["feature_columns"]].iloc[[index]])[0][1])


def _artifact(market: str, variant: str) -> dict:
    return v2._load_extra_model_artifact(EXTRA_V2_MODEL_VERSION, f"{market}__{variant}", str(MODELS_DIR))


@pytest.fixture(scope="module")
def training_frames():
    return load_frames(DEFAULT_CSV)


def _raw_row(row: pd.Series, *, with_odds: bool) -> dict:
    raw = {column: row[column] for column in RAW_ROW_COLUMNS}
    raw["target_player_1_win"] = 0
    if with_odds:
        raw.update({column: row[column] for column in ODDS_FEATURE_COLUMNS})
    return raw


def _fake_builder(row: pd.Series, *, with_odds: bool):
    class _Builder:
        def build_feature_row(self, **_kwargs):
            warnings = [] if with_odds else ["missing_odds"]
            return _raw_row(row, with_odds=with_odds), warnings, True

    return _Builder()


def _fixture(**overrides) -> SimpleNamespace:
    base = dict(
        event_key=1, event_date=date(2024, 6, 1), surface="Hard", first_player_key=10, second_player_key=20,
        event_first_player="A", event_second_player="B", tournament_name="Test Open",
        event_type_type="Atp Singles", odds=None, event_time=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _useful(market: str, variant: str) -> bool:
    return _artifact(market, variant).get("decision") not in v2.NON_SERVABLE_DECISIONS


@pytest.mark.skipif(not CSV_AVAILABLE, reason="CSV di training o pkl extra_v2 non disponibili")
class TestParityWithTraining:
    """La probabilita' del serving (riga grezza -> _clean_features -> derivate) coincide con quella sul dataset."""

    def test_all_artifacts_match_training_frame(self, training_frames):
        odds_frame = training_frames["O"]
        markets = ["number_of_sets", "first_set_winner"]
        markets += [f"over_under_games_{str(l).replace('.', '_')}" for l in OVER_UNDER_LINES]
        markets += [f"handicap_p1_{line_tag(l)}" for l in HANDICAP_LINES]
        for index in (0, 777, 9000, len(odds_frame) - 1):
            row = odds_frame.iloc[index]
            raw = _raw_row(row, with_odds=True)
            cleaned = _clean_features(raw, "v3")
            features = v2.features_from_cleaned_row(cleaned)
            assert features.with_odds
            for market in markets:
                for variant in ("odds_compact_O", "features_S"):
                    artifact = _artifact(market, variant)
                    expected = _train_prob(artifact, odds_frame, index)
                    got, _ = v2.predict_probability(features, market, variant=variant, only_useful=False)
                    assert got == pytest.approx(expected, abs=1e-9), (market, variant, index)

    def test_s_variant_without_quotes_matches_training_frame(self, training_frames):
        frame = training_frames["S"]
        for index in (5, 40000, len(frame) - 1):
            row = frame.iloc[index]
            cleaned = _clean_features(_raw_row(row, with_odds=False), "v3")
            features = v2.features_from_cleaned_row(cleaned, warnings=["missing_odds"])
            assert not features.with_odds
            for market in ("number_of_sets", "over_under_games_20_5", "handicap_p1_minus3_5"):
                artifact = _artifact(market, "features_S")
                got, _ = v2.predict_probability(features, market)
                assert got == pytest.approx(_train_prob(artifact, frame, index), abs=1e-9)

    def test_dispatch_end_to_end_with_and_without_quotes(self, training_frames, monkeypatch):
        """predict_new_extra_markets / O-U / primo set con un builder finto che restituisce la riga del dataset."""
        monkeypatch.setattr(get_settings(), "extra_markets_v2_enabled", True)
        monkeypatch.setattr(get_settings(), "over_under_games_model", "extra_v2")
        monkeypatch.setattr(get_settings(), "first_set_winner_model", "extra_v2")
        frame = training_frames["O"]
        row = frame.iloc[1234]
        for with_odds in (True, False):
            builder = _fake_builder(row, with_odds=with_odds)
            variant = "odds_compact_O" if with_odds else "features_S"
            results = predictor_results(v2.predict_new_extra_markets, _fixture(), builder)
            by_selection = {r["selection"]: r for r in results}
            served_handicaps = [line for line in HANDICAP_LINES if _useful(f"handicap_p1_{line_tag(line)}", variant)]
            # numero di set + handicap giudicati utili + tie-break + 3 linee game 1 set
            assert len(results) == 1 + len(served_handicaps) + 1 + 3
            if not with_odds:
                assert len(served_handicaps) == 6
            tiebreak_variant = "features_odds_O" if with_odds else "features_S"
            tiebreak_row = next(r for r in results if r["market"] == "tiebreak_in_match")
            expected_tb = _train_prob(_artifact("tiebreak_in_match", tiebreak_variant), frame, 1234)
            assert tiebreak_row["prob_tiebreak"] == pytest.approx(expected_tb, abs=1e-9)
            assert tiebreak_row["model_name"].endswith(f"/{tiebreak_variant}")
            for line in FIRST_SET_GAMES_LINES:
                expected_fs = _train_prob(
                    _artifact(f"first_set_over_games_{str(line).replace('.', '_')}", variant), frame, 1234
                )
                fs_row = next(r for r in results if r["market"] == "first_set_games" and r["line"] == line)
                assert fs_row["prob_over"] == pytest.approx(expected_fs, abs=1e-9)
            sets_row = next(r for r in results if r["market"] == "number_of_sets")
            expected_sets = _train_prob(_artifact("number_of_sets", "features_S"), frame, 1234)
            assert sets_row["prob_three_sets"] == pytest.approx(expected_sets, abs=1e-9)
            assert sets_row["model_name"].endswith("/features_S")  # sempre S, anche con quote
            for line in HANDICAP_LINES:
                if line not in served_handicaps:  # variante "non utile": nessuna previsione
                    assert not any(r["market"] == "handicap_games" and r["line"] == line for r in results)
                    continue
                expected = _train_prob(_artifact(f"handicap_p1_{line_tag(line)}", variant), frame, 1234)
                match = next(r for r in results if r["market"] == "handicap_games" and r["line"] == line)
                assert match["prob_player_1_covers"] == pytest.approx(expected, abs=1e-9)
                assert match["model_name"].endswith(f"/{variant}")
                chosen = max(expected, 1 - expected)
                assert match["probability"] == pytest.approx(chosen, abs=1e-9)
            assert by_selection  # selection non vuote

            ou_results = predictor_results(v2.predict_over_under_games_active, _fixture(), builder)
            assert sorted(r["line"] for r in ou_results) == list(OVER_UNDER_LINES)
            for r in ou_results:
                expected = _train_prob(
                    _artifact(f"over_under_games_{str(r['line']).replace('.', '_')}", variant), frame, 1234
                )
                assert r["prob_over"] == pytest.approx(expected, abs=1e-9)

        first_set = v2.predict_first_set_winner_active(
            _fixture(), feature_builder=_fake_builder(row, with_odds=True)
        )
        assert first_set["model_version"] == EXTRA_V2_MODEL_VERSION  # mai il ripiego legacy
        if _useful("first_set_winner", "odds_compact_O"):
            expected = _train_prob(_artifact("first_set_winner", "odds_compact_O"), frame, 1234)
            assert first_set["prob_player_1"] == pytest.approx(expected, abs=1e-9)
        else:
            assert first_set["probability"] is None
            assert any(w.startswith(v2.NOT_USEFUL_WARNING) for w in first_set["warnings"])


@pytest.mark.skipif(not (EXTRA_V2_DIR / "metrics.json").exists(), reason="metrics.json non disponibile")
def test_number_of_sets_variant_choice_matches_metrics():
    """Per numero di set, sulle stesse partite con quote, il modello S batte il compatto: serve sempre S."""
    metrics = json.loads((EXTRA_V2_DIR / "metrics.json").read_text(encoding="utf-8"))
    variants = metrics["markets"]["number_of_sets"]["datasets"]["O"]["variants"]
    candidates = {
        "features_S": variants["features_trained_on_S"]["log_loss"],
        "features_odds_O": variants["features_odds"]["log_loss"],
        "odds_compact_O": variants["odds_compact"]["log_loss"],
    }
    assert min(candidates, key=candidates.get) == "features_S"
    assert v2.variant_for("number_of_sets", with_odds=True) == "features_S"
    assert v2.variant_for("handicap_games", with_odds=True) == "odds_compact_O"
    assert v2.variant_for("handicap_games", with_odds=False) == "features_S"


def test_every_served_artifact_exists():
    if not EXTRA_V2_DIR.exists():
        pytest.skip("cartella extra_v2 assente")
    names = ["number_of_sets", "first_set_winner"]
    names += [f"over_under_games_{str(l).replace('.', '_')}" for l in OVER_UNDER_LINES]
    names += [f"handicap_p1_{line_tag(l)}" for l in HANDICAP_LINES]
    names += [f"first_set_over_games_{str(l).replace('.', '_')}" for l in FIRST_SET_GAMES_LINES]
    for name in names:
        for variant in ("features_S", "odds_compact_O"):
            assert (EXTRA_V2_DIR / f"{name}__{variant}.pkl").exists(), (name, variant)
    for variant in ("features_S", "features_odds_O"):
        assert (EXTRA_V2_DIR / f"tiebreak_in_match__{variant}.pkl").exists(), variant


def test_tiebreak_variant_choice_matches_metrics():
    """Tie-break con quote: la variante servita e' la migliore delle O in metrics.json."""
    metrics = json.loads((EXTRA_V2_DIR / "metrics.json").read_text(encoding="utf-8"))
    variants = metrics["markets"]["tiebreak_in_match"]["datasets"]["O"]["variants"]
    candidates = {
        "features_odds_O": variants["features_odds"]["log_loss"],
        "odds_compact_O": variants["odds_compact"]["log_loss"],
    }
    assert min(candidates, key=candidates.get) == "features_odds_O"
    assert v2.variant_for("tiebreak_in_match", with_odds=True) == "features_odds_O"
    assert v2.variant_for("tiebreak_in_match", with_odds=False) == "features_S"
    assert v2.variant_for("first_set_over_games_9_5", with_odds=True) == "odds_compact_O"


# --- Unit test senza pkl: modelli finti ---------------------------------------------------


class _ConstantPipeline:
    def __init__(self, probability: float) -> None:
        self.probability = probability

    def predict_proba(self, frame):
        return np.array([[1 - self.probability, self.probability]] * len(frame))


def _fake_loader(probability: float, columns: list[str] | None = None):
    def loader(_dir: str, name: str, _models_dir: str):
        market, variant = name.split("__")
        return {
            "pipeline": _ConstantPipeline(probability),
            "feature_columns": columns or ["elo_diff", "abs_elo_diff"],
            "model_name": "fake",
            "variant": variant,
            "market": market,
        }

    return loader


def _cleaned_frame(with_odds: bool) -> pd.DataFrame:
    frame = pd.DataFrame(
        [{
            "surface": "Hard", "elo_diff": -40.0, "surface_elo_diff": 10.0, "rank_diff": 12.0,
            "avg_player_1_odds": 2.2, "avg_player_2_odds": 1.7, "avg_market_prob_player_1": 0.43,
            "avg_market_prob_player_2": 0.57, "avg_bookmaker_margin": 0.04, "odds_bookmaker_count": 3,
        }]
    )
    return frame if with_odds else frame.drop(columns=list(ODDS_FEATURE_COLUMNS))


def test_derived_features_and_odds_detection():
    with_odds = v2.features_from_cleaned_row(_cleaned_frame(True))
    assert with_odds.with_odds
    row = with_odds.frame.iloc[0]
    assert row["abs_elo_diff"] == 40.0 and row["abs_rank_diff"] == 12.0
    assert row["market_logit"] == pytest.approx(np.log(0.43 / 0.57))
    assert row["market_abs_gap"] == pytest.approx(0.07)
    assert not v2.features_from_cleaned_row(_cleaned_frame(False)).with_odds
    assert not v2.features_from_cleaned_row(_cleaned_frame(True), warnings=["missing_odds"]).with_odds
    invalid = _cleaned_frame(True)
    invalid["avg_player_1_odds"] = 0.9
    assert not v2.features_from_cleaned_row(invalid).with_odds


def test_handicap_selection_and_complement(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(False))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.30))
    results = v2.predict_handicap_games_v2(_fixture(), features)
    assert [r["line"] for r in results] == list(HANDICAP_LINES)
    for result in results:
        assert result["market"] == "handicap_games"
        assert result["selection"] == f"Second Player {-result['line']:+g}"
        assert result["probability"] == pytest.approx(0.70)
        assert result["prob_player_1_covers"] == pytest.approx(0.30)
    assert results[1]["selection"] == "Second Player +3.5"  # linea -3.5 su player_1
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.62))
    covers = v2.predict_handicap_games_v2(_fixture(), features)
    assert covers[1]["selection"] == "First Player -3.5"
    assert covers[4]["selection"] == "First Player +3.5"
    assert all(r["model_version"] == EXTRA_V2_MODEL_VERSION for r in covers)


def test_number_of_sets_selection(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(True))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.31))
    result = v2.predict_number_of_sets_v2(_fixture(), features)
    assert result["selection"] == "2 sets" and result["probability"] == pytest.approx(0.69)
    assert result["model_name"] == "fake/features_S"
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.55))
    assert v2.predict_number_of_sets_v2(_fixture(), features)["selection"] == "3 sets"


def test_tiebreak_selection(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(True))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.27))
    result = v2.predict_tiebreak_v2(_fixture(), features)
    assert result["market"] == "tiebreak_in_match"
    assert result["selection"] == "Tie-break No" and result["probability"] == pytest.approx(0.73)
    assert result["prob_tiebreak"] == pytest.approx(0.27)
    assert result["model_name"] == "fake/features_odds_O"
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.58))
    assert v2.predict_tiebreak_v2(_fixture(), features)["selection"] == "Tie-break Yes"


def test_first_set_games_lines(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(False))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.68))
    results = v2.predict_first_set_games_v2(_fixture(), features)
    assert [r["line"] for r in results] == list(FIRST_SET_GAMES_LINES)
    assert [r["selection"] for r in results] == ["Over 8.5", "Over 9.5", "Over 10.5"]
    assert all(r["market"] == "first_set_games" and r["model_name"] == "fake/features_S" for r in results)
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.24))
    under = v2.predict_first_set_games_v2(_fixture(), features)
    assert under[2]["selection"] == "Under 10.5" and under[2]["probability"] == pytest.approx(0.76)
    assert selection_market_line(under[2]["selection"]) == 10.5


def test_missing_feature_column_gives_no_prediction(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(False))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.4, ["colonna_inesistente"]))
    result = v2.predict_number_of_sets_v2(_fixture(), features)
    assert result["probability"] is None
    assert any(w.startswith("missing_feature_columns:") for w in result["warnings"])


def test_over_under_official_only_for_historic_line(monkeypatch):
    features = v2.features_from_cleaned_row(_cleaned_frame(True))
    monkeypatch.setattr(v2, "_load_extra_model_artifact", _fake_loader(0.6))
    results = v2.predict_over_under_games_v2(_fixture(), features)
    assert {r["line"]: r["official_eligible"] for r in results} == {20.5: True, 21.5: False, 22.5: False}
    assert results[0]["selection"] == "Over 20.5" and results[0]["market_odds"] is None


def test_best_of_five_detection_and_new_markets_skipped(monkeypatch):
    slam = _fixture(tournament_name="Wimbledon", event_type_type="Atp Singles")
    assert v2.is_best_of_five_fixture(slam)
    assert not v2.is_best_of_five_fixture(_fixture(tournament_name="Wimbledon", event_type_type="Wta Singles"))
    assert not v2.is_best_of_five_fixture(_fixture(tournament_name="Roma", event_type_type="Atp Singles"))
    monkeypatch.setattr(get_settings(), "extra_markets_v2_enabled", True)
    assert v2.predict_new_extra_markets(slam, feature_builder=object()) == []


def test_rollback_settings_select_legacy_models(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        v2, "predict_first_set_winner", lambda fixture, **kw: calls.append("first_legacy") or {"probability": None}
    )
    monkeypatch.setattr(
        v2, "predict_over_under_games", lambda fixture, **kw: calls.append("ou_legacy") or {"probability": None}
    )
    monkeypatch.setattr(v2, "build_v2_features", lambda *a, **k: pytest.fail("v2 non deve girare in rollback"))
    settings = get_settings()
    monkeypatch.setattr(settings, "first_set_winner_model", "legacy")
    monkeypatch.setattr(settings, "over_under_games_model", "legacy")
    monkeypatch.setattr(settings, "extra_markets_v2_enabled", False)
    fixture = _fixture(odds={"1": {}})
    v2.predict_first_set_winner_active(fixture, feature_builder=object())
    assert v2.predict_over_under_games_active(fixture, feature_builder=object()) == [{"probability": None}]
    assert v2.predict_new_extra_markets(fixture, feature_builder=object()) == []
    assert calls == ["first_legacy", "ou_legacy"]
    # senza quote in rollback il modello O/U precedente non viene chiamato (come prima: richiedeva le quote)
    assert v2.predict_over_under_games_active(_fixture(odds=None), feature_builder=object()) == []
    assert "extra_v2" not in active_extra_market_versions()["over_under_games"]
    assert "number_of_sets" not in active_extra_market_versions()


def test_first_set_falls_back_to_legacy_without_winner_quotes(monkeypatch):
    monkeypatch.setattr(get_settings(), "first_set_winner_model", "extra_v2")
    legacy = {"probability": None, "model_version": "first_set_winner_v2"}
    monkeypatch.setattr(v2, "predict_first_set_winner", lambda fixture, **kw: legacy)
    features = v2.features_from_cleaned_row(_cleaned_frame(False), warnings=["missing_odds"])
    monkeypatch.setattr(v2, "build_v2_features", lambda *a, **k: features)
    assert v2.predict_first_set_winner_active(_fixture(), feature_builder=object()) is legacy


# --- Ledger, API e settlement -------------------------------------------------------------


def _event(db_session, event_key: int) -> None:
    db_session.add(
        NextFixture(
            event_key=event_key, event_date=date.today() + timedelta(days=2), event_time=time(15, 0),
            event_first_player="Player A", event_second_player="Player B", tournament_name="Test Open",
            event_status="Not Started", is_completed=False,
        )
    )
    db_session.commit()


def _publish(db_session, event_key, *, market, selection, model_version=EXTRA_V2_MODEL_VERSION,
             model_name="fake/features_S", probability=0.6) -> None:
    publish_prediction(
        db_session,
        PublishedPredictionCreate(
            event_key=event_key, market=market, selection=selection, model_version=model_version,
            model_name=model_name, probability=probability, publication_source="system",
            event_date=date.today() + timedelta(days=2),
        ),
    )


def test_selection_market_line():
    assert selection_market_line("Over 20.5") == 20.5
    assert selection_market_line("First Player -3.5") == -3.5
    assert selection_market_line("Second Player +2.5") == 2.5
    assert selection_market_line("First Player") is None
    assert selection_market_line("3 sets") is None


def test_api_exposes_every_line_and_ignores_inactive_model(db_session, monkeypatch):
    _event(db_session, 7001)
    _publish(db_session, 7001, market="number_of_sets", selection="2 sets", probability=0.69)
    for line, selection in ((-3.5, "Second Player +3.5"), (2.5, "First Player +2.5")):
        _publish(db_session, 7001, market="handicap_games", selection=selection, probability=0.6)
    for line in (20.5, 21.5, 22.5):
        _publish(db_session, 7001, market="over_under_games", selection=f"Over {line}", probability=0.55)
    _publish(
        db_session, 7001, market="over_under_games", selection="Under 20.5", probability=0.58,
        model_version="over_under_games_v1", model_name="random_forest",
    )
    _publish(db_session, 7001, market="first_set_winner", selection="First Player", probability=0.6)

    extras = _extra_markets_by_event_key(db_session, [7001])[7001]
    keys = [(e.market, e.line) for e in extras]
    assert keys == [
        ("first_set_winner", None),
        ("over_under_games", 20.5), ("over_under_games", 21.5), ("over_under_games", 22.5),
        ("number_of_sets", None),
        ("handicap_games", 2.5), ("handicap_games", 3.5),
    ]
    assert len(extras) == 7
    over_20_5 = next(e for e in extras if e.market == "over_under_games" and e.line == 20.5)
    # tra le righe 20.5 vince la piu' recente tra le versioni attive (qui il modello v1 e' stato pubblicato dopo)
    assert over_20_5.model_version == "over_under_games_v1"

    # Rollback: le righe extra_v2 di O/U e primo set spariscono, restano solo quelle del modello precedente.
    monkeypatch.setattr(get_settings(), "over_under_games_model", "legacy")
    monkeypatch.setattr(get_settings(), "first_set_winner_model", "legacy")
    rolled = _extra_markets_by_event_key(db_session, [7001])[7001]
    assert [(e.market, e.line, e.model_version) for e in rolled if e.market in {"over_under_games", "first_set_winner"}] == [
        ("over_under_games", 20.5, "over_under_games_v1")
    ]
    assert {e.market for e in rolled} == {"over_under_games", "number_of_sets", "handicap_games"}
    monkeypatch.setattr(get_settings(), "extra_markets_v2_enabled", False)
    assert {e.market for e in _extra_markets_by_event_key(db_session, [7001])[7001]} == {"over_under_games"}


def test_publish_result_new_markets_have_no_value_decision(db_session):
    _event(db_session, 7002)
    fixture = db_session.query(NextFixture).filter_by(event_key=7002).one()
    status = _publish_result(
        db_session, fixture,
        {
            "event_key": 7002, "market": "handicap_games", "selection": "First Player -3.5",
            "model_version": EXTRA_V2_MODEL_VERSION, "model_name": "fake/features_S", "probability": 0.62,
        },
        publication_source="system", dry_run=False,
    )
    assert status == "published"
    row = db_session.query(PublishedPrediction).filter_by(event_key=7002).one()
    assert row.market == "handicap_games" and row.odds is None and row.value_decision is None
    assert row.official_play is False and row.void_odds == pytest.approx(1 / 0.62, abs=1e-3)


def test_publish_result_official_play_only_on_eligible_line(db_session):
    _event(db_session, 7003)
    fixture = db_session.query(NextFixture).filter_by(event_key=7003).one()
    base = {
        "market": "over_under_games", "model_version": EXTRA_V2_MODEL_VERSION, "model_name": "fake/x",
        "probability": 0.8, "market_odds": 2.5, "market_fair_probability": 0.4, "event_key": 7003,
    }
    for line, eligible in ((20.5, True), (21.5, False)):
        _publish_result(
            db_session, fixture, {**base, "selection": f"Over {line}", "official_eligible": eligible},
            publication_source="system", dry_run=False,
        )
    rows = {r.selection: r for r in db_session.query(PublishedPrediction).filter_by(event_key=7003)}
    assert rows["Over 20.5"].value_decision == "PLAY" and rows["Over 20.5"].official_play is True
    assert rows["Over 21.5"].value_decision == "PLAY" and rows["Over 21.5"].official_play is False


def _context(**kw) -> _MatchContext:
    base = dict(lifecycle="finished", actual_winner=None, player_1_name="A", player_2_name="B",
                surface=None, event_date=None)
    base.update(kw)
    return _MatchContext(**base)


def _tip(selection: str) -> SimpleNamespace:
    return SimpleNamespace(selection=selection)


def test_settle_number_of_sets():
    assert _settle_number_of_sets(_tip("3 sets"), _context(sets_played=3)) == ("3", "3", True)
    assert _settle_number_of_sets(_tip("2 sets"), _context(sets_played=3)) == ("2", "3", True)
    assert _settle_number_of_sets(_tip("2 sets"), _context())[2] is False


def test_settle_handicap_games():
    # player_1 vince 6-2 6-3: differenza game +7
    context = _context(game_diff_p1=7)
    assert _settle_handicap_games(_tip("First Player -4.5"), context) == ("Cover", "Cover", True)
    assert _settle_handicap_games(_tip("First Player -7.5"), context)[1] == "Not cover"
    assert _settle_handicap_games(_tip("Second Player +4.5"), context)[1] == "Not cover"
    assert _settle_handicap_games(_tip("Second Player +7.5"), context)[1] == "Cover"
    assert _settle_handicap_games(_tip("First Player +2.5"), _context(game_diff_p1=-2))[1] == "Cover"
    assert _settle_handicap_games(_tip("First Player -3.5"), _context())[2] is False


def test_settle_tiebreak_in_match():
    assert _settle_tiebreak_in_match(_tip("Tie-break No"), _context(tiebreaks=0)) == ("No", "No", True)
    assert _settle_tiebreak_in_match(_tip("Tie-break No"), _context(tiebreaks=2)) == ("No", "Yes", True)
    assert _settle_tiebreak_in_match(_tip("Tie-break Yes"), _context(tiebreaks=1))[1] == "Yes"
    assert _settle_tiebreak_in_match(_tip("Tie-break Yes"), _context())[2] is False
    assert _settle_tiebreak_in_match(_tip("Over 9.5"), _context(tiebreaks=1)) == (None, None, False)


def test_settle_first_set_games():
    # 1 set 6-4: 10 game
    context = _context(first_set_games=10)
    assert _settle_first_set_games(_tip("Over 9.5"), context) == ("Over", "Over", True)
    assert _settle_first_set_games(_tip("Over 10.5"), context) == ("Over", "Under", True)
    assert _settle_first_set_games(_tip("Under 8.5"), _context(first_set_games=8)) == ("Under", "Under", True)
    assert _settle_first_set_games(_tip("Under 8.5"), _context())[2] is False


def test_slip_rows_use_active_model_and_historic_line(monkeypatch):
    from backend.src.app.services.betting_slips import _slip_rows

    def row(version, market, selection):
        return SimpleNamespace(model_version=version, market=market, selection=selection)

    rows = [
        row(EXTRA_V2_MODEL_VERSION, "over_under_games", "Over 20.5"),
        row(EXTRA_V2_MODEL_VERSION, "over_under_games", "Over 21.5"),
        row(EXTRA_V2_MODEL_VERSION, "handicap_games", "First Player -3.5"),
        row("over_under_games_v1", "over_under_games", "Under 20.5"),
    ]
    picked = _slip_rows(rows, "over_under_games", line=20.5)
    assert [r.selection for r in picked] == ["Over 20.5", "Under 20.5"]
    monkeypatch.setattr(get_settings(), "over_under_games_model", "legacy")
    assert [r.selection for r in _slip_rows(rows, "over_under_games", line=20.5)] == ["Under 20.5"]
