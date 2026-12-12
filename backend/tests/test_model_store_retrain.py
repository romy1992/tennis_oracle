"""Registro modelli tennis nel bucket, serving dal bucket, gate e «Esegui ora» del retrain."""

from __future__ import annotations

import pickle
from datetime import datetime
from typing import ClassVar
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from backend.src.app.ml import model_store
from backend.src.app.ml.training import production_retrain as pr
from backend.src.app.storage import bucket_store
from backend.src.entity.model_training_run import ModelTrainingRun
from backend.tests.auth_helpers import make_test_settings, override_settings


class _NotFound(Exception):
    response: ClassVar[dict] = {"Error": {"Code": "NoSuchKey"}}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = bytes(Body)

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise _NotFound()

        class _Body:
            def __init__(self, data):
                self._data = data

            def read(self):
                return self._data

        return {"Body": _Body(self.objects[Key])}


class _Box:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    def __enter__(self):
        return self.session

    def __exit__(self, *_exc):
        return False


class _Proba:
    """Stimatore minimo serializzabile con predict_proba."""

    def __init__(self, value: float) -> None:
        self.value = value

    def predict_proba(self, frame):
        return np.tile([1 - self.value, self.value], (len(frame), 1))


@pytest.fixture
def bucket():
    fake = FakeS3()
    bucket_store.set_client_for_tests(fake)
    model_store.clear_production_cache()
    yield fake
    bucket_store.reset_client_for_tests()
    model_store.clear_production_cache()


def _artifact_bytes(value: float) -> bytes:
    return pickle.dumps({"pipeline": _Proba(value), "feature_columns": ["elo_diff"], "decision": "utile"})


def test_register_promote_and_serve_from_bucket(db_session, bucket):
    first = model_store.register_run(db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.4))
    assert first.version == 1 and first.bucket_key.endswith(f"{first.run_id}.pkl")
    assert bucket.objects[first.bucket_key] == _artifact_bytes(0.4)
    assert model_store.promote(db_session, first.run_id, actor="test")["promoted"] is True

    second = model_store.register_run(db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.6))
    result = model_store.promote(db_session, second.run_id, actor="test")
    db_session.commit()
    assert result == {"promoted": True, "replaced": [first.run_id]}
    assert second.version == 2 and second.in_production and not first.in_production
    assert first.stage == "archived" and first.bucket_key in bucket.objects  # il vecchio file resta

    with patch.object(model_store, "_session_factory", return_value=_Box(db_session)):
        assert model_store.served_run_id("v4/voting_ensemble") == second.run_id
        assert pickle.loads(model_store.production_bytes("v4/voting_ensemble"))["pipeline"].value == 0.6
        check = model_store.verify_production(db_session, ["v4/voting_ensemble", "extra_v2/assente"])
    assert check["ok"] is False and check["checked"] == 2
    assert check["items"][0]["ok"] is True
    assert check["problems"][0]["artifact"] == "extra_v2/assente"


def test_nan_parameters_are_stored_as_null(db_session, bucket):
    """Postgres rifiuta NaN nel JSON: il parametro `missing=nan` del gradient boosting faceva fallire il retrain."""
    run = model_store.register_run(
        db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.4),
        params={"xgb": {"missing": float("nan"), "max_depth": 3}}, metrics={"log_loss": float("nan"), "f": [float("inf")]},
    )
    db_session.flush()
    assert run.params == {"xgb": {"missing": None, "max_depth": 3}}
    assert run.metrics == {"log_loss": None, "f": [None]} and run.log_loss is None
    assert "NaN" not in __import__("json").dumps(run.params, allow_nan=False)


def test_tampered_bucket_file_is_not_served_or_promoted(db_session, bucket):
    run = model_store.register_run(db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.4))
    model_store.promote(db_session, run.run_id, actor="test")
    db_session.commit()
    bucket.objects[run.bucket_key] = _artifact_bytes(0.9)
    with patch.object(model_store, "_session_factory", return_value=_Box(db_session)):
        assert model_store.production_bytes("v4/voting_ensemble") is None  # il serving torna al file nell'immagine
    assert model_store.verify_row(run)["problem"] == "impronta diversa da quella registrata"
    other = model_store.register_run(db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.5))
    del bucket.objects[other.bucket_key]
    assert model_store.promote(db_session, other.run_id, actor="test")["promoted"] is False


