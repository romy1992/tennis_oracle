"""Serving dei mercati extra "v2" (modelli di ``train_extra_markets_v2.py``).

Mercati serviti da ``MODELS_DIR/extra_v2``:

* ``number_of_sets``  (nuovo): 2 o 3 set, solo best-of-3.
* ``handicap_games``  (nuovo): 6 linee sul player_1 (-4.5/-3.5/-2.5/+2.5/+3.5/+4.5).
  Le linee del player_2 sono il complemento. Si pubblica il lato con
  probabilita' >= 0.5 (come gli altri mercati extra).
* ``over_under_games``: linee 20.5 / 21.5 / 22.5 (sostituisce over_under_games_v1).
* ``first_set_winner``: con le quote del vincente usa ``odds_compact_O``.
* ``tiebreak_in_match`` (nuovo): almeno un tie-break nel match ("Tie-break Yes/No");
  con le quote usa ``features_odds_O`` (migliore in metrics.json).
* ``first_set_games`` (nuovo): Over/Under 8.5 / 9.5 / 10.5 game nel 1 set.

Per ogni partita si sceglie la variante: ``odds_compact_O`` se esistono quote
valide del vincente pre-match (stesso filtro del training,
``filter_rows_with_valid_odds``), altrimenti ``features_S`` (nessuna quota).
Eccezione ``number_of_sets``: sulle stesse partite di test il modello S batte
quello compatto (log loss 0.6067 vs 0.6090, metrics.json), quindi usa sempre
``features_S``.

Le feature sono ESATTAMENTE quelle del training: stessa riga v3 del match
winner (``PreMatchFeatureBuilder`` + ``_clean_features``) e poi
``add_derived_features`` del training (abs_* e market_*), senza duplicarne la
logica. Le colonne del modello vengono lette dall'artefatto.

Rollback (nessun riaddestramento, nessun redeploy di codice): impostare
``OVER_UNDER_GAMES_MODEL=legacy`` e/o ``FIRST_SET_WINNER_MODEL=legacy`` per
tornare a ``over_under_games_v1`` / ``first_set_winner_v2``;
``EXTRA_MARKETS_V2_ENABLED=false`` spegne numero di set e handicap game.

I modelli sono addestrati su best-of-3: per gli Slam maschili (best-of-5)
numero di set, handicap e Over/Under v2 non vengono generati (Over/Under
ricade sul modello precedente); il vincitore del 1 set resta servito.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from backend.src.app.ml.datasets.first_set_winner_odds_builder import first_set_winner_feature_row
from backend.src.app.ml.datasets.over_under_games_odds_builder import over_under_games_feature_row
from backend.src.app.ml.model_versioning import MODELS_DIR
from backend.src.app.ml.prediction.extra_markets_predictor import (
    EXTRA_V2_MODEL_VERSION,
    _load_extra_model_artifact,
    _missing_required_fields,
    _no_vig_for_selection,
    predict_first_set_winner,
    predict_over_under_games,
)
from backend.src.app.ml.prediction.predictor import PreMatchFeatureBuilder, _clean_features
from backend.src.app.ml.training.train_baseline import filter_rows_with_valid_odds
from backend.src.app.ml.training.train_extra_markets_v2 import (
    FIRST_SET_GAMES_LINES,
    HANDICAP_LINES,
    MODEL_VERSION as TRAINING_MODEL_VERSION,
    OVER_UNDER_LINES,
    add_derived_features,
    line_tag,
)
from backend.src.entity import NextFixture

logger = logging.getLogger(__name__)

assert EXTRA_V2_MODEL_VERSION == TRAINING_MODEL_VERSION  # cartella dei pkl == versione ledger

NUMBER_OF_SETS_MARKET = "number_of_sets"
HANDICAP_MARKET = "handicap_games"
OVER_UNDER_MARKET = "over_under_games"
FIRST_SET_MARKET = "first_set_winner"
TIEBREAK_MARKET = "tiebreak_in_match"
FIRST_SET_GAMES_MARKET = "first_set_games"
# Linea storicamente servita (e unica usata da schedine / "official play").
OFFICIAL_OVER_UNDER_LINE = 20.5

VARIANT_WITH_ODDS = "odds_compact_O"
VARIANT_NO_ODDS = "features_S"
# Mercati per cui, anche con le quote, la variante migliore (metrics.json) e' un'altra.
VARIANT_WITH_ODDS_OVERRIDES: dict[str, str] = {
    NUMBER_OF_SETS_MARKET: VARIANT_NO_ODDS,
    TIEBREAK_MARKET: "features_odds_O",
}

_GRAND_SLAM_NAMES = ("australian open", "french open", "roland garros", "wimbledon", "us open", "u.s. open")


class V2Unavailable(Exception):
    """Il modello v2 non puo' produrre una probabilita' per questa partita."""


class V2NotUseful(V2Unavailable):
    """La variante esiste ma il suo stesso training l'ha giudicata non utile (non batte il riferimento
    migliore, di solito la probabilita' implicita delle quote): niente previsione, e niente ripiego su un
    modello vecchio che nessuno ha confrontato con le quote."""


# Esiti del training (`train_extra_markets_v2.decide`) con cui una variante NON viene servita.
# "marginale" resta servita: batte il riferimento su log loss e AUC, ma non in modo statisticamente certo.
NON_SERVABLE_DECISIONS = frozenset({"non_utile", "dati_insufficienti"})
NOT_USEFUL_WARNING = "variante_non_utile"
# Il provider mostra TUTTE le previsioni: una variante "non utile" (sul test non batte il riferimento, di solito
# le quote) resta servita con questo segno nel model_name e fuori dalle giocate ufficiali. Il filtro lo fa
# chi consuma le previsioni (SportIAppero); la pagina Partite mostra il segno accanto alla selezione.
INDICATIVE_MODEL_SUFFIX = " · indicativo (non batte il bookmaker)"


def is_indicative_model_name(model_name: Any) -> bool:
    return str(model_name or "").endswith(INDICATIVE_MODEL_SUFFIX)


@dataclass
class V2Features:
    frame: pd.DataFrame  # una riga: feature pulite + derivate del training
    with_odds: bool
    warnings: list[str]
    features_available: bool


def is_best_of_five_fixture(fixture: NextFixture) -> bool:
    """Slam maschili (best-of-5): i modelli v2 sono addestrati solo su best-of-3."""
    tour = str(fixture.event_type_type or "").strip().lower()
    name = str(fixture.tournament_name or "").strip().lower()
    return tour.startswith("atp") and any(slam in name for slam in _GRAND_SLAM_NAMES)


def build_v2_features(fixture: NextFixture, *, feature_builder: PreMatchFeatureBuilder) -> V2Features | None:
    """Riga di feature identica al training (None se la pulizia scarta la riga)."""
    raw_row, warnings, features_available = feature_builder.build_feature_row(
        event_key=fixture.event_key,
        match_date=fixture.event_date,
        surface=fixture.surface,
        player_1_id=fixture.first_player_key,
        player_2_id=fixture.second_player_key,
        model_version="v3",
        odds=fixture.odds,
    )
    cleaned = _clean_features(raw_row, "v3")
    if cleaned.empty:
        return None
    return features_from_cleaned_row(
        cleaned, warnings=warnings, features_available=features_available
    )


def features_from_cleaned_row(
    cleaned: pd.DataFrame, *, warnings: list[str] | None = None, features_available: bool = True
) -> V2Features:
    """Applica le derivate del training e decide se le quote del vincente sono utilizzabili."""
    frame = add_derived_features(cleaned.reset_index(drop=True))
    warnings = list(warnings or [])
    with_odds = False
    if "missing_odds" not in warnings:
        try:
            with_odds = not filter_rows_with_valid_odds(frame).empty
        except ValueError:  # colonne quote assenti
            with_odds = False
    return V2Features(frame=frame, with_odds=with_odds, warnings=warnings, features_available=features_available)


def variant_for(market: str, with_odds: bool) -> str:
    if not with_odds:
        return VARIANT_NO_ODDS
    return VARIANT_WITH_ODDS_OVERRIDES.get(market, VARIANT_WITH_ODDS)


def predict_probability(
    features: V2Features,
    artifact_market: str,
    *,
    variant: str | None = None,
    models_dir: str | Path = MODELS_DIR,
    only_useful: bool = False,
) -> tuple[float, dict[str, Any]]:
    """Probabilita' classe 1 del pkl ``<mercato>__<variante>``. Solleva ``V2Unavailable``; con
    ``only_useful=True`` anche ``V2NotUseful`` se il training ha giudicato la variante non utile (di norma no:
    il provider serve tutto e segna le varianti non utili, vedi ``INDICATIVE_MODEL_SUFFIX``)."""
    chosen = variant or variant_for(artifact_market, features.with_odds)
    try:
        artifact = _load_extra_model_artifact(
            EXTRA_V2_MODEL_VERSION, f"{artifact_market}__{chosen}", str(models_dir)
        )
    except FileNotFoundError as exc:
        raise V2Unavailable(str(exc)) from exc
    decision = artifact.get("decision")
    if only_useful and decision in NON_SERVABLE_DECISIONS:
        raise V2NotUseful(f"{NOT_USEFUL_WARNING}:{artifact_market}__{chosen}:{decision}")
    columns: list[str] = artifact["feature_columns"]
    missing = [column for column in columns if column not in features.frame.columns]
    if missing:
        raise V2Unavailable(f"missing_feature_columns:{','.join(missing)}")
    probability = float(artifact["pipeline"].predict_proba(features.frame[columns])[0][1])
    return probability, artifact


def _model_name(artifact: dict[str, Any]) -> str:
    name = f"{artifact['model_name']}/{artifact['variant']}"
    if artifact.get("decision") in NON_SERVABLE_DECISIONS:
        return f"{name}{INDICATIVE_MODEL_SUFFIX}"
    return name


def _base_result(fixture: NextFixture, market: str, features: V2Features, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "event_key": fixture.event_key,
        "market": market,
        "model_version": EXTRA_V2_MODEL_VERSION,
        "model_name": None,
        "probability": None,
        "selection": None,
        "confidence": None,
        "market_odds": None,
        "market_fair_probability": None,
        "features_available": features.features_available,
        "warnings": list(features.warnings),
    }
    result.update(extra)
    return result


def _side(probability_first: float) -> tuple[bool, float]:
    first_selected = probability_first >= 0.5
    return first_selected, probability_first if first_selected else 1.0 - probability_first


def predict_number_of_sets_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> dict[str, Any]:
    result = _base_result(fixture, NUMBER_OF_SETS_MARKET, features, line=2.5, prob_three_sets=None)
    try:
        prob_three, artifact = predict_probability(features, NUMBER_OF_SETS_MARKET, models_dir=models_dir)
    except V2Unavailable as exc:
        result["warnings"].append(str(exc))
        return result
    three_selected, probability = _side(prob_three)
    result.update(
        model_name=_model_name(artifact),
        prob_three_sets=prob_three,
        selection="3 sets" if three_selected else "2 sets",
        probability=probability,
        confidence=probability,
    )
    return result


def predict_handicap_games_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> list[dict[str, Any]]:
    """Una riga per linea: lato (player_1 con la linea / player_2 con l'opposta) piu' probabile."""
    results: list[dict[str, Any]] = []
    for line in HANDICAP_LINES:
        result = _base_result(fixture, HANDICAP_MARKET, features, line=line, prob_player_1_covers=None)
        try:
            prob_first, artifact = predict_probability(
                features, f"handicap_p1_{line_tag(line)}", models_dir=models_dir
            )
        except V2Unavailable as exc:
            result["warnings"].append(str(exc))
            results.append(result)
            continue
        first_selected, probability = _side(prob_first)
        selection = f"First Player {line:+g}" if first_selected else f"Second Player {-line:+g}"
        result.update(
            model_name=_model_name(artifact),
            prob_player_1_covers=prob_first,
            selection=selection,
            probability=probability,
            confidence=probability,
        )
        results.append(result)
    return results


def predict_tiebreak_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> dict[str, Any]:
    """Almeno un tie-break (set chiuso 7-6) nel match: "Tie-break Yes" / "Tie-break No"."""
    result = _base_result(fixture, TIEBREAK_MARKET, features, prob_tiebreak=None)
    try:
        prob_yes, artifact = predict_probability(features, TIEBREAK_MARKET, models_dir=models_dir)
    except V2Unavailable as exc:
        result["warnings"].append(str(exc))
        return result
    yes_selected, probability = _side(prob_yes)
    result.update(
        model_name=_model_name(artifact),
        prob_tiebreak=prob_yes,
        selection="Tie-break Yes" if yes_selected else "Tie-break No",
        probability=probability,
        confidence=probability,
    )
    return result


def predict_first_set_games_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> list[dict[str, Any]]:
    """Over/Under game del 1 set, una riga per linea (8.5 / 9.5 / 10.5)."""
    results: list[dict[str, Any]] = []
    for line in FIRST_SET_GAMES_LINES:
        result = _base_result(fixture, FIRST_SET_GAMES_MARKET, features, line=line, prob_over=None)
        try:
            prob_over, artifact = predict_probability(
                features, f"first_set_over_games_{str(line).replace('.', '_')}", models_dir=models_dir
            )
        except V2Unavailable as exc:
            result["warnings"].append(str(exc))
            results.append(result)
            continue
        is_over, probability = _side(prob_over)
        result.update(
            model_name=_model_name(artifact),
            prob_over=prob_over,
            selection=f"Over {line}" if is_over else f"Under {line}",
            probability=probability,
            confidence=probability,
        )
        results.append(result)
    return results


def predict_over_under_games_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> list[dict[str, Any]]:
    """Over/Under 20.5/21.5/22.5. Le quote O/U dedicate NON sono feature del modello:
    servono solo per ``market_odds`` / edge, quando esistono per la linea."""
    results: list[dict[str, Any]] = []
    for line in OVER_UNDER_LINES:
        result = _base_result(
            fixture,
            OVER_UNDER_MARKET,
            features,
            line=line,
            prob_over=None,
            avg_over_odds=None,
            avg_under_odds=None,
            official_eligible=line == OFFICIAL_OVER_UNDER_LINE,
        )
        try:
            prob_over, artifact = predict_probability(
                features, f"over_under_games_{str(line).replace('.', '_')}", models_dir=models_dir
            )
        except V2Unavailable as exc:
            result["warnings"].append(str(exc))
            results.append(result)
            continue
        is_over, probability = _side(prob_over)
        ou_odds = over_under_games_feature_row(
            event_key=fixture.event_key, match_date=fixture.event_date, odds=fixture.odds, line=line
        )
        result.update(
            model_name=_model_name(artifact),
            prob_over=prob_over,
            selection=f"Over {line}" if is_over else f"Under {line}",
            probability=probability,
            confidence=probability,
        )
        if ou_odds is not None:
            result.update(
                market_odds=ou_odds["avg_over_odds"] if is_over else ou_odds["avg_under_odds"],
                avg_over_odds=ou_odds["avg_over_odds"],
                avg_under_odds=ou_odds["avg_under_odds"],
                market_fair_probability=_no_vig_for_selection(
                    ou_odds["avg_over_odds"], ou_odds["avg_under_odds"], first_selected=is_over
                ),
            )
        results.append(result)
    return results


def predict_first_set_winner_v2(
    fixture: NextFixture, features: V2Features, *, models_dir: str | Path = MODELS_DIR
) -> dict[str, Any]:
    """Solo con le quote del vincente (``odds_compact_O``); senza, nessuna previsione v2."""
    result = _base_result(fixture, FIRST_SET_MARKET, features, prob_player_1=None)
    if not features.with_odds:
        result["warnings"].append("missing_odds")
        return result
    try:
        prob_first, artifact = predict_probability(
            features, FIRST_SET_MARKET, variant=VARIANT_WITH_ODDS, models_dir=models_dir
        )
    except V2Unavailable as exc:
        result["warnings"].append(str(exc))
        return result
    first_selected, probability = _side(prob_first)
    result.update(
        model_name=_model_name(artifact),
        prob_player_1=prob_first,
        selection="First Player" if first_selected else "Second Player",
        probability=probability,
        confidence=probability,
    )
    fs_odds = first_set_winner_feature_row(
        event_key=fixture.event_key, match_date=fixture.event_date, odds=fixture.odds
    )
    if fs_odds is not None:  # quote 1 set dedicate: solo per edge/EV, non sono feature
        result.update(
            market_odds=fs_odds["avg_first_set_player_1_odds"]
            if first_selected
            else fs_odds["avg_first_set_player_2_odds"],
            market_fair_probability=_no_vig_for_selection(
                fs_odds["avg_first_set_player_1_odds"],
                fs_odds["avg_first_set_player_2_odds"],
                first_selected=first_selected,
            ),
        )
    return result


def _settings() -> Any:
    from backend.src.app.core.config import get_settings

    return get_settings()


def _not_useful(result: dict[str, Any]) -> bool:
    return any(str(w).startswith(NOT_USEFUL_WARNING) for w in result.get("warnings") or [])


def _has_odds_payload(fixture: NextFixture) -> bool:
    return bool(fixture.odds)


# --- Predittori registrati in EXTRA_MARKET_PREDICTORS (vedi extra_market_predictions.py) ---


def predict_first_set_winner_active(
    fixture: NextFixture, *, feature_builder: PreMatchFeatureBuilder, models_dir: str | Path = MODELS_DIR
) -> dict[str, Any]:
    """Vincitore 1 set: modello v2 con quote del vincente, altrimenti comportamento precedente."""
    if getattr(_settings(), "first_set_winner_model", "extra_v2") != "legacy" and not _missing_required_fields(
        fixture
    ):
        features = build_v2_features(fixture, feature_builder=feature_builder)
        if features is not None:
            result = predict_first_set_winner_v2(fixture, features, models_dir=models_dir)
            if result["probability"] is not None or _not_useful(result):
                return result
    return predict_first_set_winner(fixture, feature_builder=feature_builder, models_dir=models_dir)


def predict_over_under_games_active(
    fixture: NextFixture, *, feature_builder: PreMatchFeatureBuilder, models_dir: str | Path = MODELS_DIR
) -> list[dict[str, Any]]:
    """Over/Under game: modello v2 (3 linee) o, in rollback / Slam best-of-5, over_under_games_v1."""
    if (
        getattr(_settings(), "over_under_games_model", "extra_v2") != "legacy"
        and not _missing_required_fields(fixture)
        and not is_best_of_five_fixture(fixture)
    ):
        features = build_v2_features(fixture, feature_builder=feature_builder)
        if features is not None:
            all_lines = predict_over_under_games_v2(fixture, features, models_dir=models_dir)
            results = [r for r in all_lines if r["probability"] is not None]
            if results:
                return results
            if all_lines and all(_not_useful(r) for r in all_lines):
                return []
    if not _has_odds_payload(fixture):
        return []
    return [predict_over_under_games(fixture, feature_builder=feature_builder, models_dir=models_dir)]


def predict_new_extra_markets(
    fixture: NextFixture, *, feature_builder: PreMatchFeatureBuilder, models_dir: str | Path = MODELS_DIR
) -> list[dict[str, Any]]:
    """Numero di set, 6 linee di handicap game, tie-break e game del 1 set (mercati nuovi, best-of-3)."""
    if not bool(getattr(_settings(), "extra_markets_v2_enabled", True)):
        return []
    if _missing_required_fields(fixture) or is_best_of_five_fixture(fixture):
        return []
    features = build_v2_features(fixture, feature_builder=feature_builder)
    if features is None:
        return []
    results = [
        predict_number_of_sets_v2(fixture, features, models_dir=models_dir),
        *predict_handicap_games_v2(fixture, features, models_dir=models_dir),
        predict_tiebreak_v2(fixture, features, models_dir=models_dir),
        *predict_first_set_games_v2(fixture, features, models_dir=models_dir),
    ]
    return [r for r in results if r["probability"] is not None]
