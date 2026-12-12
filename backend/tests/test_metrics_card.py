from __future__ import annotations

import numpy as np

from backend.src.app.ml.evaluation.metrics_card import bet_summary, metrics_card


def _data(n=800, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=n)
    p = 1 / (1 + np.exp(-x))
    y = (rng.random(n) < p).astype(int)
    return y, p


def test_card_has_every_metric_family_with_references():
    y, p = _data()
    odds = 1 / np.clip(p * 1.06, 0.01, 0.99)
    card = metrics_card(
        y,
        p,
        p_base=np.full(len(y), 0.5),
        p_market=p,
        odds_yes=odds,
        odds_no=1 / np.clip((1 - p) * 1.06, 0.01, 0.99),
    )
    assert card["version"] == "metrics_card_v1" and card["status"] == "ok"
    assert {"log_loss", "brier", "ece", "auc", "reliability"} <= set(
        card["probability"]
    )
    thresholds = card["classification"]["thresholds"]
    assert set(thresholds) == {"standard", "base_rate", "best_f1", "youden"}
    std = thresholds["standard"]
    assert set(std["confusion_matrix"]) == {"tn", "fp", "fn", "tp"} and {
        "precision",
        "recall",
        "f1",
    } <= set(std["class1"])
    assert card["vs_base_rate"]["log_loss"] < 0
    assert (
        card["market"]["rows"] == len(y)
        and abs(card["market"]["model_minus_market"]["log_loss"]) < 1e-9
    )
    assert (
        card["bets"]["value_edge_0pct"]["bets"] == 0
    )  # margine 6%: nessun valore se il modello = mercato


def test_single_class_and_bet_summary():
    assert metrics_card([1, 1, 1], [0.6, 0.7, 0.8])["status"] == "single_class_or_empty"
    s = bet_summary(np.array([True, False, True, True]), np.array([2.0, 2.0, 2.0, 2.0]))
    assert s["bets"] == 4 and abs(s["roi"] - 0.5) < 1e-9 and s["hit_rate"] == 0.75
