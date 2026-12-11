"""Modelli tennis in produzione: registro in DB (``model_training_run``) + file nel bucket.

Come Soccer-Oracle:

- ogni addestramento (locale o in produzione) diventa una riga dello storico con metriche, dati e feature;
- il file del modello va nel bucket a una chiave unica (``tennis-models/<artifact>/<run_id>.pkl``), mai
  sovrascritta, con la sua impronta sha256;
- la riga con ``in_production=True`` e' quella servita: il serving scarica quel file, controlla l'impronta
  e solo allora lo usa. Se il bucket non e' configurato o qualcosa non torna, usa il file nell'immagine
  (comportamento di prima) e lo scrive nei log come errore.
"""

from __future__ import annotations

import hashlib
import io
import logging
import math
import os
import pickle
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.src.app.storage import bucket_store

logger = logging.getLogger(__name__)

BUCKET_PREFIX = "tennis-models"
PRODUCTION_TTL_SECONDS = 60.0
SOURCE_LOCAL = "locale"
SOURCE_PRODUCTION = "produzione"
SOURCE_IMAGE = "immagine"

_lock = threading.Lock()
_production_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def artifact_id(dir_name: str, model_name: str) -> str:
    return f"{dir_name}/{model_name}"


def bucket_key(artifact: str, run_id: str) -> str:
    return f"{BUCKET_PREFIX}/{artifact}/{run_id}.pkl"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_source() -> str:
    return SOURCE_PRODUCTION if os.environ.get("RAILWAY_ENVIRONMENT_ID") or os.environ.get("RAILWAY_PROJECT_ID") else SOURCE_LOCAL


def git_sha() -> str | None:
    value = os.environ.get("RAILWAY_GIT_COMMIT_SHA") or os.environ.get("GIT_SHA")
    return value[:40] if value else None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _session_factory():
    from backend.src.app.db.session import SessionLocal

    return SessionLocal


def _model():
    from backend.src.entity.model_training_run import ModelTrainingRun

    return ModelTrainingRun


# --------------------------------------------------------------------------------------------- serving


def clear_production_cache() -> None:
    with _lock:
        _production_cache.clear()


def production_run(artifact: str) -> dict[str, Any] | None:
    """Run in produzione per ``artifact`` (cache 60 s). None: bucket spento, nessuna riga o DB irraggiungibile."""
    if not bucket_store.is_configured():
        return None
    now = time.monotonic()
    with _lock:
        cached = _production_cache.get(artifact)
    if cached is not None and cached[0] > now:
        return cached[1]
    found: dict[str, Any] | None = None
    try:
        model = _model()
        with _session_factory()() as session:
            row = (
                session.query(model)
                .filter(model.artifact == artifact, model.in_production.is_(True))
                .order_by(model.promoted_at.desc())
                .first()
            )
            if row is not None and row.bucket_key:
                found = {"run_id": row.run_id, "bucket_key": row.bucket_key, "model_sha256": row.model_sha256}
    except Exception:
        logger.exception("Registro modelli non leggibile per %s: uso il file nell'immagine", artifact)
        found = None
    with _lock:
        _production_cache[artifact] = (now + PRODUCTION_TTL_SECONDS, found)
    return found


def served_run_id(artifact: str) -> str | None:
    run = production_run(artifact)
    return run["run_id"] if run else None


def production_bytes(artifact: str) -> bytes | None:
    """Byte del modello in produzione dal bucket, solo se l'impronta coincide con quella registrata."""
    run = production_run(artifact)
    if not run:
        return None
    try:
        data = bucket_store.get_bytes(run["bucket_key"])
    except Exception:  # noqa: BLE001
        logger.error("Modello %s (run %s) non leggibile dal bucket: uso il file nell'immagine", artifact, run["run_id"])
        return None
    expected = run.get("model_sha256")
    if expected and sha256_hex(data) != expected:
        logger.error("Modello %s (run %s): impronta diversa da quella registrata, uso il file nell'immagine", artifact, run["run_id"])
        return None
    return data


def unpickle_bytes(data: bytes, alias_numpy) -> Any:
    """``pickle.loads`` con lo stesso ripiego NumPy dei loader del serving."""
    try:
        return pickle.loads(data)
    except ModuleNotFoundError as exc:
        if not (exc.name or "").startswith("numpy._core") or not alias_numpy():
            raise
        logger.warning("Recovered model loading by aliasing NumPy internals (%s).", exc.name)
        return pickle.load(io.BytesIO(data))


