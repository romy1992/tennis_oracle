"""Mercati extra v2: numero di set, vincitore 1 set, Over/Under game, handicap game.

Addestra e valuta, SOLO in locale e dal CSV
``tennis_winner_dataset_with_odds_v3.csv.gz``, quattro famiglie di mercati i cui
target sono ricavati da ``atp_score`` (vedi ``atp_score_targets.py``):

* ``number_of_sets``: best-of-3, 1 = tre set, 0 = due set (best-of-5 a parte:
  1 = quattro o cinque set, 0 = tre set);
* ``first_set_winner``: 1 = player_1 vince il primo set;
* ``over_under_games_<linea>``: 1 = game totali > linea (20.5 / 21.5 / 22.5);
* ``handicap_p1_<linea>``: handicap game SU PLAYER_1 con linee +-2.5/3.5/4.5.
  Il target e' 1 se ``game_p1 - game_p2 + linea > 0``. Esempio: ``-3.5`` =
  player_1 da' 3.5 game (copre se vince con >= 4 game di scarto); ``+3.5`` =
  li riceve (copre se perde con <= 3 di scarto o vince). Le linee di
  player_2 sono il complemento esatto (P(p2 copre +x) = 1 - P(p1 copre -x)),
  quindi non servono modelli separati.

Due dataset (stesso split temporale del progetto: ultimo 20% per data):

* ``S``: tutte le partite con punteggio valido dal 2012 (solo feature
  serving-safe, SENZA anagrafica ATP e SENZA quote);
* ``O``: sottoinsieme di S con quote del vincitore valide (2022-2024, poche
  righe): permette il confronto con la baseline di mercato e l'uso delle quote
  come feature (``features_odds``).

Baseline per mercato: classe piu' frequente; regressione logistica sul solo
``elo_diff``; (solo O) regressione logistica sulla sola probabilita' implicita
del vincitore dalle quote. Nessun mercato viene collegato al serving: i
modelli finali (rifittati su tutto il dataset, metriche SOLO da holdout) vanno
in una cartella separata (``backend/data/models/extra_v2``).

Uso::

    taskset -c 3 python -m backend.src.app.ml.training.train_extra_markets_v2 \\
        --output-dir backend/data/models/extra_v2
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import pickle
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[5]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.src.app.ml.datasets.atp_score_targets import (  # noqa: E402
    add_score_targets,
    handicap_target,
    over_target,
)
from backend.src.app.ml.evaluation.classification_summary import classification_summary  # noqa: E402
from backend.src.app.ml.model_versioning import MODELS_DIR, PROCESSED_DATA_DIR  # noqa: E402
from backend.src.app.ml.training.train_baseline import (  # noqa: E402
    ENRICHMENT_FEATURE_COLUMNS,
    ODDS_FEATURE_COLUMNS,
    build_preprocessor,
    filter_rows_with_valid_odds,
    selected_feature_columns,
    temporal_train_test_split,
)

logger = logging.getLogger(__name__)

MODEL_VERSION = "extra_v2"
DEFAULT_CSV = Path(PROCESSED_DATA_DIR) / "tennis_winner_dataset_with_odds_v3.csv.gz"
DEFAULT_OUTPUT_DIR = Path(MODELS_DIR) / MODEL_VERSION
MIN_DATE = "2012-01-01"  # prima di questa data Elo/ranking sono quasi tutti default
VALIDATION_FRACTION = 0.15
OVER_UNDER_LINES = (20.5, 21.5, 22.5)
HANDICAP_LINES = (-4.5, -3.5, -2.5, 2.5, 3.5, 4.5)
FIRST_SET_GAMES_LINES = (8.5, 9.5, 10.5)
MIN_ROWS_FOR_MODEL = 2000  # sotto questa soglia di train+test: solo descrittivo
MIN_IMPROVEMENT_LOGLOSS = 0.001

DERIVED_FEATURES = ["abs_elo_diff", "abs_surface_elo_diff", "abs_rank_diff"]
ODDS_MODEL_FEATURES = ["avg_market_prob_player_1", "avg_bookmaker_margin", "market_abs_gap", "market_logit"]
# Variante compatta (poche feature, poco rischio di overfitting sulle sole ~15k righe con quote).
COMPACT_ODDS_FEATURES = [
    "surface", "market_logit", "market_abs_gap", "avg_bookmaker_margin",
    "elo_diff", "surface_elo_diff", "abs_elo_diff",
]


def line_tag(line: float) -> str:
    text = f"{abs(line):g}".replace(".", "_")
    if line < 0:
        return f"minus{text}"
    return f"plus{text}" if line > 0 else text


def market_specs() -> list[dict[str, Any]]:
    """Elenco dei mercati best-of-3: nome, descrizione e funzione target."""
    specs: list[dict[str, Any]] = [
        {
            "market": "number_of_sets",
            "label": "Numero di set (1 = 3 set, 0 = 2 set)",
            "target": lambda frame: (frame["sets_played"] == 3).astype(int),
        },
        {
            "market": "first_set_winner",
            "label": "Vincitore 1 set (1 = player_1)",
            "target": lambda frame: frame["first_set_p1"].astype(int),
        },
    ]
    for line in OVER_UNDER_LINES:
        specs.append(
            {
                "market": f"over_under_games_{str(line).replace('.', '_')}",
                "label": f"Over {line} game totali",
                "line": line,
                "target": lambda frame, line=line: over_target(frame["total_games"], line),
            }
        )
    specs.append(
        {
            "market": "tiebreak_in_match",
            "label": "Almeno un tie-break nel match (1 = si')",
            "target": lambda frame: (frame["tiebreaks"] > 0).astype(int),
        }
    )
    for line in FIRST_SET_GAMES_LINES:
        specs.append(
            {
                "market": f"first_set_over_games_{str(line).replace('.', '_')}",
                "label": f"Over {line} game nel 1 set",
                "line": line,
                "target": lambda frame, line=line: over_target(frame["first_set_games"], line),
            }
        )
    for line in HANDICAP_LINES:
        specs.append(
            {
                "market": f"handicap_p1_{line_tag(line)}",
                "label": f"Handicap game player_1 {line:+g}",
                "line": line,
                "target": lambda frame, line=line: handicap_target(frame["game_diff_p1"], line),
            }
        )
    return specs


def add_derived_features(dataframe: pd.DataFrame) -> pd.DataFrame:
    """Feature derivate pre-partita (riproducibili in serving)."""
    frame = dataframe.copy()
    frame["abs_elo_diff"] = pd.to_numeric(frame["elo_diff"], errors="coerce").abs()
    frame["abs_surface_elo_diff"] = pd.to_numeric(frame["surface_elo_diff"], errors="coerce").abs()
    frame["abs_rank_diff"] = pd.to_numeric(frame["rank_diff"], errors="coerce").abs()
    if "avg_market_prob_player_1" in frame.columns:
        prob = pd.to_numeric(frame["avg_market_prob_player_1"], errors="coerce").clip(0.01, 0.99)
        frame["market_abs_gap"] = (prob - 0.5).abs()
        frame["market_logit"] = np.log(prob / (1.0 - prob))
    return frame


def base_feature_columns(dataframe: pd.DataFrame) -> list[str]:
    """Feature v3 serving-safe: niente anagrafica ATP ne' quote."""
    columns = selected_feature_columns(
        dataframe, model_version="v3", exclude=[*ENRICHMENT_FEATURE_COLUMNS, *ODDS_FEATURE_COLUMNS]
    )
    return [*columns, *[c for c in DERIVED_FEATURES if c in dataframe.columns]]


