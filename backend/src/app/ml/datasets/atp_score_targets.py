"""Target dei mercati extra ricavati da ``atp_score`` (punteggio storico ATP).

Il dataset ``tennis_winner_dataset_with_odds_v3`` contiene ``atp_score`` nel
formato Sackmann: un token per set, SEMPRE dal punto di vista del vincitore del
match (``"6-4 3-6 7-6(5)"`` = il vincitore ha vinto 6-4, perso 3-6, vinto 7-6).
Qui il punteggio viene riorientato su ``player_1`` usando
``target_player_1_win`` e trasformato in target per:

* numero di set (2 vs 3 nei best-of-3; 3 vs 4-5 nei best-of-5, a parte);
* vincitore del 1 set;
* game totali (Over/Under);
* differenza game (handicap) su player_1;
* tie-break giocati nel match e game del 1 set (Over/Under 1 set).

Sono scartati (mai riempiti con valori di comodo): ritiri/walkover/default
(RET, W/O, DEF), set non validi (match tiebreak "[10-7]", punteggi parziali) e
conteggi di set incoerenti con un match concluso. Il parser e' volutamente
indipendente da ``score_parser.py`` (che lavora sul JSON live dei fixture).
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd

# Set validi nel tennis professionistico (games vincitore del set, perdente).
_VALID_SET_SCORES = {(6, 0), (6, 1), (6, 2), (6, 3), (6, 4), (7, 5), (7, 6)}
# (set vinti dal vincitore del match, set vinti dal perdente) -> best_of.
_SHAPE_BEST_OF = {(2, 0): 3, (2, 1): 3, (3, 0): 5, (3, 1): 5, (3, 2): 5}
_TOKEN_RE = re.compile(r"^(\d{1,2})-(\d{1,2})(?:\(\d{1,2}\))?$")

SCORE_COLUMNS = [
    "score_valid",
    "best_of",
    "sets_played",
    "sets_p1",
    "sets_p2",
    "games_p1",
    "games_p2",
    "total_games",
    "game_diff_p1",
    "first_set_p1",
    "tiebreaks",
    "first_set_games",
]


def parse_atp_score(score: Any) -> dict[str, Any] | None:
    """Parsa ``atp_score``; ritorna i set dal punto di vista del VINCITORE.

    ``None`` se il punteggio e' assente, contiene ritiri/walkover/default,
    set non validi o un conteggio set incoerente con un match concluso.
    """
    if score is None or (isinstance(score, float) and score != score):
        return None
    tokens = str(score).split()
    if not tokens:
        return None
    sets: list[tuple[int, int]] = []
    for token in tokens:
        match = _TOKEN_RE.match(token)
        if not match:  # RET, W/O, DEF, [10-7], testo libero
            return None
        winner_games, loser_games = int(match.group(1)), int(match.group(2))
        pair = (max(winner_games, loser_games), min(winner_games, loser_games))
        if pair not in _VALID_SET_SCORES:
            return None
        sets.append((winner_games, loser_games))
    winner_sets = sum(1 for w, l in sets if w > l)
    loser_sets = len(sets) - winner_sets
    best_of = _SHAPE_BEST_OF.get((winner_sets, loser_sets))
    if best_of is None:
        return None
    # L'ultimo set deve essere vinto dal vincitore del match.
    if sets[-1][0] <= sets[-1][1]:
        return None
    return {
        "best_of": best_of,
        "sets": sets,
        "winner_sets": winner_sets,
        "loser_sets": loser_sets,
    }


def orient_score_to_player_1(parsed: dict[str, Any], player_1_won: int) -> dict[str, Any]:
    """Riorienta il punteggio parsato su player_1 (``player_1_won`` in {0, 1})."""
    sets = parsed["sets"]
    winner_games = sum(w for w, _ in sets)
    loser_games = sum(l for _, l in sets)
    first_set_winner_is_match_winner = sets[0][0] > sets[0][1]
    if player_1_won:
        games_p1, games_p2 = winner_games, loser_games
        sets_p1, sets_p2 = parsed["winner_sets"], parsed["loser_sets"]
        first_set_p1 = int(first_set_winner_is_match_winner)
    else:
        games_p1, games_p2 = loser_games, winner_games
        sets_p1, sets_p2 = parsed["loser_sets"], parsed["winner_sets"]
        first_set_p1 = int(not first_set_winner_is_match_winner)
    return {
        "score_valid": True,
        "best_of": parsed["best_of"],
        "sets_played": len(sets),
        "sets_p1": sets_p1,
        "sets_p2": sets_p2,
        "games_p1": games_p1,
        "games_p2": games_p2,
        "total_games": games_p1 + games_p2,
        "game_diff_p1": games_p1 - games_p2,
        "first_set_p1": first_set_p1,
        # 7-6 e' sempre un set deciso al tie-break (i set lunghi tipo 8-6 sono gia' scartati come non validi).
        "tiebreaks": sum(1 for w, l in sets if max(w, l) == 7 and min(w, l) == 6),
        "first_set_games": sets[0][0] + sets[0][1],
    }


def add_score_targets(dataframe: pd.DataFrame, score_column: str = "atp_score") -> pd.DataFrame:
    """Aggiunge ``SCORE_COLUMNS`` al dataframe (righe non valide: ``score_valid`` False
    e target NaN). Non modifica l'input."""
    records: list[dict[str, Any]] = []
    empty = {column: None for column in SCORE_COLUMNS}
    empty["score_valid"] = False
    for score, won in zip(dataframe[score_column], dataframe["target_player_1_win"]):
        parsed = parse_atp_score(score)
        if parsed is None or pd.isna(won):
            records.append(dict(empty))
        else:
            records.append(orient_score_to_player_1(parsed, int(won)))
    scores = pd.DataFrame(records, index=dataframe.index, columns=SCORE_COLUMNS)
    scores["score_valid"] = scores["score_valid"].astype(bool)
    for column in SCORE_COLUMNS[1:]:
        scores[column] = pd.to_numeric(scores[column], errors="coerce")
    return pd.concat([dataframe.drop(columns=SCORE_COLUMNS, errors="ignore"), scores], axis=1)


def over_target(total_games: pd.Series, line: float) -> pd.Series:
    """1 se i game totali superano la linea (usare linee ``x.5``, nessun push)."""
    return (total_games > line).astype(int)


def handicap_target(game_diff_p1: pd.Series, handicap: float) -> pd.Series:
    """Handicap game su player_1: 1 se ``game_diff_p1 + handicap > 0``.

    ``handicap=-3.5`` significa che player_1 da' 3.5 game (copre se vince con
    almeno 4 game di scarto); ``handicap=+3.5`` che li riceve.
    """
    return ((game_diff_p1 + handicap) > 0).astype(int)
