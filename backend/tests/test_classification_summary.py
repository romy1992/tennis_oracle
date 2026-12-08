"""Test del riepilogo di classificazione condiviso e della sua presenza nei mercati."""

import json
import unittest

import pandas as pd

from backend.src.app.ml.evaluation.classification_summary import (
    classification_summary,
    in_sample_classification_summary,
)
from backend.src.app.ml.training.train_first_set_winner import _simple_classification_metrics
from backend.src.app.ml.training.train_over_under_games import _classification_and_roi_metrics


class ClassificationSummaryTest(unittest.TestCase):
    def test_valori_e_serializzabile_json(self):
        y = [1, 0, 1, 0, 1]
        p = [0.9, 0.2, 0.4, 0.6, 0.8]  # pred 1,0,0,1,1 -> tn=1 fp=1 fn=1 tp=2
        s = classification_summary(y, p)
        self.assertEqual(s["sample_size"], 5)
        self.assertEqual(s["confusion_matrix"], {"tn": 1, "fp": 1, "fn": 1, "tp": 2})
        self.assertAlmostEqual(s["accuracy"], 0.6)
        self.assertAlmostEqual(s["positive_rate"], 0.6)
        self.assertAlmostEqual(s["majority_accuracy"], 0.6)
        report = s["classification_report"]
        for key in ("0", "1", "macro avg", "weighted avg"):
            self.assertIn(key, report)
        self.assertAlmostEqual(report["1"]["precision"], 2 / 3, places=4)
        json.dumps(s)

    def test_nan_esclusi_e_vuoto_none(self):
        s = classification_summary([1, 0, None], [0.9, float("nan"), 0.1])
        self.assertEqual(s["sample_size"], 1)
        self.assertIsNone(classification_summary([], []))

    def test_non_solleva_su_input_errato(self):
        self.assertIsNone(classification_summary(["a"], [0.5]))

    def test_in_sample_non_solleva(self):
        self.assertIsNone(in_sample_classification_summary(object(), None, [1, 0]))


class ClassificationPresenteNeiMercatiTest(unittest.TestCase):
    def test_first_set_winner_ha_chiave_classification(self):
        y = pd.Series([1, 0, 1, 0])
        m = _simple_classification_metrics(y, pd.Series([0.9, 0.1, 0.9, 0.1]))
        self.assertEqual(m["classification"]["confusion_matrix"]["tp"], 2)

    def test_over_under_games_ha_chiave_classification(self):
        y = pd.Series([1, 0, 1, 0])
        m = _classification_and_roi_metrics(y, pd.Series([0.9, 0.1, 0.9, 0.1]), pd.DataFrame(index=y.index))
        self.assertEqual(m["classification"]["accuracy"], 1.0)
