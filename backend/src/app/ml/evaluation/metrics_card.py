"""Scheda metriche completa di un modello binario (stessa struttura del calcio, `metrics_card_v1`): si salva con
il run e si usa per giudicarlo. Ogni metrica e' affiancata al suo riferimento, perche' da sola inganna.

- probabilita': log loss, Brier, ECE, AUC, tabella di affidabilita';
- classificazione: accuracy, matrice di confusione, precision/recall/F1 per classe a piu' soglie, lift;
- riferimenti: frequenza storica e bookmaker senza margine (stesse righe);
- giocate: value bet (probabilita' x quota > 1 + margine) con ROI e intervallo bootstrap."""

from __future__ import annotations

from typing import Any

import numpy as np
from sklearn.metrics import (
    brier_score_loss,
    log_loss,
    precision_recall_fscore_support,
    roc_auc_score,
    roc_curve,
)

VALUE_EDGES = (0.0, 0.05)
BOOTSTRAP = 2000


def _clip(p: Any) -> np.ndarray:
    return np.clip(np.asarray(p, dtype=float).reshape(-1), 1e-6, 1 - 1e-6)


def probability_metrics(
    y: np.ndarray, p: np.ndarray, n_bins: int = 10
) -> dict[str, Any]:
    bins = np.minimum((p * n_bins).astype(int), n_bins - 1)
    table, ece = [], 0.0
    for b in range(n_bins):
        m = bins == b
        if m.any():
            gap = abs(float(p[m].mean()) - float(y[m].mean()))
            ece += float(m.mean()) * gap
            table.append(
                {
                    "bin": b,
                    "n": int(m.sum()),
                    "predicted": float(p[m].mean()),
                    "observed": float(y[m].mean()),
                }
            )
    return {
        "log_loss": float(log_loss(y, p, labels=[0, 1])),
        "brier": float(brier_score_loss(y, p)),
        "ece": float(ece),
        "auc": float(roc_auc_score(y, p)) if np.unique(y).size == 2 else None,
        "sample_size": len(y),
        "reliability": table,
    }


def _threshold_metrics(y: np.ndarray, pred: np.ndarray) -> dict[str, Any]:
    tn = int(((pred == 0) & (y == 0)).sum())
    fp = int(((pred == 1) & (y == 0)).sum())
    fn = int(((pred == 0) & (y == 1)).sum())
    tp = int(((pred == 1) & (y == 1)).sum())
    precision, recall, f1, support = precision_recall_fscore_support(
        y, pred, labels=[0, 1], zero_division=0
    )
    return {
        "accuracy": float((y == pred).mean()),
        "confusion_matrix": {"tn": tn, "fp": fp, "fn": fn, "tp": tp},
        **{
            f"class{k}": {
                "precision": float(precision[k]),
                "recall": float(recall[k]),
                "f1": float(f1[k]),
                "support": int(support[k]),
            }
            for k in (0, 1)
        },
    }


def classification(y: np.ndarray, p: np.ndarray) -> dict[str, Any]:
    rate = float(y.mean())
    grid = np.unique(np.quantile(p, np.linspace(0.02, 0.98, 97)))
    f1s = [
        precision_recall_fscore_support(
            y, (p >= t).astype(int), labels=[0, 1], zero_division=0
        )[2][1]
        for t in grid
    ]
    fpr, tpr, thr = roc_curve(y, p)
    thresholds = {
        "standard": 0.5,
        "base_rate": float(np.quantile(p, 1.0 - rate)),
        "best_f1": float(grid[int(np.argmax(f1s))]),
        "youden": float(np.clip(thr[int(np.argmax(tpr - fpr))], 0.0, 1.0)),
    }
    order = np.argsort(-p)
    lift = {}
    for pct in (1, 5, 10, 20):
        top = order[: max(1, int(len(p) * pct / 100))]
        hit = float(y[top].mean())
        lift[f"top_{pct}pct"] = {
            "n": len(top),
            "event_rate": hit,
            "lift": hit / rate if rate else None,
        }
    return {
        "status": "ok",
        "positive_rate": rate,
        "majority_accuracy": max(rate, 1.0 - rate),
        "thresholds": {
            k: {"threshold": t, **_threshold_metrics(y, (p >= t).astype(int))}
            for k, t in thresholds.items()
        },
        "lift": lift,
    }


