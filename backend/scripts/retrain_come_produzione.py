"""Retrain in locale con la STESSA ricetta del job di produzione (dataset dal DB, gate, storico).

  python -m backend.scripts.retrain_come_produzione [--only v4|extra] [--no-promote] [--workdir DIR]

Usa il DB di ``DATABASE_URL``. Senza variabili ``ARCHIVE_BUCKET_*`` registra lo storico ma non promuove
(la produzione legge solo file presenti nel bucket).
"""

from __future__ import annotations

import argparse
import json
import logging

from backend.src.app.core.env_files import load_backend_env_files

load_backend_env_files(override=False)


def main() -> int:
    from backend.src.app.ml.training.production_retrain import run_production_retrain

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["v4", "extra"], default=None)
    parser.add_argument("--no-promote", action="store_true")
    parser.add_argument("--workdir", default=None, help="Cartella dove lasciare dataset e pkl (default: temporanea)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    summary = run_production_retrain(
        job_id="locale",
        promote=not args.no_promote,
        targets=(args.only,) if args.only else ("v4", "extra"),
        workdir=args.workdir,
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "results"}, indent=2, default=str, ensure_ascii=False))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
