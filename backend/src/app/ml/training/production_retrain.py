"""Retrain dei modelli tennis serviti, uguale in produzione e in locale (come Soccer-Oracle).

Ricetta unica, usata dal job «Retrain modelli ML» del worker e da ``scripts/retrain_come_produzione.py``:

1. dataset ricostruito SOLO dal DB (fixture + quote + punteggi set per set). Il ranking ATP non c'e' in
   produzione: ``rank_diff`` vale 0 come gia' succede nel serving, quindi training e serving coincidono;
2. vincitore match ``v4/voting_ensemble`` con ``publish_v4_model`` (holdout 20% per le metriche, poi rifit su
   tutte le righe);
3. mercati extra ``extra_v2`` serviti con ``train_extra_markets_v2.run`` (target dai punteggi del DB, solo
   singolare maschile ATP/Challenger/ITF come lo storico ATP usato finora);
4. ogni modello va nello storico ``model_training_run`` e nel bucket; diventa produzione solo se passa il gate:
   soglie assolute + confronto con la ricetta in produzione rifittata sugli STESSI dati di train e valutata
   sullo STESSO holdout (tolleranze di Soccer-Oracle).
"""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backend.src.app.ml import model_store
from backend.src.app.ml.model_versioning import MODELS_DIR

logger = logging.getLogger(__name__)

V4_ARTIFACT = model_store.artifact_id("v4", "voting_ensemble")
EXTRA_DIR = "extra_v2"
DATASET_FILENAME = "tennis_winner_dataset_with_odds_v3.csv"
SCORE_COLUMN = "db_score"
MEN_SINGLES_TYPES = ("Atp Singles", "Challenger Men Singles", "Itf Men Singles")
SERVABLE_DECISIONS = ("utile", "marginale")
ACTOR = "retrain_automatico"

# Gate: stesse soglie e tolleranze di Soccer-Oracle (SameFoldGatePolicy + soglie assolute).
MAX_LOG_LOSS = 0.75
MAX_BRIER = 0.30
MAX_ECE = 0.25
MIN_AUC = 0.5
MIN_SAMPLE_SIZE = 30
TOL_LOG_LOSS = 0.0005
TOL_BRIER = 0.0002
TOL_ECE = 0.01
ECE_WAIVER_LOG_LOSS_GAIN = 0.01


# ------------------------------------------------------------------------------------------- dataset


def winner_perspective_score(scores: Any, player_1_won: Any) -> str | None:
    """``Fixture.scores`` (orientato su player_1) -> stringa formato ``atp_score`` dal lato del vincitore.

    Cosi' i target passano dallo stesso parser/validatore dello storico ATP (set validi, best-of, ultimo set
    vinto dal vincitore del match)."""
    from backend.src.app.ml.datasets.score_parser import parse_scores_json

    if player_1_won is None or (isinstance(player_1_won, float) and np.isnan(player_1_won)):
        return None
    parsed = parse_scores_json(scores, match_id=0)
    if parsed is None or not parsed.sets:
        return None
    won = int(player_1_won)
    tokens = [
        f"{s.player_1_games}-{s.player_2_games}" if won else f"{s.player_2_games}-{s.player_1_games}"
        for s in parsed.sets
    ]
    return " ".join(tokens)


def _db_scores(db) -> dict[int, tuple[str | None, Any]]:
    from sqlalchemy import select

    from backend.src.entity.fixture import Fixture

    rows = db.execute(select(Fixture.event_key, Fixture.event_type_type, Fixture.scores)).all()
    return {int(row.event_key): (row.event_type_type, row.scores) for row in rows}


def data_summary(frame: pd.DataFrame, date_column: str = "match_date") -> dict[str, Any]:
    dates = pd.to_datetime(frame[date_column], errors="coerce")
    by_year = dates.dt.year.value_counts().sort_index()
    return {
        "rows": len(frame),
        "rows_by_year": {str(int(year)): int(count) for year, count in by_year.items()},
        "date_from": None if dates.isna().all() else str(dates.min().date()),
        "date_to": None if dates.isna().all() else str(dates.max().date()),
    }