def load_frames(csv_path: str | Path, *, score_column: str = "atp_score") -> dict[str, pd.DataFrame]:
    """Carica il CSV e prepara i dataset ``S`` (best-of-3), ``O`` (S con quote), ``B5``.

    ``score_column``: ``atp_score`` (storico Sackmann) o ``db_score`` (stesso formato, dai punteggi set per set
    del DB, vedi ``production_retrain``)."""
    raw = pd.read_csv(csv_path, low_memory=False)
    raw = raw[raw[score_column].notna()].copy()
    raw["match_date"] = pd.to_datetime(raw["match_date"], errors="coerce")
    raw = raw[raw["match_date"] >= pd.Timestamp(MIN_DATE)]
    scored = add_score_targets(raw, score_column=score_column)
    scored = scored[scored["score_valid"]].copy()
    scored = add_derived_features(scored)
    bo3 = scored[scored["best_of"] == 3].reset_index(drop=True)
    bo5 = scored[scored["best_of"] == 5].reset_index(drop=True)
    odds = filter_rows_with_valid_odds(bo3)
    odds = add_derived_features(odds)
    return {"S": bo3, "O": odds, "B5": bo5}


def _estimator(kind: str):
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression

    if kind == "logistic_regression":
        return LogisticRegression(C=0.3, max_iter=1000)
    if kind == "hist_gradient_boosting":
        return HistGradientBoostingClassifier(
            max_depth=3,
            learning_rate=0.05,
            max_iter=300,
            l2_regularization=1.0,
            early_stopping=True,
            validation_fraction=0.15,
            n_iter_no_change=20,
            random_state=0,
        )
    raise ValueError(f"Modello sconosciuto: {kind}")


