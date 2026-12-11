"""Test dei target da atp_score e della valutazione dei mercati extra v2."""

import math
import unittest

import numpy as np
import pandas as pd

from backend.src.app.ml.datasets.atp_score_targets import (
    add_score_targets,
    handicap_target,
    over_target,
    parse_atp_score,
)
from backend.src.app.ml.training.train_extra_markets_v2 import (
    compare_log_loss,
    decide,
    evaluate_market,
    line_tag,
    market_specs,
    probability_metrics,
)


class ParseAtpScoreTest(unittest.TestCase):
    def test_tre_set_con_tiebreak(self):
        parsed = parse_atp_score("6-4 3-6 7-6(5)")
        self.assertEqual(parsed["best_of"], 3)
        self.assertEqual((parsed["winner_sets"], parsed["loser_sets"]), (2, 1))

    def test_ritiri_walkover_e_match_tiebreak_esclusi(self):
        for score in ["6-4 3-2 RET", "W/O", "DEF", "6-4 3-6 [10-7]", "6-4", "", None, float("nan"), "6-4 6-4 6-4 6-4"]:
            self.assertIsNone(parse_atp_score(score), msg=str(score))

    def test_best_of_5(self):
        parsed = parse_atp_score("6-4 3-6 6-3 6-2")
        self.assertEqual(parsed["best_of"], 5)
        self.assertEqual((parsed["winner_sets"], parsed["loser_sets"]), (3, 1))

    def test_set_non_valido(self):
        self.assertIsNone(parse_atp_score("6-5 6-4"))


class ScoreTargetsTest(unittest.TestCase):
    def setUp(self):
        self.df = pd.DataFrame(
            {
                "atp_score": ["6-4 3-6 7-6(5)", "6-4 3-6 7-6(5)", "6-1 6-2", "6-1 RET"],
                "target_player_1_win": [1, 0, 0, 1],
            }
        )

    def test_orientamento_su_player_1(self):
        out = add_score_targets(self.df)
        # Riga 0: player_1 vince 6-4 3-6 7-6 -> games 16-16? 6+3+7=16, 4+6+6=16
        self.assertEqual(out.loc[0, "games_p1"], 16)
        self.assertEqual(out.loc[0, "first_set_p1"], 1)
        self.assertEqual(out.loc[0, "sets_played"], 3)
        # Riga 1: stesso punteggio ma vince player_2: il primo set va a player_2
        self.assertEqual(out.loc[1, "first_set_p1"], 0)
        self.assertEqual((out.loc[1, "sets_p1"], out.loc[1, "sets_p2"]), (1, 2))
        # Riga 2: 6-1 6-2 vinto da player_2 -> diff game p1 = 3 - 12 = -9
        self.assertEqual(out.loc[2, "game_diff_p1"], -9)
        self.assertEqual(out.loc[2, "total_games"], 15)
        # Tie-break (set 7-6) e game del 1 set
        self.assertEqual((out.loc[0, "tiebreaks"], out.loc[0, "first_set_games"]), (1, 10))
        self.assertEqual((out.loc[2, "tiebreaks"], out.loc[2, "first_set_games"]), (0, 7))
        # Riga 3: ritiro scartato
        self.assertFalse(out.loc[3, "score_valid"])
        self.assertTrue(math.isnan(out.loc[3, "total_games"]))

    def test_non_modifica_input(self):
        add_score_targets(self.df)
        self.assertEqual(list(self.df.columns), ["atp_score", "target_player_1_win"])

    def test_over_e_handicap(self):
        totals = pd.Series([20, 21, 22])
        self.assertEqual(over_target(totals, 20.5).tolist(), [0, 1, 1])
        diff = pd.Series([-3, 3, 4, 0])
        self.assertEqual(handicap_target(diff, -3.5).tolist(), [0, 0, 1, 0])
        self.assertEqual(handicap_target(diff, 3.5).tolist(), [1, 1, 1, 1])
        self.assertEqual(handicap_target(diff, 2.5).tolist(), [0, 1, 1, 1])

    def test_handicap_complementare(self):
        diff = pd.Series(range(-12, 13))
        p1_minus = handicap_target(diff, -3.5)
        p2_plus = ((-diff + 3.5) > 0).astype(int)  # player_2 con +3.5
        self.assertTrue(((p1_minus + p2_plus) == 1).all())