# ------------------------------------------------------------------------------------- registro/storico


def _next_version(session, artifact: str) -> int:
    model = _model()
    from sqlalchemy import func

    current = session.query(func.max(model.version)).filter(model.artifact == artifact).scalar()
    return int(current or 0) + 1


def new_run_id(market: str) -> str:
    return f"{_now():%Y%m%dT%H%M%S}_{uuid.uuid4().hex[:8]}_{market}"[:64]


def register_run(
    session,
    *,
    artifact: str,
    market: str,
    model_bytes: bytes,
    variant: str | None = None,
    model_name: str | None = None,
    metrics: dict[str, Any] | None = None,
    gate: dict[str, Any] | None = None,
    decision: str | None = None,
    data_info: dict[str, Any] | None = None,
    feature_names: Iterable[str] | None = None,
    params: dict[str, Any] | None = None,
    source: str | None = None,
    job_id: str | None = None,
    data_note: str | None = None,
    stage: str = "candidate",
):
    """Nuova riga dello storico; il file va nel bucket (se configurato) a una chiave mai riusata."""
    model = _model()
    run_id = new_run_id(market)
    key: str | None = None
    if bucket_store.is_configured():
        key = bucket_key(artifact, run_id)
        bucket_store.put_bytes(key, model_bytes)
    metrics = dict(metrics or {})
    data_info = dict(data_info or {})
    features = [str(name) for name in feature_names] if feature_names is not None else None
    row = model(
        run_id=run_id,
        artifact=artifact,
        market=market,
        variant=variant,
        version=_next_version(session, artifact),
        stage=stage,
        in_production=False,
        created_at=_now(),
        source=source or detect_source(),
        job_id=job_id,
        model_name=model_name,
        log_loss=_float(metrics.get("log_loss")),
        brier=_float(metrics.get("brier")),
        ece=_float(metrics.get("ece")),
        auc=_float(metrics.get("auc") or metrics.get("roc_auc")),
        accuracy=_float(metrics.get("accuracy")),
        decision=decision,
        rows=data_info.get("rows"),
        rows_by_year=_jsonable(data_info.get("rows_by_year")),
        date_from=data_info.get("date_from"),
        date_to=data_info.get("date_to"),
        n_features=len(features) if features is not None else None,
        feature_names=features,
        params=_jsonable(params),
        metrics=_jsonable(metrics),
        gate=_jsonable(gate),
        promotions=[],
        bucket_key=key,
        model_sha256=sha256_hex(model_bytes),
        model_bytes=len(model_bytes),
        git_sha=git_sha(),
        data_note=data_note,
    )
    session.add(row)
    session.flush()
    return row


def promote(session, run_id: str, *, actor: str) -> dict[str, Any]:
    """Mette in produzione ``run_id`` solo se il suo file e' nel bucket con l'impronta giusta.

    La produzione precedente dello stesso artifact passa ad ``archived`` nella stessa transazione.
    """
    model = _model()
    row = session.get(model, run_id)
    if row is None:
        return {"promoted": False, "reason": "run inesistente"}
    check = verify_row(row)
    if not check["ok"]:
        return {"promoted": False, "reason": f"file nel bucket non valido: {check['problem']}"}
    now = _now()
    previous = (
        session.query(model)
        .filter(model.artifact == row.artifact, model.in_production.is_(True), model.run_id != row.run_id)
        .all()
    )
    for old in previous:
        old.in_production = False
        old.stage = "archived"
        old.promotions = [*(old.promotions or []), {"event": "archived", "at": now.isoformat(), "replaced_by": row.run_id}]
    row.in_production = True
    row.stage = "production"
    row.promoted_at = now
    row.promotions = [*(row.promotions or []), {"event": "promoted", "at": now.isoformat(), "actor": actor}]
    session.flush()
    clear_production_cache()
    return {"promoted": True, "replaced": [old.run_id for old in previous]}


def reject(session, run_id: str, *, reasons: list[str]) -> None:
    row = session.get(_model(), run_id)
    if row is not None:
        row.stage = "rejected"
        row.promotions = [*(row.promotions or []), {"event": "rejected", "at": _now().isoformat(), "reasons": reasons}]
        session.flush()