def test_without_bucket_serving_uses_image_files(db_session):
    bucket_store.reset_client_for_tests()
    assert model_store.production_run("v4/voting_ensemble") is None
    run = model_store.register_run(db_session, artifact="x/y", market="m", model_bytes=b"abc")
    assert run.bucket_key is None and model_store.promote(db_session, run.run_id, actor="t")["promoted"] is False


def test_predictor_loads_production_model_from_bucket(db_session, bucket):
    from backend.src.app.ml.prediction import extra_markets_predictor, predictor

    run = model_store.register_run(db_session, artifact="v4/voting_ensemble", market="match_winner", model_bytes=_artifact_bytes(0.61))
    model_store.promote(db_session, run.run_id, actor="test")
    extra = model_store.register_run(
        db_session, artifact="extra_v2/tiebreak_in_match__features_S", market="tiebreak_in_match", model_bytes=_artifact_bytes(0.33)
    )
    model_store.promote(db_session, extra.run_id, actor="test")
    db_session.commit()
    predictor.clear_model_cache()
    try:
        with patch.object(model_store, "_session_factory", return_value=_Box(db_session)):
            assert predictor._load_model_artifact("v4", "voting_ensemble")["pipeline"].value == 0.61
            loaded = extra_markets_predictor._load_extra_model_artifact(
                "extra_v2", "tiebreak_in_match__features_S", str(extra_markets_predictor.MODELS_DIR)
            )
            assert loaded["pipeline"].value == 0.33
    finally:
        predictor.clear_model_cache()


def test_winner_perspective_score_feeds_atp_parser():
    from backend.src.app.ml.datasets.atp_score_targets import add_score_targets

    scores = [
        {"score_first": "6", "score_second": "4", "score_set": "1"},
        {"score_first": "6.4", "score_second": "7.7", "score_set": "2"},
        {"score_first": "6", "score_second": "3", "score_set": "3"},
        {"score_first": "0", "score_second": "0", "score_set": "4"},
    ]
    assert pr.winner_perspective_score(scores, 1) == "6-4 6-7 6-3"
    assert pr.winner_perspective_score(scores, 0) == "4-6 7-6 3-6"  # incoerente: l'ultimo set non e' del vincitore
    assert pr.winner_perspective_score(None, 1) is None
    frame = pd.DataFrame(
        {"db_score": [pr.winner_perspective_score(scores, 1), pr.winner_perspective_score(scores, 0)], "target_player_1_win": [1, 0]}
    )
    out = add_score_targets(frame, score_column="db_score")
    assert out["score_valid"].tolist() == [True, False]
    assert out.loc[0, "tiebreaks"] == 1 and out.loc[0, "total_games"] == 32 and out.loc[0, "first_set_p1"] == 1


def test_gate_blocks_worse_candidates_and_non_servable_variants():
    base = {"sample_size": 500, "log_loss": 0.60, "brier": 0.21, "ece": 0.02, "auc": 0.70}
    assert pr.evaluate_gate(base, dict(base))["passed"] is True
    worse = {**base, "log_loss": 0.602}
    gate = pr.evaluate_gate(worse, base)
    assert gate["passed"] is False and "log loss peggiore" in gate["blocking_reasons"][0]
    # ECE peggiore ma log loss molto migliore: deroga come Soccer-Oracle.
    assert pr.evaluate_gate({**base, "log_loss": 0.58, "ece": 0.05}, base)["passed"] is True
    assert pr.evaluate_gate(base, None, decision="non_utile")["passed"] is False
    assert pr.evaluate_gate({**base, "sample_size": 10}, None)["passed"] is False