def build_dataset_from_db(db, output_dir: str | Path) -> dict[str, Any]:
    """CSV v3 con quote + ``db_score`` ricostruito dal DB, nel formato letto da publish_v4/extra_v2."""
    from backend.src.app.ml.datasets.dataset_builder import (
        clean_dataset_dataframe_v2,
        legacy_match_rows_to_dataframe_v2,
        load_legacy_match_rows,
    )
    from backend.src.app.ml.datasets.odds_builder import (
        attach_odds_to_dataset,
        load_fixture_odds_records,
        odds_records_to_dataframe,
    )
    from backend.src.app.ml.datasets.ranking_history import HistoricalRankingLookup

    started = time.monotonic()
    base = clean_dataset_dataframe_v2(
        legacy_match_rows_to_dataframe_v2(
            load_legacy_match_rows(db), ranking_lookup=HistoricalRankingLookup(pd.DataFrame(), {})
        )
    )
    odds = odds_records_to_dataframe(load_fixture_odds_records(db))
    dataset = attach_odds_to_dataset(base, odds)
    del base, odds
    scores = _db_scores(db)
    values: list[str | None] = []
    for match_id, won in zip(dataset["match_id"], dataset["target_player_1_win"]):
        event_type, payload = scores.get(int(match_id), (None, None))
        values.append(winner_perspective_score(payload, won) if event_type in MEN_SINGLES_TYPES else None)
    dataset[SCORE_COLUMN] = values
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    csv_path = out / DATASET_FILENAME
    dataset.to_csv(csv_path, index=False)
    summary = data_summary(dataset)
    summary.update(
        csv_path=str(csv_path),
        rows_with_odds=int(dataset["avg_odds_player_1"].notna().sum()) if "avg_odds_player_1" in dataset else None,
        rows_with_score=int(dataset[SCORE_COLUMN].notna().sum()),
        seconds=round(time.monotonic() - started, 1),
    )
    return summary


# ---------------------------------------------------------------------------------------------- gate


def gate_metrics(y: Any, p: Any) -> dict[str, Any]:
    from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

    y = np.asarray(y, dtype=int)
    p = np.clip(np.asarray(p, dtype=float), 1e-6, 1 - 1e-6)
    bins = np.minimum((p * 10).astype(int), 9)
    ece = 0.0
    for b in range(10):
        mask = bins == b
        if mask.any():
            ece += mask.mean() * abs(p[mask].mean() - y[mask].mean())
    auc = float(roc_auc_score(y, p)) if len(np.unique(y)) > 1 else 0.5
    return {
        "sample_size": int(y.size),
        "log_loss": round(float(log_loss(y, p, labels=[0, 1])), 6),
        "brier": round(float(brier_score_loss(y, p)), 6),
        "ece": round(float(ece), 6),
        "auc": round(auc, 6),
    }


MATCH_ODDS_COLUMNS = ("avg_player_1_odds", "avg_player_2_odds")


def card_for(y: Any, p: Any, train_target: Any, test: pd.DataFrame | None = None) -> dict[str, Any]:
    """Scheda metriche completa (`metrics_card_v1`) salvata con il run. Con `test` usa le quote del vincitore
    del match (solo per il mercato match_winner: le quote non valgono per gli altri mercati)."""
    from backend.src.app.ml.evaluation.metrics_card import metrics_card

    try:
        y = np.asarray(y, dtype=int)
        kwargs: dict[str, Any] = {}
        if test is not None and set(MATCH_ODDS_COLUMNS).issubset(test.columns):
            o1, o2 = (pd.to_numeric(test[c], errors="coerce").to_numpy(dtype=float) for c in MATCH_ODDS_COLUMNS)
            with np.errstate(divide="ignore", invalid="ignore"):
                kwargs = {"p_market": (1 / o1) / (1 / o1 + 1 / o2), "odds_yes": o1, "odds_no": o2}
        return metrics_card(y, p, p_base=np.full(len(y), float(np.mean(train_target))), **kwargs)
    except Exception as exc:
        logger.exception("Scheda metriche non calcolata")
        return {"version": "metrics_card_v1", "status": "error", "error": type(exc).__name__}


