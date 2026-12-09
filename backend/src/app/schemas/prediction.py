from datetime import date, datetime, time

from pydantic import BaseModel, ConfigDict


class NextFixtureRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_key: int
    event_date: date | None
    event_time: time | None
    event_first_player: str | None
    first_player_key: int | None
    event_second_player: str | None
    second_player_key: int | None
    tournament_name: str | None
    tournament_key: int | None
    tournament_round: str | None
    surface: str | None
    event_status: str | None
    event_winner: str | None = None
    event_live: str | None = None
    event_type_type: str | None
    live_score: dict | None = None
    live_score_updated_at: datetime | None = None
    odds: dict | list | None
    imported_at: datetime | None
    week_start: date | None
    week_end: date | None
    source: str | None
    is_completed: bool | None
    moved_to_fixture_at: datetime | None
    match_lifecycle_status: str | None = None
    match_lifecycle_label: str | None = None


class MatchPredictionRead(BaseModel):
    event_key: int
    model_version: str
    model_name: str | None = None
    predicted_at: datetime | None = None
    prob_player_1_win: float | None
    predicted_winner: str | None
    actual_winner: str | None = None
    is_correct: bool | None = None
    predicted_winner_odds: float | None = None
    # Probabilita' di mercato senza margine (no-vig) del vincitore predetto:
    # serve a ridurre la probabilita' del modello verso il mercato (EV/PLAY).
    predicted_winner_market_probability: float | None = None
    # Additivi. Decisione di valore del vincitore predetto presa dal motore come
    # in `analyze_single_match_value` (services/single_match_value.py):
    #   adjusted_probability = p_adj = blend_with_market(p_modello,
    #       predicted_winner_market_probability, market="match_winner");
    #   void_odds = 1 / p_adj; value_decision = classify_single_bet_value(
    #       predicted_winner_odds, void_odds, DEFAULT_MIN_EDGE_PERCENT).
    # Quota del vincitore predetto mancante: tutti None (nessuna decisione).
    # Quota presente ma probabilita' di mercato mancante: value_decision
    # "NO BET", void_odds/adjusted_probability None. Le probabilita' pubblicate
    # (prob_player_1_win, confidence) restano quelle grezze del modello.
    value_decision: str | None = None
    void_odds: float | None = None
    adjusted_probability: float | None = None
    odds_bookmaker_count: int | None = None
    confidence: float | None
    features_available: bool = True
    warnings: list[str] = []
    # Additive. Evidence behind the prediction as it can be verified when the
    # response is built: {"status": sufficient|limited|insufficient, "reasons",
    # "systemic_gaps", "details", "evaluated", "not_evaluated"}. Inputs listed
    # in "not_evaluated" were neither checked nor assumed. Set only for
    # upcoming fixtures; ``systemic_gaps`` reports the ATP enrichment columns
    # serving cannot build (details.unavailable_feature_columns); player
    # history is evaluated only with PREDICTION_DATA_QUALITY_HISTORY_ENABLED.
    data_quality: dict | None = None


class ExtraMarketPredictionRead(BaseModel):
    """Prediction for a market other than match-winner (e.g. first set winner,
    over/under games). Sourced from the generic ``PublishedPrediction``
    ledger (see ``app/services/extra_market_predictions.py``), never from
    ``MatchPrediction`` which stays match-winner-only.

    ``odds``/``edge`` are ``None`` when the dedicated bookmaker market was
    missing at publication time (legacy first-set v1 rows). ``void_odds``
    (fair/break-even odds, ``1/probability``) stays always computable from
    the model alone."""

    market: str
    # Linea del mercato (Over/Under game, handicap game), ricavata dalla selection;
    # None per primo set e numero di set. Distingue piu' righe dello stesso mercato.
    line: float | None = None
    model_version: str
    model_name: str | None = None
    selection: str
    probability: float | None = None
    odds: float | None = None
    void_odds: float | None = None
    edge: float | None = None
    published_at: datetime | None = None


class NextFixtureWithPrediction(NextFixtureRead):
    prediction: MatchPredictionRead | None = None
    prediction_warning: str | None = None
    extra_markets: list[ExtraMarketPredictionRead] = []
    # Additive. UTC instant of the latest successful match-winner odds capture
    # for this event (prematch_odds_snapshot.captured_at). None when no capture
    # is recorded: the age of ``odds`` is then unknown, never assumed fresh.
    odds_captured_at: datetime | None = None


class FixturesWithPredictionsPage(BaseModel):
    items: list[NextFixtureWithPrediction]
    total: int
    offset: int
    limit: int


class DailyPredictionStatsDay(BaseModel):
    day_offset: int
    date: date
    predictions_total: int
    predictions_resolved: int
    predictions_correct: int
    predictions_lost: int
    accuracy_pct: float | None
    pending: int
    predictions_with_odds: int = 0
    avg_predicted_winner_odds: float | None = None
    avg_winning_odds: float | None = None
    theoretical_profit_units: float = 0.0
    theoretical_roi_pct: float | None = None


class DailyPredictionStatsResponse(BaseModel):
    model_version: str
    days: list[DailyPredictionStatsDay]


class PredictionModelBreakdown(BaseModel):
    model_version: str
    model_name: str | None = None
    predictions_total: int
    predictions_resolved: int
    predictions_correct: int
    predictions_lost: int
    accuracy_pct: float | None
    pending: int
    predictions_with_odds: int = 0
    avg_predicted_winner_odds: float | None = None
    avg_winning_odds: float | None = None
    theoretical_profit_units: float = 0.0
    theoretical_roi_pct: float | None = None


class PredictionSummaryResponse(BaseModel):
    model_version: str
    predictions_total: int
    predictions_resolved: int
    predictions_correct: int
    predictions_lost: int
    accuracy_pct: float | None
    pending: int
    predictions_with_odds: int = 0
    avg_predicted_winner_odds: float | None = None
    avg_winning_odds: float | None = None
    theoretical_profit_units: float = 0.0
    theoretical_roi_pct: float | None = None
    breakdown: list[PredictionModelBreakdown] = []