def test_gate_metrics_and_same_split_refit():
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    rng = np.random.default_rng(0)
    frame = pd.DataFrame({"elo_diff": rng.normal(size=400)})
    frame["target_player_1_win"] = (frame["elo_diff"] + rng.normal(scale=0.8, size=400) > 0).astype(int)
    train, test = frame.iloc[:300], frame.iloc[300:]
    pipe = Pipeline([("model", LogisticRegression())]).fit(train[["elo_diff"]], train["target_player_1_win"])
    prod = {"pipeline": pipe, "feature_columns": ["elo_diff"]}
    metrics, note = pr.production_same_split(prod, train, test, lambda f: f["target_player_1_win"])
    assert note is None and metrics["sample_size"] == 100 and metrics["auc"] > 0.7
    assert pr.production_same_split({"pipeline": pipe, "feature_columns": ["manca"]}, train, test, lambda f: f["target_player_1_win"])[0] is None
    assert set(pr.gate_metrics([0, 1], [0.2, 0.8])) == {"sample_size", "log_loss", "brier", "ece", "auc"}


def test_same_split_and_card_for_save_the_full_metrics_card():
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    rng = np.random.default_rng(1)
    frame = pd.DataFrame({"elo_diff": rng.normal(size=600)})
    frame["target_player_1_win"] = (frame["elo_diff"] + rng.normal(scale=0.8, size=600) > 0).astype(int)
    fair = 1 / (1 + np.exp(-1.2 * frame["elo_diff"]))
    frame["avg_player_1_odds"], frame["avg_player_2_odds"] = 1 / (fair * 1.05), 1 / ((1 - fair) * 1.05)
    train, test = frame.iloc[:450], frame.iloc[450:]
    pipe = Pipeline([("model", LogisticRegression())]).fit(train[["elo_diff"]], train["target_player_1_win"])
    prod = {"pipeline": pipe, "feature_columns": ["elo_diff"]}
    target = lambda f: f["target_player_1_win"]
    metrics, _ = pr.production_same_split(prod, train, test, target, with_match_odds=True)
    card = metrics["metrics_card"]
    assert card["status"] == "ok" and card["sample_size"] == 150
    assert card["market"]["rows"] == 150 and card["base_rate"]["source"] == "frequenza del training"
    assert "value_edge_5pct" in card["bets"] and "best_f1" in card["classification"]["thresholds"]
    no_odds, _ = pr.production_same_split(prod, train, test, target)
    assert "market" not in no_odds["metrics_card"] and "bets" not in no_odds["metrics_card"]
    broken = pr.card_for([0, 1], [0.5], [0, 1])
    assert broken["status"] == "error"


def test_ensure_baseline_registers_image_models_once(db_session, bucket, tmp_path):
    (tmp_path / "v4").mkdir()
    (tmp_path / "extra_v2").mkdir()
    (tmp_path / "v4" / "voting_ensemble.pkl").write_bytes(_artifact_bytes(0.5))
    (tmp_path / "extra_v2" / "tiebreak_in_match__features_S.pkl").write_bytes(_artifact_bytes(0.3))
    done = pr.ensure_baseline(db_session, models_dir=tmp_path)
    assert {d["artifact"] for d in done} == {"v4/voting_ensemble", "extra_v2/tiebreak_in_match__features_S"}
    assert all(d["promoted"] for d in done)
    assert pr.ensure_baseline(db_session, models_dir=tmp_path) == []
    rows = db_session.query(ModelTrainingRun).all()
    assert {r.source for r in rows} == {"immagine"} and all(r.in_production and r.version == 1 for r in rows)