def _without_cards(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if metrics is None else {k: v for k, v in metrics.items() if k != "metrics_card"}


def evaluate_gate(
    candidate: dict[str, Any],
    production: dict[str, Any] | None,
    *,
    decision: str | None = None,
    production_note: str | None = None,
) -> dict[str, Any]:
    """Promuovibile se passa le soglie assolute e non peggiora la ricetta in produzione sugli stessi dati."""
    reasons: list[str] = []
    if candidate["sample_size"] < MIN_SAMPLE_SIZE:
        reasons.append(f"holdout troppo piccolo ({candidate['sample_size']} < {MIN_SAMPLE_SIZE})")
    if candidate["log_loss"] > MAX_LOG_LOSS:
        reasons.append(f"log loss {candidate['log_loss']} > {MAX_LOG_LOSS}")
    if candidate["brier"] > MAX_BRIER:
        reasons.append(f"Brier {candidate['brier']} > {MAX_BRIER}")
    if candidate["ece"] > MAX_ECE:
        reasons.append(f"ECE {candidate['ece']} > {MAX_ECE}")
    if candidate["auc"] < MIN_AUC:
        reasons.append(f"AUC {candidate['auc']} < {MIN_AUC}")
    if decision is not None and decision not in SERVABLE_DECISIONS:
        reasons.append(f"variante '{decision}': non viene servita")
    delta = None
    if production is not None:
        delta = {
            "log_loss": round(candidate["log_loss"] - production["log_loss"], 6),
            "brier": round(candidate["brier"] - production["brier"], 6),
            "ece": round(candidate["ece"] - production["ece"], 6),
        }
        if delta["log_loss"] > TOL_LOG_LOSS:
            reasons.append(f"log loss peggiore della produzione (+{delta['log_loss']})")
        if delta["brier"] > TOL_BRIER:
            reasons.append(f"Brier peggiore della produzione (+{delta['brier']})")
        if delta["ece"] > TOL_ECE and -delta["log_loss"] < ECE_WAIVER_LOG_LOSS_GAIN:
            reasons.append(f"ECE peggiore della produzione (+{delta['ece']})")
    return {
        "passed": not reasons,
        "blocking_reasons": reasons,
        "candidate": candidate,
        "production_same_split": production,
        "delta_vs_production": delta,
        "production_note": production_note,
        "decision": decision,
        "tolerances": {"log_loss": TOL_LOG_LOSS, "brier": TOL_BRIER, "ece": TOL_ECE},
    }


def production_artifact(artifact: str, image_path: Path) -> dict[str, Any] | None:
    """Artifact in produzione: dal bucket se registrato, altrimenti il file nell'immagine."""
    data = model_store.production_bytes(artifact)
    if data is None and image_path.exists():
        data = image_path.read_bytes()
    if data is None:
        return None
    return _unpickle(data)


def _unpickle(data: bytes) -> dict[str, Any]:
    from backend.src.app.ml.prediction.predictor import _alias_numpy_pickle_modules

    return model_store.unpickle_bytes(data, _alias_numpy_pickle_modules)


def production_same_split(
    prod: dict[str, Any] | None,
    train: pd.DataFrame,
    test: pd.DataFrame,
    target: Callable[[pd.DataFrame], pd.Series],
    *,
    with_match_odds: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Ricetta in produzione (stesso pipeline e parametri, clonato) rifittata sul train del candidato."""
    from sklearn.base import clone

    if not prod or prod.get("pipeline") is None:
        return None, "nessun modello in produzione: solo soglie assolute"
    columns = list(prod.get("feature_columns") or [])
    missing = [c for c in columns if c not in train.columns]
    if missing:
        return None, f"feature della produzione assenti nei dati nuovi: {missing[:5]}"
    try:
        pipeline = clone(prod["pipeline"])
        pipeline.fit(train[columns], target(train).to_numpy(dtype=int))
        prob = pipeline.predict_proba(test[columns])[:, 1]
    except Exception as exc:
        logger.exception("Rifit della ricetta in produzione non riuscito")
        return None, f"rifit della produzione non riuscito: {type(exc).__name__}"
    y = target(test).to_numpy(dtype=int)
    card = card_for(y, prob, target(train), test if with_match_odds else None)
    return {**gate_metrics(y, prob), "metrics_card": card}, None


# -------------------------------------------------------------------------------------- registra/promuove


def register_and_maybe_promote(
    session,
    *,
    artifact: str,
    market: str,
    variant: str | None,
    model_path: Path,
    gate: dict[str, Any],
    data_info: dict[str, Any],
    job_id: str | None,
    promote: bool,
) -> dict[str, Any]:
    data = model_path.read_bytes()
    loaded = _unpickle(data)
    model_name = loaded.get("model_name")
    if model_name is None and loaded.get("base_algorithms"):
        model_name = "voting_ensemble(" + ",".join(loaded["base_algorithms"]) + ")"
    run = model_store.register_run(
        session,
        artifact=artifact,
        market=market,
        variant=variant,
        model_bytes=data,
        model_name=str(model_name or artifact.rsplit("/", 1)[-1]),
        metrics={**gate["candidate"], "production_same_split": gate.get("production_same_split")},
        gate={
            **gate,
            "candidate": _without_cards(gate["candidate"]),
            "production_same_split": _without_cards(gate.get("production_same_split")),
        },
        decision=gate.get("decision"),
        data_info=data_info,
        feature_names=loaded.get("feature_columns"),
        params=_params_of(loaded.get("pipeline")),
        job_id=job_id,
    )
    outcome: dict[str, Any] = {"artifact": artifact, "run_id": run.run_id, "version": run.version, "promoted": False}
    if not gate["passed"]:
        model_store.reject(session, run.run_id, reasons=gate["blocking_reasons"])
        outcome["reasons"] = gate["blocking_reasons"]
    elif not promote:
        outcome["reasons"] = ["promozione disattivata"]
    else:
        result = model_store.promote(session, run.run_id, actor=ACTOR)
        outcome["promoted"] = bool(result.get("promoted"))
        if not outcome["promoted"]:
            outcome["reasons"] = [result.get("reason")]
    session.commit()
    return outcome


def _params_of(pipeline: Any) -> dict[str, Any] | None:
    if pipeline is None:
        return None
    model = getattr(pipeline, "named_steps", {}).get("model", pipeline)
    try:
        if hasattr(model, "estimators"):
            return {name: est.get_params(deep=False) for name, est in model.estimators}
        return model.get_params(deep=False)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------------------------------- ricette


def retrain_v4(session, workdir: Path, data_dir: Path, *, job_id: str | None, promote: bool) -> dict[str, Any]:
    from backend.src.app.ml.training.publish_v4_model import publish_v4_model
    from backend.src.app.ml.training.train_baseline import TARGET_COLUMN

    result = publish_v4_model(
        processed_dir=data_dir,
        models_dir=workdir / "v4",
        reports_dir=workdir / "reports",
        registry_path=workdir / "reports" / "model_registry.json",
    )
    holdout = result.holdout or {}
    candidate = gate_metrics(holdout["y"], holdout["p"])
    candidate["metrics_card"] = card_for(
        holdout["y"], holdout["p"], holdout["train"][TARGET_COLUMN].astype(int), holdout["test"]
    )
    prod = production_artifact(V4_ARTIFACT, MODELS_DIR / "v4" / "voting_ensemble.pkl")
    production, note = production_same_split(
        prod, holdout["train"], holdout["test"], lambda frame: frame[TARGET_COLUMN].astype(int), with_match_odds=True
    )
    gate = evaluate_gate(candidate, production, production_note=note)
    info = {**data_summary(pd.concat([holdout["train"], holdout["test"]])), "final_fit": result.metrics.get("final_fit")}
    return register_and_maybe_promote(
        session,
        artifact=V4_ARTIFACT,
        market="match_winner",
        variant="v4",
        model_path=result.model_paths["voting_ensemble"],
        gate=gate,
        data_info=info,
        job_id=job_id,
        promote=promote,
    )


def served_extra_artifacts(models_dir: Path = MODELS_DIR) -> list[str]:
    """I pkl extra_v2 nell'immagine sono quelli serviti (allowlist del Dockerfile)."""
    return sorted(path.stem for path in (models_dir / EXTRA_DIR).glob("*.pkl"))


def retrain_extra(
    session, workdir: Path, csv_path: Path, *, job_id: str | None, promote: bool, only: list[str] | None = None
) -> list[dict[str, Any]]:
    from backend.src.app.ml.training import train_extra_markets_v2 as extra

    wanted = only or served_extra_artifacts()
    markets = tuple(sorted({name.split("__", 1)[0] for name in wanted}))
    sink: dict[str, Any] = {}
    extra.run(
        csv_path,
        workdir / EXTRA_DIR,
        save_models=True,
        only_markets=markets,
        score_column=SCORE_COLUMN,
        holdout_sink=sink,
    )
    outcomes: list[dict[str, Any]] = []
    for name in wanted:
        artifact = model_store.artifact_id(EXTRA_DIR, name)
        entry = sink.get("artifacts", {}).get(name)
        model_path = workdir / EXTRA_DIR / f"{name}.pkl"
        if entry is None or not model_path.exists():
            outcomes.append({"artifact": artifact, "promoted": False, "reasons": ["non addestrato (dati insufficienti?)"]})
            continue
        split = sink["splits"][entry["dataset"]]
        candidate = gate_metrics(entry["y"], entry["p"])
        candidate["metrics_card"] = card_for(entry["y"], entry["p"], entry["target"](split.train))
        prod = production_artifact(artifact, MODELS_DIR / EXTRA_DIR / f"{name}.pkl")
        production, note = production_same_split(prod, split.train, split.test, entry["target"])
        gate = evaluate_gate(candidate, production, decision=entry["metrics"].get("decision"), production_note=note)
        frame = sink["frames"][entry["dataset"]]
        outcomes.append(
            register_and_maybe_promote(
                session,
                artifact=artifact,
                market=entry["market"],
                variant=entry["variant"],
                model_path=model_path,
                gate=gate,
                data_info=data_summary(frame),
                job_id=job_id,
                promote=promote,
            )
        )
    return outcomes


# ------------------------------------------------------------------------------------- primo avvio


def ensure_baseline(session, models_dir: Path = MODELS_DIR) -> list[dict[str, Any]]:
    """Primo avvio: i modelli dell'immagine diventano la versione 1 in produzione (file copiato nel bucket).

    Cosi' lo storico parte dalla versione servita oggi e il serving legge gia' dal bucket."""
    from backend.src.entity.model_training_run import ModelTrainingRun

    if not model_store.bucket_store.is_configured():
        return []
    images = {V4_ARTIFACT: models_dir / "v4" / "voting_ensemble.pkl"}
    for name in served_extra_artifacts(models_dir):
        images[model_store.artifact_id(EXTRA_DIR, name)] = models_dir / EXTRA_DIR / f"{name}.pkl"
    done: list[dict[str, Any]] = []
    for artifact, path in images.items():
        exists = session.query(ModelTrainingRun.run_id).filter(ModelTrainingRun.artifact == artifact).first()
        if exists is not None or not path.exists():
            continue
        data = path.read_bytes()
        loaded = _unpickle(data)
        dir_name, model_name = artifact.split("/", 1)
        market = "match_winner" if dir_name == "v4" else model_name.split("__", 1)[0]
        run = model_store.register_run(
            session,
            artifact=artifact,
            market=market,
            variant=dir_name if dir_name == "v4" else model_name.split("__", 1)[-1],
            model_bytes=data,
            model_name=str(loaded.get("model_name") or model_name),
            decision=loaded.get("decision"),
            data_info={"rows": loaded.get("n_rows"), "date_to": loaded.get("trained_until")},
            feature_names=loaded.get("feature_columns"),
            params=_params_of(loaded.get("pipeline")),
            source=model_store.SOURCE_IMAGE,
            data_note="Modello gia' servito dall'immagine Docker: versione di partenza dello storico.",
        )
        result = model_store.promote(session, run.run_id, actor="avvio_registro")
        session.commit()
        done.append({"artifact": artifact, "run_id": run.run_id, "promoted": bool(result.get("promoted"))})
    return done


# --------------------------------------------------------------------------------------- orchestrazione


def run_production_retrain(
    session_factory=None,
    *,
    job_id: str | None = None,
    promote: bool = True,
    targets: tuple[str, ...] = ("v4", "extra"),
    workdir: str | Path | None = None,
) -> dict[str, Any]:
    """Retrain completo. Ritorna un riepilogo (anche nel log del job)."""
    if session_factory is None:
        from backend.src.app.db.session import SessionLocal

        session_factory = SessionLocal
    started = time.monotonic()
    summary: dict[str, Any] = {"job_id": job_id, "source": model_store.detect_source(), "results": []}
    with tempfile.TemporaryDirectory(prefix="tennis_retrain_") as tmp:
        root = Path(workdir) if workdir is not None else Path(tmp)
        data_dir = root / "data"
        with session_factory() as session:
            summary["baseline"] = ensure_baseline(session)
            summary["dataset"] = build_dataset_from_db(session, data_dir)
            logger.info("ml_retrain dataset %s", summary["dataset"])
            if "v4" in targets:
                summary["results"].append(retrain_v4(session, root, data_dir, job_id=job_id, promote=promote))
            if "extra" in targets:
                summary["results"].extend(
                    retrain_extra(session, root, data_dir / DATASET_FILENAME, job_id=job_id, promote=promote)
                )
            summary["bucket_check"] = (
                model_store.verify_production(session) if model_store.bucket_store.is_configured() else None
            )
    model_store.clear_production_cache()
    summary["promoted"] = [r["artifact"] for r in summary["results"] if r.get("promoted")]
    summary["not_promoted"] = {r["artifact"]: r.get("reasons") for r in summary["results"] if not r.get("promoted")}
    summary["duration_seconds"] = round(time.monotonic() - started, 1)
    check = summary.get("bucket_check")
    summary["ok"] = check is None or bool(check.get("ok"))
    return summary