def _pipeline(kind: str, dataframe: pd.DataFrame, columns: list[str]):
    from sklearn.pipeline import Pipeline

    return Pipeline([("preprocess", build_preprocessor(dataframe, columns)), ("model", _estimator(kind))])


def _prob(pipeline, frame: pd.DataFrame, columns: list[str]) -> np.ndarray:
    return pipeline.predict_proba(frame[columns])[:, 1]


def probability_metrics(y_true: Any, prob: Any) -> dict[str, Any]:
    """Log loss, Brier, AUC (None se una sola classe), accuracy e report di classe."""
    from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

    y = np.asarray(y_true, dtype=int)
    p = np.clip(np.asarray(prob, dtype=float), 1e-6, 1 - 1e-6)
    auc = float(roc_auc_score(y, p)) if len(np.unique(y)) > 1 and np.ptp(p) > 0 else 0.5
    summary = classification_summary(y, p)
    return {
        "sample_size": int(y.size),
        "log_loss": round(float(log_loss(y, p, labels=[0, 1])), 6),
        "brier": round(float(brier_score_loss(y, p)), 6),
        "roc_auc": round(auc, 6),
        "accuracy": summary["accuracy"] if summary else None,
        "classification_summary": summary,
    }


def _row_log_loss(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def compare_log_loss(y_true: Any, prob_model: Any, prob_baseline: Any) -> dict[str, float]:
    """Differenza di log loss modello - baseline (negativa = modello migliore), con IC 95%."""
    y = np.asarray(y_true, dtype=int)
    diff = _row_log_loss(y, np.asarray(prob_model, dtype=float)) - _row_log_loss(
        y, np.asarray(prob_baseline, dtype=float)
    )
    mean = float(diff.mean())
    se = float(diff.std(ddof=1) / math.sqrt(len(diff))) if len(diff) > 1 else float("nan")
    return {
        "delta_log_loss": round(mean, 6),
        "ci95_low": round(mean - 1.96 * se, 6),
        "ci95_high": round(mean + 1.96 * se, 6),
    }


def decide(delta: dict[str, float], model_auc: float, baseline_auc: float, enough_data: bool) -> str:
    """Esito sintetico: ``utile`` / ``marginale`` / ``non_utile`` / ``dati_insufficienti``."""
    if not enough_data:
        return "dati_insufficienti"
    if delta["ci95_high"] < 0 and delta["delta_log_loss"] <= -MIN_IMPROVEMENT_LOGLOSS and model_auc > baseline_auc:
        return "utile"
    if delta["delta_log_loss"] < 0 and model_auc >= baseline_auc:
        return "marginale"
    return "non_utile"


def _time_validation_split(train: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    cut = int(len(train) * (1 - VALIDATION_FRACTION))
    return train.iloc[:cut], train.iloc[cut:]


def select_model(
    train: pd.DataFrame, y_train: np.ndarray, columns: list[str], kinds: list[str]
) -> tuple[str, dict[str, float]]:
    """Sceglie il modello sull'ultimo 15% (temporale) del TRAIN: il test non viene usato."""
    from sklearn.metrics import log_loss

    fit_part, val_part = _time_validation_split(train)
    cut = len(fit_part)
    scores: dict[str, float] = {}
    for kind in kinds:
        pipeline = _pipeline(kind, fit_part, columns)
        pipeline.fit(fit_part[columns], y_train[:cut])
        scores[kind] = round(
            float(log_loss(y_train[cut:], np.clip(_prob(pipeline, val_part, columns), 1e-6, 1 - 1e-6), labels=[0, 1])), 6
        )
    return min(scores, key=scores.get), scores  # type: ignore[arg-type]


def _simple_baseline(
    train: pd.DataFrame, y_train: np.ndarray, test: pd.DataFrame, columns: list[str]
) -> np.ndarray:
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    pipeline = Pipeline([("scale", StandardScaler()), ("model", LogisticRegression(max_iter=500))])
    pipeline.fit(train[columns].astype(float), y_train)
    return pipeline.predict_proba(test[columns].astype(float))[:, 1]


def evaluate_market(
    spec: dict[str, Any],
    train: pd.DataFrame,
    test: pd.DataFrame,
    variants: dict[str, list[str]],
    *,
    has_odds: bool,
    kinds: list[str],
) -> dict[str, Any]:
    """Valuta un mercato su un dataset: baseline + una voce per variante di feature.

    ``variants`` mappa nome variante -> colonne. Ritorna anche i pipeline
    addestrati sul solo train (chiave ``_pipelines``, non serializzabile).
    """
    y_train = spec["target"](train).to_numpy(dtype=int)
    y_test = spec["target"](test).to_numpy(dtype=int)
    enough = len(train) + len(test) >= MIN_ROWS_FOR_MODEL and len(np.unique(y_train)) > 1
    result: dict[str, Any] = {
        "market": spec["market"],
        "label": spec["label"],
        "n_train": int(len(train)),
        "n_test": int(len(test)),
        "positive_rate_train": round(float(y_train.mean()), 6),
        "positive_rate_test": round(float(y_test.mean()), 6),
        "baselines": {},
        "variants": {},
    }
    if not enough:
        result["status"] = "dati_insufficienti"
        if len(y_train) and len(y_test):
            result["baselines"]["majority_class"] = probability_metrics(
                y_test, np.full(len(y_test), float(y_train.mean()))
            )
        return result

    majority = np.full(len(test), float(y_train.mean()))
    baseline_probs: dict[str, np.ndarray] = {"majority_class": majority}
    baseline_probs["elo_diff_only"] = _simple_baseline(train, y_train, test, ["elo_diff"])
    if has_odds:
        baseline_probs["market_implied_only"] = _simple_baseline(train, y_train, test, ["market_logit"])
    for name, prob in baseline_probs.items():
        result["baselines"][name] = probability_metrics(y_test, prob)
    best_baseline = min(result["baselines"], key=lambda n: result["baselines"][n]["log_loss"])
    result["best_baseline"] = best_baseline

    pipelines: dict[str, Any] = {}
    probs: dict[str, np.ndarray] = {}
    for variant, columns in variants.items():
        chosen, val_scores = select_model(train, y_train, columns, kinds)
        pipeline = _pipeline(chosen, train, columns)
        pipeline.fit(train[columns], y_train)
        prob = _prob(pipeline, test, columns)
        metrics = probability_metrics(y_test, prob)
        delta = compare_log_loss(y_test, prob, baseline_probs[best_baseline])
        metrics.update(
            {
                "model": chosen,
                "validation_log_loss": val_scores,
                "n_features": len(columns),
                "vs_best_baseline": {"baseline": best_baseline, **delta},
                "decision": decide(
                    delta, metrics["roc_auc"], result["baselines"][best_baseline]["roc_auc"], enough
                ),
            }
        )
        result["variants"][variant] = metrics
        pipelines[variant] = (pipeline, chosen)
        probs[variant] = prob
    result["_pipelines"] = pipelines
    result["_test_probs"] = probs
    result["_y_test"] = y_test
    return result


def refit_and_save(
    spec: dict[str, Any],
    frame: pd.DataFrame,
    variant: str,
    columns: list[str],
    model_kind: str,
    output_dir: Path,
    *,
    dataset: str,
    metrics: dict[str, Any],
) -> Path:
    """Rifitta su TUTTO il dataset (metriche solo da holdout, mai in-sample) e salva il pkl."""
    y = spec["target"](frame).to_numpy(dtype=int)
    pipeline = _pipeline(model_kind, frame, columns)
    pipeline.fit(frame[columns], y)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{spec['market']}__{variant}.pkl"
    artifact = {
        "pipeline": pipeline,
        "feature_columns": columns,
        "market": spec["market"],
        "label": spec["label"],
        "line": spec.get("line"),
        "variant": variant,
        "dataset": dataset,
        "model_name": model_kind,
        "model_version": MODEL_VERSION,
        "trained_until": str(frame["match_date"].max().date()),
        "n_rows": int(len(frame)),
        "decision": metrics.get("decision"),
        "derived_features": "add_derived_features (abs_elo_diff, abs_surface_elo_diff, abs_rank_diff, market_*)",
        "serving_enabled": False,
    }
    with path.open("wb") as handle:
        pickle.dump(artifact, handle)
    return path


def _public(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if not k.startswith("_")}


def run(
    csv_path: str | Path,
    output_dir: str | Path,
    *,
    save_models: bool = True,
    only_markets: tuple[str, ...] | None = None,
    score_column: str = "atp_score",
    holdout_sink: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Valuta e salva i mercati. ``only_markets``: solo quei mercati; il loro
    blocco viene unito al ``metrics.json`` esistente (gli altri pkl restano intatti).

    ``holdout_sink``: se passato, riceve split e probabilita' di holdout di ogni pkl salvato (gate di promozione)."""
    frames = load_frames(csv_path, score_column=score_column)
    output = Path(output_dir)
    base_cols = base_feature_columns(frames["S"])
    odds_cols = [*base_cols, *ODDS_MODEL_FEATURES]
    specs = [spec for spec in market_specs() if only_markets is None or spec["market"] in only_markets]
    if only_markets is not None and not specs:
        raise ValueError(f"nessun mercato tra {only_markets}")
    report: dict[str, Any] = {
        "model_version": MODEL_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "csv": str(csv_path),
        "min_date": MIN_DATE,
        "split": "temporale, ultimo 20% per data come train_baseline.py",
        "serving_enabled": False,
        "notes": [
            "Feature serving-safe: niente anagrafica ATP (eta', altezza, mano, livello, round, best_of).",
            "Metriche SOLO da holdout (modello fittato sul train); i pkl sono rifittati su tutto il dataset.",
            "Ritiri/walkover/default e set non validi esclusi; best-of-5 riportati a parte.",
            "Le quote usate sono quelle del vincitore; non esistono quote storiche per questi mercati nel CSV, "
            "quindi nessun ROI.",
        ],
        "datasets": {},
        "markets": {},
    }
    splits = {name: temporal_train_test_split(frames[name], target_column="target_player_1_win") for name in ("S", "O")}
    for name, split in splits.items():
        report["datasets"][name] = {
            "rows": int(len(frames[name])),
            "train": [int(len(split.train)), split.train_start, split.train_end],
            "test": [int(len(split.test)), split.test_start, split.test_end],
        }
    kinds = ["logistic_regression", "hist_gradient_boosting"]
    saved: list[str] = []
    if holdout_sink is not None:
        holdout_sink["splits"] = splits
        holdout_sink["frames"] = frames
        holdout_sink.setdefault("artifacts", {})
    for spec in specs:
        entry: dict[str, Any] = {"label": spec["label"], "datasets": {}}
        results_s = evaluate_market(
            spec, splits["S"].train, splits["S"].test, {"features": base_cols}, has_odds=False, kinds=kinds
        )
        entry["datasets"]["S"] = _public(results_s)
        results_o = evaluate_market(
            spec,
            splits["O"].train,
            splits["O"].test,
            {"features": base_cols, "features_odds": odds_cols, "odds_compact": COMPACT_ODDS_FEATURES},
            has_odds=True,
            kinds=kinds,
        )
        entry["datasets"]["O"] = _public(results_o)
        # Modello S (piu' dati) valutato sulle partite del test di O: stesse righe, stessa baseline.
        if "_pipelines" in results_s and "_pipelines" in results_o:
            pipeline_s, _ = results_s["_pipelines"]["features"]
            test_o = splits["O"].test
            if splits["S"].train_end is not None and splits["O"].test_start is not None and (
                pd.Timestamp(splits["S"].train_end) < pd.Timestamp(splits["O"].test_start)
            ):
                prob = _prob(pipeline_s, test_o, base_cols)
                y_o = results_o["_y_test"]
                m = probability_metrics(y_o, prob)
                base_name = results_o["best_baseline"]
                base_prob = np.full(len(test_o), results_o["positive_rate_train"])
                if base_name != "majority_class":
                    y_train_o = spec["target"](splits["O"].train).to_numpy(dtype=int)
                    cols = ["elo_diff"] if base_name == "elo_diff_only" else ["market_logit"]
                    base_prob = _simple_baseline(splits["O"].train, y_train_o, test_o, cols)
                m["vs_best_baseline"] = {"baseline": base_name, **compare_log_loss(y_o, prob, base_prob)}
                entry["datasets"]["O"]["variants"]["features_trained_on_S"] = m
        if save_models:
            for dataset_name, results in (("S", results_s), ("O", results_o)):
                for variant, (_pipeline_obj, kind) in results.get("_pipelines", {}).items():
                    if dataset_name == "O" and variant == "features":
                        continue  # ridondante: la stessa variante su S ha piu' dati
                    if dataset_name == "S":
                        columns, frame = base_cols, frames["S"]
                    else:
                        columns = {"features_odds": odds_cols, "odds_compact": COMPACT_ODDS_FEATURES}.get(
                            variant, base_cols
                        )
                        frame = frames["O"]
                    variant_name = f"{variant}_{dataset_name}"
                    path = refit_and_save(
                        spec, frame, variant_name, columns, kind, output,
                        dataset=dataset_name, metrics=results["variants"][variant],
                    )
                    saved.append(path.name)
                    if holdout_sink is not None:
                        holdout_sink["artifacts"][path.stem] = {
                            "dataset": dataset_name,
                            "market": spec["market"],
                            "variant": variant_name,
                            "y": results["_y_test"],
                            "p": results["_test_probs"][variant],
                            "metrics": results["variants"][variant],
                            "target": spec["target"],
                        }
        report["markets"][spec["market"]] = entry
        logger.info("Mercato %s completato", spec["market"])

    report["best_of_5"] = evaluate_best_of_5(frames["B5"], base_cols)
    report["saved_models"] = saved
    if save_models and only_markets is not None:
        report = _merge_into_existing_metrics(output / "metrics.json", report)
    if save_models:
        output.mkdir(parents=True, exist_ok=True)
        (output / "metrics.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False, default=_json_default), encoding="utf-8"
        )
    return report


def _merge_into_existing_metrics(path: Path, partial: dict[str, Any]) -> dict[str, Any]:
    """Aggiorna nel metrics.json esistente solo i mercati appena addestrati."""
    if not path.exists():
        return partial
    merged = json.loads(path.read_text(encoding="utf-8"))
    merged.setdefault("markets", {}).update(partial["markets"])
    merged["saved_models"] = sorted({*merged.get("saved_models", []), *partial["saved_models"]})
    merged.setdefault("partial_updates", []).append(
        {"generated_at": partial["generated_at"], "markets": sorted(partial["markets"])}
    )
    return merged


def evaluate_best_of_5(frame: pd.DataFrame, columns: list[str]) -> dict[str, Any]:
    """Best-of-5 (Slam): numero di set (1 = 4-5 set, 0 = 3 set). Pochi dati: solo regressione logistica."""
    split = temporal_train_test_split(frame, target_column="target_player_1_win")
    spec = {
        "market": "number_of_sets_bo5",
        "label": "Best-of-5: 4-5 set (1) vs 3 set (0)",
        "target": lambda f: (f["sets_played"] >= 4).astype(int),
    }
    result = evaluate_market(
        spec, split.train, split.test, {"features": columns}, has_odds=False, kinds=["logistic_regression"]
    )
    result = _public(result)
    result["status"] = result.get("status", "descrittivo: campione piccolo, non adatto al serving")
    return result


def _json_default(value: Any) -> Any:
    if isinstance(value, (np.integer, np.floating)):
        return value.item()
    if isinstance(value, (pd.Timestamp, datetime)):
        return str(value)
    raise TypeError(f"Non serializzabile: {type(value)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Mercati extra v2 (set, 1 set, O/U game, handicap game).")
    parser.add_argument("--csv", default=str(DEFAULT_CSV))
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--no-save", action="store_true", help="Solo valutazione, nessun file scritto.")
    parser.add_argument(
        "--markets", nargs="+", default=None,
        help="Solo questi mercati (es. tiebreak_in_match): metriche unite al metrics.json esistente.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    only = tuple(args.markets) if args.markets else None
    report = run(args.csv, args.output_dir, save_models=not args.no_save, only_markets=only)
    print(f"Mercati valutati: {len(report['markets'])}; modelli salvati: {len(report['saved_models'])}")


if __name__ == "__main__":
    main()
