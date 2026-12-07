"""Parita' train/serve del modello vincente e calibrazione in inferenza (flag)."""

from __future__ import annotations

import pickle
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from backend.src.app.core.config import Settings, get_settings, set_settings_override
from backend.src.app.ml.datasets.dataset_builder import (
    V2_DATASET_COLUMNS,
    LegacyMatchRow,
    legacy_match_rows_to_dataframe_v2,
)
from backend.src.app.ml.prediction import predictor as module
from backend.src.app.ml.prediction.predictor import (
    ODDS_FEATURE_COLUMNS,
    PreMatchFeatureBuilder,
    predict_fixture,
    serving_unavailable_feature_columns,
)
from backend.src.app.ml.training.calibration import apply_calibrator, fit_calibrator
from backend.src.app.ml.training.train_baseline import (
    ENRICHMENT_FEATURE_COLUMNS,
    EXCLUDE_ENRICHMENT_ENV,
    allowed_feature_columns,
    build_preprocessor,
    selected_feature_columns,
)
from backend.src.entity.next_fixture import NextFixture

P1, P2, P3 = 10, 20, 30
TARGET_DATE = date(2026, 6, 30)


def _history() -> list[LegacyMatchRow]:
    pairs = [(P1, P2, 1), (P1, P3, 0), (P2, P3, 1), (P1, P2, 0), (P1, P3, 1), (P2, P3, 0), (P1, P2, 1)]
    surfaces = ["Hard", "Clay", "Hard", "Hard", "Hard", "Clay", "Hard"]
    return [
        LegacyMatchRow(
            match_id=index + 1,
            match_date=date(2026, 5, 1) + timedelta(days=3 * index),
            surface=surfaces[index],
            player_1_id=a,
            player_2_id=b,
            target_player_1_win=won,
        )
        for index, (a, b, won) in enumerate(pairs)
    ]


def _target() -> LegacyMatchRow:
    return LegacyMatchRow(
        match_id=999, match_date=TARGET_DATE, surface="Hard", player_1_id=P1, player_2_id=P2, target_player_1_win=1
    )


def _odds() -> dict:
    return {
        "Home/Away": {
            "Home": {f"Book {i}": "1.80" for i in range(5)},
            "Away": {f"Book {i}": "2.05" for i in range(5)},
        }
    }


def _fixture() -> NextFixture:
    return NextFixture(
        event_key=999, event_date=TARGET_DATE, first_player_key=P1, second_player_key=P2, surface="Hard", odds=_odds()
    )


def _serving_row() -> dict:
    builder = PreMatchFeatureBuilder()
    builder._ingest_history(_history())  # solo partite precedenti: nessun dato futuro
    row, _warnings, _available = builder.build_feature_row(
        event_key=999,
        match_date=TARGET_DATE,
        surface="Hard",
        player_1_id=P1,
        player_2_id=P2,
        model_version="v4",
        odds=_odds(),
    )
    return row


class TestServingMatchesTraining:
    def test_same_match_same_features(self):
        """Stessa partita: il serving (storico precedente) coincide con la riga del training."""
        training = legacy_match_rows_to_dataframe_v2([*_history(), _target()])
        training_row = training[training["match_id"] == 999].iloc[0]
        serving_row = _serving_row()

        compared = [c for c in V2_DATASET_COLUMNS if c not in {"match_id", "target_player_1_win"}]
        for column in compared:
            expected, got = training_row[column], serving_row[column]
            if pd.isna(expected):
                assert pd.isna(got), column
            elif isinstance(expected, (int, float, np.integer, np.floating)):
                assert got == pytest.approx(float(expected)), column
            else:
                assert got == expected, column

    def test_serving_features_are_not_zero_when_data_exists(self):
        row = _serving_row()
        for column in (
            "player_1_last_5_win_rate",
            "player_1_last_10_win_rate",
            "h2h_player_1_wins",
            "h2h_player_2_wins",
            "player_1_elo",
            "elo_diff",
        ):
            assert row[column] != 0, column