class EvaluationTest(unittest.TestCase):
    def test_metriche_e_baseline_perfetta(self):
        y = np.array([0, 1, 0, 1, 1, 0])
        m = probability_metrics(y, np.array([0.1, 0.9, 0.2, 0.8, 0.7, 0.3]))
        self.assertEqual(m["roc_auc"], 1.0)
        self.assertEqual(m["accuracy"], 1.0)
        self.assertLess(m["log_loss"], 0.4)
        self.assertEqual(m["classification_summary"]["confusion_matrix"], {"tn": 3, "fp": 0, "fn": 0, "tp": 3})

    def test_confronto_log_loss_e_decisione(self):
        rng = np.random.default_rng(0)
        y = rng.integers(0, 2, 2000)
        good = np.where(y == 1, 0.7, 0.3)
        base = np.full(2000, 0.5)
        delta = compare_log_loss(y, good, base)
        self.assertLess(delta["ci95_high"], 0)
        self.assertEqual(decide(delta, 0.8, 0.5, True), "utile")
        self.assertEqual(decide(delta, 0.8, 0.5, False), "dati_insufficienti")
        worse = compare_log_loss(y, base, good)
        self.assertEqual(decide(worse, 0.5, 0.8, True), "non_utile")

    def test_nomi_mercato_e_linee(self):
        names = [spec["market"] for spec in market_specs()]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("handicap_p1_minus3_5", names)
        self.assertIn("handicap_p1_plus2_5", names)
        self.assertIn("over_under_games_20_5", names)
        self.assertIn("tiebreak_in_match", names)
        self.assertIn("first_set_over_games_9_5", names)
        self.assertEqual(line_tag(-3.5), "minus3_5")

    def test_evaluate_market_dati_sintetici(self):
        rng = np.random.default_rng(1)
        n = 3000
        elo = rng.normal(0, 100, n)
        frame = pd.DataFrame(
            {
                "match_date": pd.date_range("2022-01-01", periods=n, freq="h"),
                "elo_diff": elo,
                "surface": rng.choice(["Hard", "Clay"], n),
                "game_diff_p1": np.round(elo / 40 + rng.normal(0, 3, n)).astype(int),
            }
        )
        train, test = frame.iloc[:2400].reset_index(drop=True), frame.iloc[2400:].reset_index(drop=True)
        spec = next(s for s in market_specs() if s["market"] == "handicap_p1_minus2_5")
        result = evaluate_market(
            spec, train, test, {"features": ["surface", "elo_diff"]}, has_odds=False, kinds=["logistic_regression"]
        )
        self.assertIn("majority_class", result["baselines"])
        self.assertIn("elo_diff_only", result["baselines"])
        self.assertEqual(result["variants"]["features"]["model"], "logistic_regression")
        self.assertGreater(result["variants"]["features"]["roc_auc"], 0.6)

    def test_dati_insufficienti(self):
        frame = pd.DataFrame(
            {"match_date": pd.date_range("2022-01-01", periods=50), "elo_diff": range(50), "game_diff_p1": range(50)}
        )
        spec = next(s for s in market_specs() if s["market"] == "handicap_p1_plus2_5")
        result = evaluate_market(
            spec, frame.iloc[:40], frame.iloc[40:], {"features": ["elo_diff"]}, has_odds=False, kinds=["logistic_regression"]
        )
        self.assertEqual(result["status"], "dati_insufficienti")
        self.assertEqual(result["variants"], {})


if __name__ == "__main__":
    unittest.main()