def test_register_and_maybe_promote_respects_gate(db_session, bucket, tmp_path):
    path = tmp_path / "m.pkl"
    path.write_bytes(_artifact_bytes(0.55))
    good = pr.evaluate_gate({"sample_size": 500, "log_loss": 0.6, "brier": 0.2, "ece": 0.02, "auc": 0.7}, None)
    bad = pr.evaluate_gate({"sample_size": 500, "log_loss": 0.9, "brier": 0.2, "ece": 0.02, "auc": 0.7}, None)
    info = {"rows": 1000, "rows_by_year": {"2025": 600, "2026": 400}, "date_from": "2025-01-01", "date_to": "2026-12-01"}
    ok = pr.register_and_maybe_promote(db_session, artifact="v4/voting_ensemble", market="match_winner", variant="v4",
                                       model_path=path, gate=good, data_info=info, job_id="t", promote=True)
    ko = pr.register_and_maybe_promote(db_session, artifact="v4/voting_ensemble", market="match_winner", variant="v4",
                                       model_path=path, gate=bad, data_info=info, job_id="t", promote=True)
    assert ok["promoted"] is True and ko["promoted"] is False and "log loss" in ko["reasons"][0]
    history = model_store.list_history(db_session, market="match_winner")
    assert history["total"] == 2
    by_version = {item["version"]: item for item in history["items"]}
    assert by_version[1]["in_production"] is True and by_version[1]["rows_by_year"] == {"2025": 600, "2026": 400}
    assert by_version[2]["stage"] == "rejected" and "feature_names" not in by_version[2]


def test_metrics_card_is_saved_in_metrics_not_duplicated_in_gate(db_session, bucket, tmp_path):
    path = tmp_path / "m.pkl"
    path.write_bytes(_artifact_bytes(0.55))
    card = pr.card_for([0, 1] * 40, [0.3, 0.7] * 40, [0, 1])
    candidate = {"sample_size": 80, "log_loss": 0.6, "brier": 0.2, "ece": 0.02, "auc": 0.7, "metrics_card": card}
    gate = pr.evaluate_gate(candidate, None)
    pr.register_and_maybe_promote(db_session, artifact="v4/voting_ensemble", market="match_winner", variant="v4",
                                  model_path=path, gate=gate, data_info={"rows": 80}, job_id="t", promote=False)
    row = db_session.query(ModelTrainingRun).one()
    assert row.metrics["metrics_card"]["classification"]["thresholds"]["standard"]["accuracy"] == 1.0
    assert "metrics_card" not in row.gate["candidate"]


def test_run_now_request_runs_disabled_aux_job(db_session):
    from backend.src.app.services.scheduled_job_settings import (
        ML_RETRAIN_JOB_KEY,
        RUN_REQUESTED_STATUS,
        request_job_run,
        run_auxiliary_jobs,
    )
    from backend.src.entity.scheduled_job_setting import ScheduledJobSetting

    settings = make_test_settings(scheduled_reports_timezone="Europe/Rome")
    override_settings(settings)
    read = request_job_run(db_session, settings, ML_RETRAIN_JOB_KEY, requested_by="admin")
    db_session.commit()
    assert read.last_run_status == RUN_REQUESTED_STATUS and read.can_run_now and read.enabled is False
    with (
        patch("backend.src.app.db.session.SessionLocal", return_value=_Box(db_session)),
        patch("backend.src.app.services.scheduled_job_settings.execute_scheduled_job", return_value="running") as execute,
    ):
        results = run_auxiliary_jobs(datetime(2026, 12, 11, 15, 0, tzinfo=ZoneInfo("Europe/Rome")))
    assert (ML_RETRAIN_JOB_KEY, "running") in results
    execute.assert_called_once()
    db_session.expire_all()
    assert db_session.get(ScheduledJobSetting, ML_RETRAIN_JOB_KEY).last_run_status == "running"
    with pytest.raises(Exception, match="gia' in esecuzione"):
        request_job_run(db_session, settings, ML_RETRAIN_JOB_KEY, requested_by="admin")


def test_run_now_api_and_history_endpoints(client, auth_headers):
    response = client.post("/api/settings/scheduled-jobs/ml_retrain/run", headers=auth_headers)
    assert response.status_code == 200 and response.json()["last_run_status"] == "requested"
    assert client.post("/api/settings/scheduled-jobs/daily_global_update/run", headers=auth_headers).status_code == 400
    assert client.post("/api/settings/scheduled-jobs/ml_retrain/run").status_code in (401, 403)
    history = client.get("/api/settings/models/training-history", headers=auth_headers)
    assert history.status_code == 200 and history.json() == {"total": 0, "items": []}
    check = client.get("/api/settings/models/production-check", headers=auth_headers)
    assert check.status_code == 200 and check.json()["ok"] is False