def _short(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m.get(k) for k in ("log_loss", "brier", "ece", "auc", "sample_size")}


def bet_summary(won: np.ndarray, odds: np.ndarray, seed: int = 0) -> dict[str, Any]:
    n = len(won)
    if n == 0:
        return {"bets": 0}
    profit = np.where(won, odds - 1.0, -1.0)
    boots = profit[
        np.random.default_rng(seed).integers(0, n, size=(BOOTSTRAP, n))
    ].mean(axis=1)
    lo, hi = np.percentile(boots, [2.5, 97.5])
    return {
        "bets": n,
        "hit_rate": float(won.mean()),
        "avg_odds": float(odds.mean()),
        "roi": float(profit.mean()),
        "roi_ci95": [float(lo), float(hi)],
        "positive_for_sure": bool(lo > 0),
    }


def _odds(values: Any, n: int) -> np.ndarray:
    o = np.asarray(
        np.full(n, np.nan) if values is None else values, dtype=float
    ).reshape(-1)
    return np.where(np.isfinite(o) & (o > 1), o, np.nan)


def metrics_card(
    y_true: Any,
    p: Any,
    *,
    p_base: Any = None,
    p_market: Any = None,
    odds_yes: Any = None,
    odds_no: Any = None,
) -> dict[str, Any]:
    """`p`: probabilita' della classe 1. Facoltativi sulle stesse righe: frequenza storica, bookmaker senza
    margine, quote dei due lati (<=1 o NaN = assente)."""
    y = np.asarray(y_true, dtype=int).reshape(-1)
    pp = _clip(p)
    card: dict[str, Any] = {"version": "metrics_card_v1", "sample_size": len(y)}
    if len(y) == 0 or np.unique(y).size < 2:
        card["status"] = "single_class_or_empty"
        return card
    card["status"] = "ok"
    card["probability"] = probability_metrics(y, pp)
    card["classification"] = classification(y, pp)
    base = _clip(np.full(len(y), y.mean()) if p_base is None else p_base)
    card["base_rate"] = {
        **_short(probability_metrics(y, base)),
        "source": "frequenza delle stesse righe"
        if p_base is None
        else "frequenza del training",
    }
    card["vs_base_rate"] = {
        k: card["probability"][k] - card["base_rate"][k] for k in ("log_loss", "brier")
    }
    if p_market is not None:
        pm = np.asarray(p_market, dtype=float).reshape(-1)
        ok = np.isfinite(pm) & (pm > 0) & (pm < 1)
        if ok.sum() >= 30 and np.unique(y[ok]).size == 2:
            model_rows, market_rows = (
                _short(probability_metrics(y[ok], pp[ok])),
                _short(probability_metrics(y[ok], _clip(pm[ok]))),
            )
            card["market"] = {
                "rows": int(ok.sum()),
                "coverage": float(ok.mean()),
                "model": model_rows,
                "bookmaker_no_vig": market_rows,
                "model_minus_market": {
                    k: model_rows[k] - market_rows[k] for k in ("log_loss", "brier")
                },
                "model_beats_market_log_loss": bool(
                    model_rows["log_loss"] < market_rows["log_loss"]
                ),
            }
    if odds_yes is not None or odds_no is not None:
        oy, on = _odds(odds_yes, len(y)), _odds(odds_no, len(y))
        bets: dict[str, Any] = {
            "odds_rows": int((np.isfinite(oy) | np.isfinite(on)).sum())
        }
        for edge in VALUE_EDGES:
            ev_yes, ev_no = (
                np.nan_to_num(pp * oy - 1.0, nan=-1),
                np.nan_to_num((1.0 - pp) * on - 1.0, nan=-1),
            )
            take_yes = (ev_yes > edge) & (ev_yes >= ev_no)
            take_no = (ev_no > edge) & ~take_yes
            bets[f"value_edge_{int(edge * 100)}pct"] = {
                **bet_summary(
                    np.concatenate([y[take_yes] == 1, y[take_no] == 0]),
                    np.concatenate([oy[take_yes], on[take_no]]),
                ),
                "yes_bets": int(take_yes.sum()),
                "no_bets": int(take_no.sum()),
            }
        card["bets"] = bets
    return card