# ------------------------------------------------------------------------------------------ verifiche


def verify_row(row, alias_numpy=lambda: False) -> dict[str, Any]:
    """File nel bucket presente, impronta uguale, caricabile, con ``predict_proba``."""
    item = {"run_id": row.run_id, "artifact": row.artifact, "bucket_key": row.bucket_key, "ok": False, "problem": None}
    if not bucket_store.is_configured():
        item["problem"] = "bucket non configurato"
        return item
    if not row.bucket_key:
        item["problem"] = "nessuna chiave nel bucket"
        return item
    try:
        data = bucket_store.get_bytes(row.bucket_key)
    except bucket_store.BucketKeyNotFound:
        item["problem"] = "file assente nel bucket"
        return item
    except Exception as exc:  # noqa: BLE001
        item["problem"] = f"bucket non leggibile: {type(exc).__name__}"
        return item
    if row.model_sha256 and sha256_hex(data) != row.model_sha256:
        item["problem"] = "impronta diversa da quella registrata"
        return item
    try:
        artifact = unpickle_bytes(data, alias_numpy)
    except Exception as exc:  # noqa: BLE001
        item["problem"] = f"file non caricabile: {type(exc).__name__}"
        return item
    estimator = artifact.get("pipeline") if isinstance(artifact, dict) else artifact
    estimator = estimator if estimator is not None else (artifact.get("model") if isinstance(artifact, dict) else None)
    if not hasattr(estimator, "predict_proba"):
        item["problem"] = "il modello non ha predict_proba"
        return item
    item.update(ok=True, size=len(data), sha256=row.model_sha256)
    return item


def verify_production(session, artifacts: Iterable[str] | None = None) -> dict[str, Any]:
    model = _model()
    query = session.query(model).filter(model.in_production.is_(True))
    wanted = list(artifacts) if artifacts is not None else None
    if wanted is not None:
        query = query.filter(model.artifact.in_(wanted))
    items = [verify_row(row) for row in query.order_by(model.artifact).all()]
    if wanted is not None:
        served = {item["artifact"] for item in items}
        items += [
            {"artifact": name, "ok": False, "problem": "nessun modello in produzione nel registro"}
            for name in wanted
            if name not in served
        ]
    problems = [item for item in items if not item["ok"]]
    return {"ok": not problems and bool(items), "checked": len(items), "problems": problems, "items": items}


# ---------------------------------------------------------------------------------------------- lettura


def to_dict(row, *, with_features: bool = False) -> dict[str, Any]:
    data = {column.name: getattr(row, column.name) for column in row.__table__.columns}
    for name in ("created_at", "promoted_at"):
        if data.get(name) is not None:
            data[name] = data[name].isoformat()
    if not with_features:
        data.pop("feature_names", None)
    return data


def list_history(
    session,
    *,
    market: str | None = None,
    artifact: str | None = None,
    source: str | None = None,
    in_production: bool | None = None,
    limit: int = 100,
    offset: int = 0,
    with_features: bool = False,
) -> dict[str, Any]:
    model = _model()
    query = session.query(model)
    if market:
        query = query.filter(model.market == market)
    if artifact:
        query = query.filter(model.artifact == artifact)
    if source:
        query = query.filter(model.source == source)
    if in_production is not None:
        query = query.filter(model.in_production.is_(in_production))
    total = query.count()
    rows = query.order_by(model.created_at.desc()).offset(max(0, offset)).limit(max(1, min(limit, 500))).all()
    return {"total": total, "items": [to_dict(row, with_features=with_features) for row in rows]}


def _float(value: Any) -> float | None:
    try:
        number = None if value is None else float(value)
    except (TypeError, ValueError):
        return None
    return number if number is None or math.isfinite(number) else None


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return value


def _jsonable(value: Any) -> Any:
    """Valore salvabile in una colonna JSON. NaN e infinito diventano null: Postgres li rifiuta nel JSON
    (es. il parametro `missing=nan` dei modelli a gradient boosting)."""
    if value is None:
        return None
    import json

    return _finite(json.loads(json.dumps(value, default=str)))


def read_file_bytes(path: str | Path) -> bytes:
    return Path(path).read_bytes()