class TestEnrichmentColumns:
    def test_the_13_columns_are_exactly_the_ones_serving_cannot_build(self):
        from unittest import mock

        from backend.src.app.ml.prediction import predictor as predictor_module

        # Struttura del serving, a prescindere dalle colonne del modello pubblicato.
        with mock.patch.object(predictor_module, "_trained_feature_columns", return_value=None):
            unavailable = set(serving_unavailable_feature_columns("v4"))
        assert set(ENRICHMENT_FEATURE_COLUMNS) <= unavailable
        assert len(ENRICHMENT_FEATURE_COLUMNS) == 13

    def test_training_without_enrichment_leaves_nothing_unbuilt_in_serving(self):
        frame = pd.DataFrame(columns=allowed_feature_columns("v4"))
        selected = selected_feature_columns(frame, model_version="v4", exclude=ENRICHMENT_FEATURE_COLUMNS)
        assert not set(selected) & set(ENRICHMENT_FEATURE_COLUMNS)
        built = set(V2_DATASET_COLUMNS) | set(ODDS_FEATURE_COLUMNS)
        assert set(selected) <= built

    def test_default_selection_is_unchanged_and_env_var_switches_it(self, monkeypatch):
        frame = pd.DataFrame(columns=allowed_feature_columns("v4"))
        monkeypatch.delenv(EXCLUDE_ENRICHMENT_ENV, raising=False)
        default = selected_feature_columns(frame, model_version="v4")
        assert set(ENRICHMENT_FEATURE_COLUMNS) <= set(default)
        monkeypatch.setenv(EXCLUDE_ENRICHMENT_ENV, "1")
        without = selected_feature_columns(frame, model_version="v4")
        assert not set(ENRICHMENT_FEATURE_COLUMNS) & set(without)
        assert set(default) - set(without) == set(ENRICHMENT_FEATURE_COLUMNS)

    def test_model_trained_without_enrichment_serves_without_zero_fill(self, monkeypatch):
        from sklearn.linear_model import LogisticRegression
        from sklearn.pipeline import Pipeline

        base = module._clean_features(_serving_row(), "v4")
        rows = []
        for i in range(30):
            copy = base.copy()
            copy["player_1_elo"] = copy["player_1_elo"] + i
            for column in ODDS_FEATURE_COLUMNS:
                copy[column] = 1.5 + i / 100
            rows.append(copy)
        train = pd.concat(rows, ignore_index=True)
        columns = selected_feature_columns(train, model_version="v4", exclude=ENRICHMENT_FEATURE_COLUMNS)
        assert columns and not set(columns) & set(ENRICHMENT_FEATURE_COLUMNS)
        pipeline = Pipeline(
            [("preprocessor", build_preprocessor(train, columns)), ("model", LogisticRegression(max_iter=200))]
        )
        pipeline.fit(train[columns], [i % 2 for i in range(30)])
        monkeypatch.setattr(module, "_load_model_artifact", lambda *a, **k: {"feature_columns": columns, "pipeline": pipeline})

        result = predict_fixture(
            _fixture(), feature_builder=_loaded_builder(), model_version="v4", model_name="voting_ensemble"
        )
        assert 0.0 < result["prob_player_1_win"] < 1.0
        assert not any(w.startswith("missing_feature") for w in result["warnings"])
        assert result["data_quality"]["details"]["unavailable_feature_columns"] == []


def _loaded_builder() -> PreMatchFeatureBuilder:
    builder = PreMatchFeatureBuilder()
    builder._ingest_history(_history())
    return builder


class _FixedPipeline:
    def predict_proba(self, frame):
        return np.array([[0.3, 0.7]])


@pytest.fixture()
def settings_override():
    original = get_settings()

    def _set(**values) -> None:
        set_settings_override(original.model_copy(update=values))

    yield _set
    set_settings_override(original)
    module._load_calibrator.cache_clear()


