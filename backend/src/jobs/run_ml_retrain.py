"""Job «Retrain modelli ML» (processo figlio del worker report-scheduler).

  python -m backend.src.jobs.run_ml_retrain [--no-promote] [--only v4|extra]

Scrive l'esito in ``scheduled_job_setting`` (job ``ml_retrain``) e il riepilogo nel log.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import UTC, datetime

from backend.src.app.core.config import get_settings
from backend.src.app.core.env_files import load_backend_env_files
from backend.src.app.db.session import SessionLocal
from backend.src.app.observability.context import ensure_correlation_id
from backend.src.app.observability.setup import setup_observability

load_backend_env_files(override=False)
logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    from backend.src.app.ml.training.production_retrain import run_production_retrain
    from backend.src.app.services.scheduled_job_settings import (
        ML_RETRAIN_JOB_KEY,
        mark_job_run,
    )

    parser = argparse.ArgumentParser(description="Retrain modelli tennis serviti (gate + bucket)")
    parser.add_argument("--no-promote", action="store_true", help="Addestra e registra senza promuovere")
    parser.add_argument("--only", choices=["v4", "extra"], default=None)
    parser.add_argument("--no-job-status", action="store_true", help="Non aggiornare lo stato del job")
    args = parser.parse_args(argv)

    settings = get_settings()
    setup_observability(settings)
    logging.basicConfig(level=logging.INFO)
    job_id = f"ml_retrain_{datetime.now(UTC):%Y%m%dT%H%M%S}"
    ensure_correlation_id(f"{job_id}-{os.getpid()}")
    targets = (args.only,) if args.only else ("v4", "extra")
    status = "failed"
    try:
        summary = run_production_retrain(job_id=job_id, promote=not args.no_promote, targets=targets)
        status = "completed" if summary.get("ok") else "completed_with_errors"
        compact = {k: summary.get(k) for k in ("job_id", "source", "promoted", "not_promoted", "duration_seconds", "ok")}
        compact["dataset"] = {k: summary["dataset"].get(k) for k in ("rows", "rows_with_odds", "rows_with_score", "date_from", "date_to", "seconds")}
        check = summary.get("bucket_check") or {}
        compact["bucket_check"] = {"ok": check.get("ok"), "checked": check.get("checked"), "problems": check.get("problems")}
        compact["baseline"] = summary.get("baseline")
        logger.info("ml_retrain riepilogo %s", json.dumps(compact, default=str, ensure_ascii=False))
    except Exception:
        logger.exception("ml_retrain fallito")
    finally:
        if not args.no_job_status:
            with SessionLocal() as db:
                mark_job_run(db, settings, ML_RETRAIN_JOB_KEY, status)
    return {"completed": 0, "completed_with_errors": 2}.get(status, 1)


if __name__ == "__main__":
    raise SystemExit(main())