def test_weekly_walk_forward_validates_served_extra_models():
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    from backend.src.app.ml.datasets.atp_score_targets import add_score_targets
    from backend.src.app.ml.training import walk_forward_extra_v2 as wf
    from backend.src.app.ml.training.walk_forward import (
        WalkForwardConfig,
        generate_walk_forward_folds,
        slice_fold_frames,
    )
    from backend.src.app.ml.training.walk_forward_markets import (
        ACTIVE_CALIBRATION_VERSIONS,
        ACTIVE_WALK_FORWARD_MARKET_VERSIONS,
    )

    assert "extra_v2" in ACTIVE_WALK_FORWARD_MARKET_VERSIONS and "extra_v2" not in ACTIVE_CALIBRATION_VERSIONS
    rng = np.random.default_rng(1)
    n = 1500
    elo = rng.normal(size=n)
    tiebreak = rng.random(n) < 1 / (1 + np.exp(-3 * elo))
    frame = pd.DataFrame(
        {
            "match_date": pd.date_range("2022-01-01", periods=n, freq="D"),
            "elo_diff": elo,
            "target_player_1_win": 1,
            "db_score": np.where(tiebreak, "7-6 6-4", "6-4 6-3"),
        }
    )
    frame = add_score_targets(frame, score_column="db_score")
    pipe = Pipeline([("model", LogisticRegression())]).fit(frame[["elo_diff"]], frame["tiebreaks"] > 0)
    served = [
        ("tiebreak_in_match__features_S", {"pipeline": pipe, "feature_columns": ["elo_diff"], "market": "tiebreak_in_match", "dataset": "S", "decision": "utile"}),
        ("tiebreak_in_match__odds_compact_O", {"pipeline": pipe, "feature_columns": ["market_logit"], "market": "tiebreak_in_match", "dataset": "O", "decision": "utile"}),
    ]
    config = WalkForwardConfig(initial_train_days=365, test_days=90, step_days=90, min_train_rows=100, min_test_rows=30)
    folds = generate_walk_forward_folds(frame, config)
    train, test = slice_fold_frames(frame, folds[0])
    with patch.object(wf, "_served_models", return_value=served):
        outcomes = wf.evaluate_fold_extra_v2(train, test, dataset_path="db", fold=folds[0], config=config)
    by_name = {o.model_name: o for o in outcomes}
    done = by_name["tiebreak_in_match__features_S"]
    assert done.status == "completed" and done.model_version == "extra_v2"
    assert done.metrics["log_loss_gain_vs_majority"] > 0 and done.metrics["served_decision"] == "utile"
    assert by_name["tiebreak_in_match__odds_compact_O"].status in {"error", "skipped_insufficient_data"}


def test_ml_retrain_execution_modes(db_session):
    from backend.src.app.services.scheduled_job_settings import (
        ML_RETRAIN_JOB_KEY,
        execute_scheduled_job,
    )

    settings = make_test_settings()
    with patch("subprocess.Popen") as popen:
        assert execute_scheduled_job(db_session, settings, ML_RETRAIN_JOB_KEY) == "running"
    assert popen.call_args.args[0][-1] == "backend.src.jobs.run_ml_retrain"
    for code, expected in ((0, "completed"), (2, "completed_with_errors")):
        with patch("subprocess.run") as run:
            run.return_value.returncode = code
            assert execute_scheduled_job(db_session, settings, ML_RETRAIN_JOB_KEY, wait=True) == expected
        assert run.call_args.args[0][-1] == "--no-job-status"
    with patch("subprocess.run") as run:
        run.return_value.returncode = 1
        with pytest.raises(RuntimeError):
            execute_scheduled_job(db_session, settings, ML_RETRAIN_JOB_KEY, wait=True)