@pytest.fixture()
def stub_model(monkeypatch):
    monkeypatch.setattr(
        module,
        "_load_model_artifact",
        lambda *a, **k: {"feature_columns": ["player_1_elo", "player_2_elo"], "pipeline": _FixedPipeline()},
    )


def _save_calibrator(directory, run_id: int, model_name: str = "voting_ensemble", method: str = "platt"):
    rng = np.random.default_rng(run_id)
    p = rng.uniform(0.05, 0.95, 400)
    y = (rng.uniform(size=400) < np.clip(p * 0.8 + 0.1, 0, 1)).astype(int)
    calibrator = fit_calibrator(method, y, p)
    path = directory / f"calibration_run_{run_id}_v4_{model_name}_{method}.pkl"
    with path.open("wb") as handle:
        pickle.dump({"calibrator": calibrator, "method": method, "run_id": run_id}, handle)
    return calibrator


def _predict():
    return predict_fixture(
        _fixture(), feature_builder=_loaded_builder(), model_version="v4", model_name="voting_ensemble"
    )


class TestCalibrationFlag:
    def test_default_is_off(self):
        assert Settings.model_fields["match_winner_apply_calibration"].default is False

    def test_flag_off_keeps_raw_probability_even_with_a_saved_calibrator(
        self, tmp_path, monkeypatch, settings_override, stub_model
    ):
        _save_calibrator(tmp_path, 3)
        monkeypatch.setattr(module, "calibration_artifacts_dir", lambda: tmp_path)
        settings_override(match_winner_apply_calibration=False)
        result = _predict()
        assert result["prob_player_1_win"] == pytest.approx(0.7)
        assert result["prob_player_1_win_raw"] == pytest.approx(0.7)
        assert not any(w.startswith("calibration_") for w in result["warnings"])

    def test_flag_on_applies_latest_calibrator(self, tmp_path, monkeypatch, settings_override, stub_model):
        _save_calibrator(tmp_path, 3)
        latest = _save_calibrator(tmp_path, 5)
        monkeypatch.setattr(module, "calibration_artifacts_dir", lambda: tmp_path)
        settings_override(match_winner_apply_calibration=True)
        result = _predict()
        expected = float(apply_calibrator("platt", latest, np.array([0.7]))[0])
        assert result["prob_player_1_win"] == pytest.approx(expected)
        assert result["prob_player_1_win"] != pytest.approx(0.7, abs=1e-6)
        assert result["prob_player_1_win_raw"] == pytest.approx(0.7)
        assert "calibration_applied:platt:run5" in result["warnings"]
        assert result["confidence"] == pytest.approx(max(expected, 1 - expected))

    def test_flag_on_can_pin_run_and_method(self, tmp_path, monkeypatch, settings_override, stub_model):
        pinned = _save_calibrator(tmp_path, 3, method="isotonic")
        _save_calibrator(tmp_path, 5, method="isotonic")
        monkeypatch.setattr(module, "calibration_artifacts_dir", lambda: tmp_path)
        settings_override(
            match_winner_apply_calibration=True,
            match_winner_calibration_method="isotonic",
            match_winner_calibration_run_id=3,
        )
        result = _predict()
        assert result["prob_player_1_win"] == pytest.approx(float(apply_calibrator("isotonic", pinned, np.array([0.7]))[0]))
        assert "calibration_applied:isotonic:run3" in result["warnings"]

    def test_flag_on_without_calibrator_for_this_model_keeps_raw_and_warns(
        self, tmp_path, monkeypatch, settings_override, stub_model
    ):
        _save_calibrator(tmp_path, 5, model_name="logistic_regression")  # non va preso in prestito
        monkeypatch.setattr(module, "calibration_artifacts_dir", lambda: tmp_path)
        settings_override(match_winner_apply_calibration=True)
        result = _predict()
        assert result["prob_player_1_win"] == pytest.approx(0.7)
        assert "calibration_unavailable:v4/voting_ensemble/platt" in result["warnings"]
