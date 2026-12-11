from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import exists, func, or_, select, union_all
from sqlalchemy.orm import Session

from backend.src.app.core.config import get_settings

from backend.src.app.ml.datasets.odds_builder import (
    FixtureOddsRecord,
    MatchWinnerOddsAverage,
    average_match_winner_odds_from_record,
    has_real_odds,
    no_vig_market_probabilities,
)
from backend.src.app.ml.model_selection import select_best_model
from backend.src.app.ml.model_versioning import (
    DEFAULT_ACTIVE_MATCH_WINNER_VERSION,
    ODDS_REQUIRED_VERSIONS,
    ModelVersion,
)
from backend.src.app.ml.prediction.extra_markets_predictor import (
    EXTRA_V2_MODEL_VERSION,
    FIRST_SET_WINNER_ARCHIVED_VERSION,
    FIRST_SET_WINNER_MODEL_VERSION,
    OVER_UNDER_GAMES_MODEL_VERSION,
    is_active_extra_market_row,
)
from backend.src.app.ml.prediction.data_sufficiency import assess_data_sufficiency
from backend.src.app.ml.prediction.predictor import serving_unavailable_feature_columns
from backend.src.app.models import Fixture, MatchPrediction, NextFixture
from backend.src.entity.prematch_odds_snapshot import PrematchOddsSnapshot
from backend.src.app.schemas.prediction import (
    DailyPredictionStatsDay,
    DailyPredictionStatsResponse,
    ExtraMarketPredictionRead,
    FixturesWithPredictionsPage,
    MatchPredictionRead,
    NextFixtureRead,
    NextFixtureWithPrediction,
    PredictionModelBreakdown,
    PredictionSummaryResponse,
)
from backend.src.app.services.match_lifecycle import (
    COMPLETED_WINNERS,
    classify_match_lifecycle,
    match_lifecycle_label,
    settle_simulated_bet,
)
from backend.src.app.services.published_predictions import (
    list_latest_published_predictions_by_event_keys,
    selection_market_line,
)

FixturePredictionStatus = Literal["upcoming", "played", "all"]
PredictionOutcome = Literal["all", "won", "lost"]
TournamentTypeFilter = Literal["atp", "wta", "challenger", "itf"]
UPCOMING_DAYS_FORWARD = 10
PLAYED_DAYS_BACK = 30

# Case-insensitive prefixes of api-tennis `event_type_type`.
# ATP/WTA keep a trailing space so "Atp Singles" matches and "Challenger" does not.
_TOURNAMENT_TYPE_PATTERNS: dict[TournamentTypeFilter, str] = {
    "atp": "atp %",
    "wta": "wta %",
    "challenger": "challenger%",
    "itf": "itf%",
}

# Extra-market versions (see extra_markets_predictor.py): published only in
# the generic PublishedPrediction ledger, never in MatchPrediction. Listed
# here so Partite/Consiglio schedina can enrich each fixture row with them
# without duplicating match-winner plumbing.
EXTRA_MARKET_VERSIONS: tuple[str, ...] = (
    FIRST_SET_WINNER_ARCHIVED_VERSION,
    FIRST_SET_WINNER_MODEL_VERSION,
    OVER_UNDER_GAMES_MODEL_VERSION,
    EXTRA_V2_MODEL_VERSION,
)

# Ordine di presentazione dei mercati extra nelle liste (poi per linea).
_EXTRA_MARKET_ORDER = (
    "first_set_winner",
    "over_under_games",
    "number_of_sets",
    "handicap_games",
    "tiebreak_in_match",
    "first_set_games",
)


def _extra_market_key(row) -> str:
    if row.market:
        return row.market
    if str(row.model_version).startswith("first_set_winner"):
        return "first_set_winner"
    return "over_under_games"


def _extra_markets_by_event_key(
    db: Session, event_keys: list[int]
) -> dict[int, list[ExtraMarketPredictionRead]]:
    """Latest extra-market predictions (first set winner, O/U games) per fixture."""
    grouped = list_latest_published_predictions_by_event_keys(
        db, event_keys, model_versions=list(EXTRA_MARKET_VERSIONS)
    )
    result: dict[int, list[ExtraMarketPredictionRead]] = {}
    for event_key, rows in grouped.items():
        # Una riga per (mercato, linea): la piu' recente tra le versioni attive
        # (il modello disattivato da un rollback non compare).
        latest: dict[tuple[str, float | None], object] = {}
        for row in rows:
            market = _extra_market_key(row)
            if not is_active_extra_market_row(market, row.model_version):
                continue
            key = (market, selection_market_line(row.selection))
            current = latest.get(key)
            row_order = (row.published_at, int(row.id or 0))
            if current is None or row_order > (current.published_at, int(current.id or 0)):
                latest[key] = row
        ordered = sorted(
            latest.items(),
            key=lambda item: (
                _EXTRA_MARKET_ORDER.index(item[0][0]) if item[0][0] in _EXTRA_MARKET_ORDER else 99,
                item[0][1] if item[0][1] is not None else 0.0,
            ),
        )
        entries = [
            ExtraMarketPredictionRead(
                market=market,
                line=line,
                model_version=row.model_version,
                model_name=row.model_name,
                selection=row.selection,
                probability=row.probability,
                odds=row.odds,
                void_odds=row.void_odds,
                edge=row.edge,
                published_at=row.published_at,
            )
            for (market, line), row in ordered
        ]
        if entries:
            result[event_key] = entries
    return result


def _player_name_filter(
    player_name: str | None,
    first_player_column,
    second_player_column,
):
    if not player_name:
        return []
    needle = f"%{player_name.strip()}%"
    return [
        or_(
            first_player_column.ilike(needle),
            second_player_column.ilike(needle),
        )
    ]


def _event_type_filters(column, event_type: TournamentTypeFilter | None):
    if event_type is None:
        return []
    return [column.ilike(_TOURNAMENT_TYPE_PATTERNS[event_type])]


@dataclass(frozen=True)
class PredictionOddsStats:
    predictions_with_odds: int
    avg_predicted_winner_odds: float | None
    avg_winning_odds: float | None
    theoretical_profit_units: float
    theoretical_roi_pct: float | None


def _next_fixture_filters(
    from_date: date | None,
    to_date: date | None,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
):
    filters = [NextFixture.is_completed.is_(False)]
    if from_date is not None:
        filters.append(NextFixture.event_date >= from_date)
    if to_date is not None:
        filters.append(NextFixture.event_date <= to_date)
    filters.extend(
        _player_name_filter(
            player_name,
            NextFixture.event_first_player,
            NextFixture.event_second_player,
        )
    )
    filters.extend(_event_type_filters(NextFixture.event_type_type, event_type))
    if odds_required:
        filters.append(has_real_odds(NextFixture.odds))
    return filters


def count_next_fixtures(
    db: Session,
    from_date: date | None = None,
    to_date: date | None = None,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
) -> int:
    stmt = select(func.count()).select_from(NextFixture).where(
        *_next_fixture_filters(
            from_date, to_date, player_name, odds_required, event_type
        )
    )
    return int(db.scalar(stmt) or 0)


def list_next_fixtures(
    db: Session,
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = 100,
    offset: int = 0,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
) -> list[NextFixture]:
    stmt = (
        select(NextFixture)
        .where(
            *_next_fixture_filters(
                from_date, to_date, player_name, odds_required, event_type
            )
        )
        .order_by(
            NextFixture.event_date.asc().nullslast(),
            NextFixture.event_time.asc().nullslast(),
            NextFixture.event_key.asc(),
        )
        .offset(offset)
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def _confidence(prob_player_1_win: float | None) -> float | None:
    if prob_player_1_win is None:
        return None
    return max(prob_player_1_win, 1.0 - prob_player_1_win)


def _prediction_read(
    prediction: MatchPrediction,
    odds: MatchWinnerOddsAverage | None = None,
    actual_winner: str | None = None,
) -> MatchPredictionRead:
    # Import locale: single_match_value importa da questo modulo.
    from backend.src.app.services.single_match_value import match_winner_value

    resolved_winner = prediction.actual_winner or actual_winner
    is_correct = None
    if resolved_winner is not None and prediction.predicted_winner is not None:
        is_correct = prediction.predicted_winner == resolved_winner

    predicted_winner_odds = _predicted_winner_odds(prediction.predicted_winner, odds)
    market_probability = _predicted_winner_market_probability(
        prediction.predicted_winner, odds
    )
    value = match_winner_value(
        predicted_winner=prediction.predicted_winner,
        prob_player_1_win=prediction.prob_player_1_win,
        market_odds=predicted_winner_odds,
        market_fair_probability=market_probability,
    )

    return MatchPredictionRead(
        event_key=prediction.event_key,
        model_version=prediction.model_version,
        model_name=prediction.model_name,
        predicted_at=prediction.predicted_at,
        prob_player_1_win=prediction.prob_player_1_win,
        predicted_winner=prediction.predicted_winner,
        actual_winner=resolved_winner,
        is_correct=is_correct,
        predicted_winner_odds=predicted_winner_odds,
        predicted_winner_market_probability=market_probability,
        odds_bookmaker_count=odds.odds_bookmaker_count if odds is not None else None,
        confidence=_confidence(prediction.prob_player_1_win),
        warnings=[],
        value_decision=value.value_decision,
        void_odds=value.void_odds,
        adjusted_probability=value.adjusted_probability,
    )


def _event_date_for_prediction(db: Session, event_key: int) -> date | None:
    next_fixture = db.scalar(
        select(NextFixture.event_date).where(NextFixture.event_key == event_key)
    )
    if next_fixture:
        return next_fixture
    return db.scalar(select(Fixture.event_date).where(Fixture.event_key == event_key))


def _next_fixture_odds(fixture: NextFixture) -> MatchWinnerOddsAverage | None:
    return average_match_winner_odds_from_record(
        FixtureOddsRecord(
            match_id=fixture.event_key,
            match_date=fixture.event_date,
            player_1_id=fixture.first_player_key,
            player_2_id=fixture.second_player_key,
            player_1_name=fixture.event_first_player,
            player_2_name=fixture.event_second_player,
            odds=fixture.odds,
        )
    )


def _fixture_odds(fixture: Fixture) -> MatchWinnerOddsAverage | None:
    return average_match_winner_odds_from_record(
        FixtureOddsRecord(
            match_id=fixture.event_key,
            match_date=fixture.event_date,
            player_1_id=fixture.first_player_key,
            player_2_id=fixture.second_player_key,
            player_1_name=fixture.event_first_player,
            player_2_name=fixture.event_second_player,
            odds=fixture.odds,
            event_live=fixture.event_live,
        )
    )


def _fixture_read_from_completed_fixture(fixture: Fixture) -> NextFixtureRead:
    score_snapshot = {
        "sets": fixture.scores or [],
        "current_game": fixture.event_game_result,
        "server": fixture.event_serve,
        "final_result": fixture.event_final_result,
        "status": fixture.event_status,
    }
    return NextFixtureRead(
        id=fixture.id_fixture,
        event_key=fixture.event_key,
        event_date=fixture.event_date,
        event_time=fixture.event_time,
        event_first_player=fixture.event_first_player,
        first_player_key=fixture.first_player_key,
        event_second_player=fixture.event_second_player,
        second_player_key=fixture.second_player_key,
        tournament_name=fixture.tournament_name,
        tournament_key=fixture.tournament_key,
        tournament_round=fixture.tournament_round,
        surface=None,
        event_status=fixture.event_status,
        event_winner=fixture.event_winner,
        event_live=fixture.event_live,
        event_type_type=fixture.event_type_type,
        live_score=score_snapshot,
        odds=fixture.odds,
        imported_at=None,
        week_start=None,
        week_end=None,
        source="api-tennis",
        is_completed=True,
        moved_to_fixture_at=None,
    )


def _predicted_winner_market_probability(
    predicted_winner: str | None,
    odds: MatchWinnerOddsAverage | None,
) -> float | None:
    """Probabilita' no-vig del vincitore predetto, dalle quote dei due lati."""
    if odds is None or predicted_winner not in {"First Player", "Second Player"}:
        return None
    try:
        first, second = no_vig_market_probabilities(odds.avg_player_1_odds, odds.avg_player_2_odds)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return first if predicted_winner == "First Player" else second


def _predicted_winner_odds(
    predicted_winner: str | None,
    odds: MatchWinnerOddsAverage | None,
) -> float | None:
    if odds is None:
        return None
    if predicted_winner == "First Player":
        return odds.avg_player_1_odds
    if predicted_winner == "Second Player":
        return odds.avg_player_2_odds
    return None


def _resolve_model_name(
    model_version: ModelVersion,
    model_name: str | None,
) -> str | None:
    if model_name is not None:
        return model_name
    try:
        return select_best_model(model_version).model_name
    except (FileNotFoundError, ValueError):
        return None


def _played_outcome_filters(outcome: PredictionOutcome):
    if outcome == "won":
        return [MatchPrediction.predicted_winner == Fixture.event_winner]
    if outcome == "lost":
        return [
            MatchPrediction.predicted_winner.isnot(None),
            MatchPrediction.predicted_winner != Fixture.event_winner,
        ]
    return []


def _played_fixture_filters(
    from_date: date | None,
    to_date: date | None,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
):
    filters = [Fixture.event_winner.in_(COMPLETED_WINNERS)]
    filters.extend(_played_date_filters(from_date, to_date))
    filters.extend(
        _player_name_filter(
            player_name,
            Fixture.event_first_player,
            Fixture.event_second_player,
        )
    )
    filters.extend(_event_type_filters(Fixture.event_type_type, event_type))
    if odds_required:
        filters.append(has_real_odds(Fixture.odds))
    return filters


def _played_prediction_exists_filter(
    model_version: ModelVersion,
    explicit_model_name: str | None,
    outcome: PredictionOutcome,
):
    if outcome == "all":
        return None

    conditions = [
        MatchPrediction.event_key == Fixture.event_key,
        MatchPrediction.model_version == model_version,
        MatchPrediction.predicted_winner.isnot(None),
        *_played_outcome_filters(outcome),
    ]
    if explicit_model_name is not None:
        conditions.append(MatchPrediction.model_name == explicit_model_name)

    return exists(select(1).where(*conditions))


def _played_date_bounds(
    status: FixturePredictionStatus,
    today: date,
    from_date: date | None,
    to_date: date | None,
) -> tuple[date | None, date | None]:
    if status not in {"played", "all"}:
        return from_date, to_date
    resolved_from = from_date if from_date is not None else today - timedelta(days=PLAYED_DAYS_BACK)
    resolved_to = to_date if to_date is not None else today
    return resolved_from, resolved_to


def _played_date_filters(from_date: date | None, to_date: date | None):
    filters = []
    if from_date is not None:
        filters.append(Fixture.event_date >= from_date)
    if to_date is not None:
        filters.append(Fixture.event_date <= to_date)
    return filters


def _played_base_filters(
    model_version: ModelVersion,
    explicit_model_name: str | None,
    from_date: date | None,
    to_date: date | None,
    outcome: PredictionOutcome,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
):
    filters = [
        *_played_fixture_filters(
            from_date, to_date, player_name, odds_required, event_type
        ),
    ]
    outcome_exists = _played_prediction_exists_filter(
        model_version,
        explicit_model_name,
        outcome,
    )
    if outcome_exists is not None:
        filters.append(outcome_exists)
    return filters


def count_played_fixtures(
    db: Session,
    *,
    model_version: ModelVersion,
    explicit_model_name: str | None,
    from_date: date | None = None,
    to_date: date | None = None,
    outcome: PredictionOutcome = "all",
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
) -> int:
    stmt = select(func.count()).select_from(Fixture).where(
        *_played_base_filters(
            model_version,
            explicit_model_name,
            from_date,
            to_date,
            outcome,
            player_name,
            odds_required,
            event_type,
        )
    )
    return int(db.scalar(stmt) or 0)


def _played_has_prediction_expr(
    model_version: ModelVersion,
    explicit_model_name: str | None,
):
    conditions = [
        MatchPrediction.event_key == Fixture.event_key,
        MatchPrediction.model_version == model_version,
        MatchPrediction.predicted_winner.isnot(None),
    ]
    if explicit_model_name is not None:
        conditions.append(MatchPrediction.model_name == explicit_model_name)
    return exists(select(1).where(*conditions))


def list_played_fixtures(
    db: Session,
    *,
    model_version: ModelVersion,
    explicit_model_name: str | None,
    from_date: date | None = None,
    to_date: date | None = None,
    outcome: PredictionOutcome = "all",
    limit: int = 100,
    offset: int = 0,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
) -> list[Fixture]:
    has_prediction = _played_has_prediction_expr(model_version, explicit_model_name)
    stmt = (
        select(Fixture)
        .where(
            *_played_base_filters(
                model_version,
                explicit_model_name,
                from_date,
                to_date,
                outcome,
                player_name,
                odds_required,
                event_type,
            )
        )
        .order_by(
            # Prefer rows with a stored prediction so "Giocate" page 1 is useful.
            has_prediction.desc(),
            Fixture.event_date.desc().nullslast(),
            Fixture.event_time.desc().nullslast(),
            Fixture.event_key.desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def list_played_fixtures_with_predictions(
    db: Session,
    *,
    model_version: ModelVersion,
    explicit_model_name: str | None,
    from_date: date | None = None,
    to_date: date | None = None,
    outcome: PredictionOutcome = "all",
    limit: int = 100,
    offset: int = 0,
    player_name: str | None = None,
    odds_required: bool = False,
    event_type: TournamentTypeFilter | None = None,
) -> list[tuple[Fixture, MatchPrediction | None]]:
    fixtures = list_played_fixtures(
        db,
        model_version=model_version,
        explicit_model_name=explicit_model_name,
        from_date=from_date,
        to_date=to_date,
        outcome=outcome,
        limit=limit,
        offset=offset,
        player_name=player_name,
        odds_required=odds_required,
        event_type=event_type,
    )
    if not fixtures:
        return []

    selected_model_name = explicit_model_name or _resolve_model_name(
        model_version,
        None,
    )
    prediction_by_key = _predictions_by_event_key_with_fallback(
        db,
        [fixture.event_key for fixture in fixtures],
        model_version,
        selected_model_name,
    )
    return [
        (fixture, prediction_by_key.get(fixture.event_key))
        for fixture in fixtures
    ]


def _upcoming_date_bounds(
    status: FixturePredictionStatus,
    today: date,
    from_date: date | None,
    to_date: date | None,
) -> tuple[date | None, date | None]:
    if status not in {"upcoming", "all"}:
        return from_date, to_date
    resolved_from = from_date if from_date is not None else today
    resolved_to = (
        to_date
        if to_date is not None
        else today + timedelta(days=UPCOMING_DAYS_FORWARD)
    )
    return resolved_from, resolved_to


def _predictions_by_event_key(
    db: Session,
    event_keys: list[int],
    model_version: ModelVersion,
    selected_model_name: str | None,
) -> dict[int, MatchPrediction]:
    if not event_keys:
        return {}

    prediction_stmt = (
        select(MatchPrediction)
        .where(
            MatchPrediction.event_key.in_(event_keys),
            MatchPrediction.model_version == model_version,
        )
        .order_by(MatchPrediction.predicted_at.desc())
    )
    if selected_model_name is not None:
        prediction_stmt = prediction_stmt.where(MatchPrediction.model_name == selected_model_name)

    prediction_by_key: dict[int, MatchPrediction] = {}
    for prediction in db.scalars(prediction_stmt).all():
        prediction_by_key.setdefault(prediction.event_key, prediction)
    return prediction_by_key


def _predictions_by_event_key_with_fallback(
    db: Session,
    event_keys: list[int],
    model_version: ModelVersion,
    preferred_model_name: str | None,
) -> dict[int, MatchPrediction]:
    prediction_by_key = _predictions_by_event_key(
        db,
        event_keys,
        model_version,
        preferred_model_name,
    )
    if preferred_model_name is None:
        return prediction_by_key

    missing_keys = [event_key for event_key in event_keys if event_key not in prediction_by_key]
    if not missing_keys:
        return prediction_by_key

    fallback_predictions = _predictions_by_event_key(
        db,
        missing_keys,
        model_version,
        None,
    )
    for event_key, prediction in fallback_predictions.items():
        prediction_by_key.setdefault(event_key, prediction)
    return prediction_by_key


def _attach_lifecycle_fields(
    base: NextFixtureRead,
    *,
    event_winner: str | None = None,
    event_final_result: str | None = None,
    event_live: str | None = None,
) -> NextFixtureRead:
    lifecycle = classify_match_lifecycle(
        event_status=base.event_status,
        event_winner=event_winner,
        event_final_result=event_final_result,
        event_live=event_live,
        is_completed=base.is_completed,
    )
    return base.model_copy(
        update={
            "match_lifecycle_status": lifecycle,
            "match_lifecycle_label": match_lifecycle_label(lifecycle),
        }
    )


def _latest_odds_capture_by_event_key(
    db: Session,
    event_keys: list[int],
) -> dict[int, datetime]:
    """Latest match-winner odds capture per event (one grouped query, UTC-aware)."""
    if not event_keys:
        return {}
    rows = db.execute(
        select(
            PrematchOddsSnapshot.event_key,
            func.max(PrematchOddsSnapshot.captured_at),
        )
        .where(
            PrematchOddsSnapshot.event_key.in_(event_keys),
            PrematchOddsSnapshot.market == "match_winner",
        )
        .group_by(PrematchOddsSnapshot.event_key)
    ).all()
    captured: dict[int, datetime] = {}
    for event_key, captured_at in rows:
        if captured_at is None:
            continue
        # captured_at is stored UTC-naive (see prematch_odds_snapshots._as_utc_naive).
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=timezone.utc)
        captured[int(event_key)] = captured_at
    return captured


def _prior_match_counts_by_player(
    db: Session,
    player_keys: list[int],
) -> dict[int, int]:
    """Completed singles matches per player, one aggregate query.

    Same rows as ``dataset_builder.load_legacy_match_rows``, i.e. the history
    the predictor ingests (``PreMatchFeatureBuilder.prior_match_count``).
    Players without any such match are returned with 0.
    """
    keys = sorted({int(key) for key in player_keys if key is not None})
    if not keys:
        return {}
    completed_singles = (
        Fixture.event_date.is_not(None),
        Fixture.first_player_key.is_not(None),
        Fixture.second_player_key.is_not(None),
        Fixture.event_winner.in_(["First Player", "Second Player"]),
        Fixture.event_final_result.is_not(None),
        Fixture.event_final_result != "-",
        Fixture.event_type_type.ilike("%singles%"),
        ~Fixture.event_type_type.ilike("%doubles%"),
        ~Fixture.event_type_type.ilike("%teams%"),
    )
    appearances = union_all(
        select(Fixture.first_player_key.label("player_key")).where(
            Fixture.first_player_key.in_(keys), *completed_singles
        ),
        select(Fixture.second_player_key.label("player_key")).where(
            Fixture.second_player_key.in_(keys), *completed_singles
        ),
    ).subquery()
    rows = db.execute(
        select(appearances.c.player_key, func.count()).group_by(appearances.c.player_key)
    ).all()
    counts = dict.fromkeys(keys, 0)
    for player_key, total in rows:
        counts[int(player_key)] = int(total)
    return counts


def _prior_match_counts_for_fixtures(
    db: Session,
    fixtures: list[NextFixture],
) -> dict[int, int] | None:
    """Player history for a page, or ``None`` when the check is disabled (default)."""
    if not get_settings().prediction_data_quality_history_enabled:
        return None
    player_keys: list[int] = []
    for fixture in fixtures:
        player_keys.extend(
            key for key in (fixture.first_player_key, fixture.second_player_key) if key is not None
        )
    return _prior_match_counts_by_player(db, player_keys)


def _read_time_data_quality(
    fixture: NextFixture,
    fixture_odds: MatchWinnerOddsAverage | None,
    *,
    model_version: str | None = None,
    prior_match_counts: dict[int, int] | None = None,
) -> dict:
    """Evidence behind a stored prediction, as it can be verified when it is read.

    Always evaluated (no query): surface, odds, bookmaker count and the feature
    columns the serving pipeline cannot build for the model version (ATP
    enrichment: reported under ``systemic_gaps``, never a downgrade).
    Player history is evaluated only when ``prior_match_counts`` is given
    (``prediction_data_quality_history_enabled``); ranking is never evaluated
    here. What was not evaluated is listed, never assumed.
    """
    surface = (fixture.surface or "").strip().lower()
    bookmaker_count = fixture_odds.odds_bookmaker_count if fixture_odds is not None else None
    evaluated = ["surface", "odds", "bookmaker_count"]
    not_evaluated = ["ranking"]

    unavailable_columns: list[str] | None = None
    if model_version:
        unavailable_columns = serving_unavailable_feature_columns(model_version)
        evaluated.append("enrichment_features")
    else:
        not_evaluated.append("enrichment_features")

    player_1_prior = player_2_prior = None
    if prior_match_counts is not None:
        # A missing player key is not "no history": it stays not evaluated.
        if fixture.first_player_key is not None:
            player_1_prior = prior_match_counts.get(int(fixture.first_player_key), 0)
        if fixture.second_player_key is not None:
            player_2_prior = prior_match_counts.get(int(fixture.second_player_key), 0)
        evaluated.append("player_history")
    else:
        not_evaluated.insert(0, "player_history")

    quality = assess_data_sufficiency(
        player_1_prior_matches=player_1_prior,
        player_2_prior_matches=player_2_prior,
        surface_known=bool(surface) and surface != "unknown",
        odds_available=fixture_odds is not None,
        bookmaker_count=bookmaker_count,
        unavailable_feature_columns=unavailable_columns,
    )
    quality["evaluated"] = evaluated
    quality["not_evaluated"] = not_evaluated
    return quality


def _wrap_upcoming_fixture(
    fixture: NextFixture,
    stored_prediction: MatchPrediction | None,
    extra_markets: list[ExtraMarketPredictionRead] | None = None,
    odds_captured_at: datetime | None = None,
    prior_match_counts: dict[int, int] | None = None,
) -> NextFixtureWithPrediction:
    fixture_odds = _next_fixture_odds(fixture)
    prediction = (
        _prediction_read(stored_prediction, fixture_odds) if stored_prediction else None
    )
    if prediction is not None:
        prediction = prediction.model_copy(
            update={
                "data_quality": _read_time_data_quality(
                    fixture,
                    fixture_odds,
                    model_version=prediction.model_version,
                    prior_match_counts=prior_match_counts,
                )
            }
        )
    final_result = (
        fixture.live_score.get("final_result")
        if isinstance(fixture.live_score, dict)
        else None
    )
    base = _attach_lifecycle_fields(
        NextFixtureRead.model_validate(fixture),
        event_winner=fixture.event_winner,
        event_final_result=final_result,
        event_live=fixture.event_live,
    )
    return NextFixtureWithPrediction(
        **base.model_dump(),
        prediction=prediction,
        prediction_warning=None if prediction is not None else "missing_persisted_prediction",
        extra_markets=extra_markets or [],
        odds_captured_at=odds_captured_at,
    )


def _wrap_played_fixture(
    fixture: Fixture,
    stored_prediction: MatchPrediction | None,
    extra_markets: list[ExtraMarketPredictionRead] | None = None,
) -> NextFixtureWithPrediction:
    fixture_odds = _fixture_odds(fixture)
    base = _attach_lifecycle_fields(
        _fixture_read_from_completed_fixture(fixture),
        event_winner=fixture.event_winner,
        event_final_result=fixture.event_final_result,
        event_live=fixture.event_live,
    )
    if stored_prediction is None:
        return NextFixtureWithPrediction(
            **base.model_dump(),
            prediction=None,
            prediction_warning="missing_persisted_prediction",
            extra_markets=extra_markets or [],
        )
    return NextFixtureWithPrediction(
        **base.model_dump(),
        prediction=_prediction_read(
            stored_prediction,
            fixture_odds,
            actual_winner=fixture.event_winner,
        ),
        prediction_warning=None,
        extra_markets=extra_markets or [],
    )


def get_next_fixtures_with_predictions(
    db: Session,
    model_version: ModelVersion = DEFAULT_ACTIVE_MATCH_WINNER_VERSION,
    model_name: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = 100,
    offset: int = 0,
    status: FixturePredictionStatus = "upcoming",
    outcome: PredictionOutcome = "all",
    player_name: str | None = None,
    event_type: TournamentTypeFilter | None = None,
) -> FixturesWithPredictionsPage:
    today = date.today()
    odds_required = model_version in ODDS_REQUIRED_VERSIONS
    upcoming_from, upcoming_to = _upcoming_date_bounds(status, today, from_date, to_date)
    played_from, played_to = _played_date_bounds(status, today, from_date, to_date)

    upcoming_model_name = _resolve_model_name(model_version, model_name)
    played_model_name = upcoming_model_name
    results: list[NextFixtureWithPrediction] = []

    if status == "upcoming":
        total = count_next_fixtures(
            db,
            from_date=upcoming_from,
            to_date=upcoming_to,
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        fixtures = list_next_fixtures(
            db=db,
            from_date=upcoming_from,
            to_date=upcoming_to,
            limit=limit,
            offset=offset,
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        prediction_by_key = _predictions_by_event_key_with_fallback(
            db,
            [fixture.event_key for fixture in fixtures],
            model_version,
            upcoming_model_name,
        )
        extra_by_key = _extra_markets_by_event_key(
            db, [fixture.event_key for fixture in fixtures]
        )
        odds_capture_by_key = _latest_odds_capture_by_event_key(
            db, [fixture.event_key for fixture in fixtures]
        )
        prior_match_counts = _prior_match_counts_for_fixtures(db, fixtures)
        results = [
            _wrap_upcoming_fixture(
                fixture,
                prediction_by_key.get(fixture.event_key),
                extra_by_key.get(fixture.event_key),
                odds_capture_by_key.get(fixture.event_key),
                prior_match_counts,
            )
            for fixture in fixtures
        ]
    elif status == "played":
        total = count_played_fixtures(
            db,
            model_version=model_version,
            explicit_model_name=played_model_name,
            from_date=played_from,
            to_date=played_to,
            outcome=outcome,
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        played_rows = list_played_fixtures_with_predictions(
            db,
            model_version=model_version,
            explicit_model_name=played_model_name,
            from_date=played_from,
            to_date=played_to,
            outcome=outcome,
            limit=limit,
            offset=offset,
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        extra_by_key = _extra_markets_by_event_key(
            db, [fixture.event_key for fixture, _ in played_rows]
        )
        results = [
            _wrap_played_fixture(
                fixture,
                stored_prediction,
                extra_by_key.get(fixture.event_key),
            )
            for fixture, stored_prediction in played_rows
        ]
    else:
        upcoming_total = count_next_fixtures(
            db,
            from_date=upcoming_from,
            to_date=upcoming_to,
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        played_total = count_played_fixtures(
            db,
            model_version=model_version,
            explicit_model_name=played_model_name,
            from_date=played_from,
            to_date=played_to,
            outcome=outcome if outcome != "all" else "all",
            player_name=player_name,
            odds_required=odds_required,
            event_type=event_type,
        )
        total = upcoming_total + played_total

        if offset < upcoming_total:
            upcoming_limit = min(limit, upcoming_total - offset)
            fixtures = list_next_fixtures(
                db=db,
                from_date=upcoming_from,
                to_date=upcoming_to,
                limit=upcoming_limit,
                offset=offset,
                player_name=player_name,
                odds_required=odds_required,
                event_type=event_type,
            )
            prediction_by_key = _predictions_by_event_key_with_fallback(
                db,
                [fixture.event_key for fixture in fixtures],
                model_version,
                upcoming_model_name,
            )
            extra_by_key = _extra_markets_by_event_key(
                db, [fixture.event_key for fixture in fixtures]
            )
            odds_capture_by_key = _latest_odds_capture_by_event_key(
                db, [fixture.event_key for fixture in fixtures]
            )
            prior_match_counts = _prior_match_counts_for_fixtures(db, fixtures)
            results.extend(
                _wrap_upcoming_fixture(
                    fixture,
                    prediction_by_key.get(fixture.event_key),
                    extra_by_key.get(fixture.event_key),
                    odds_capture_by_key.get(fixture.event_key),
                    prior_match_counts,
                )
                for fixture in fixtures
            )
            remaining = limit - len(results)
            if remaining > 0:
                played_rows = list_played_fixtures_with_predictions(
                    db,
                    model_version=model_version,
                    explicit_model_name=played_model_name,
                    from_date=played_from,
                    to_date=played_to,
                    outcome=outcome,
                    limit=remaining,
                    offset=0,
                    player_name=player_name,
                    odds_required=odds_required,
                    event_type=event_type,
                )
                extra_by_key_played = _extra_markets_by_event_key(
                    db, [fixture.event_key for fixture, _ in played_rows]
                )
                results.extend(
                    _wrap_played_fixture(
                        fixture,
                        stored_prediction,
                        extra_by_key_played.get(fixture.event_key),
                    )
                    for fixture, stored_prediction in played_rows
                )
        else:
            played_rows = list_played_fixtures_with_predictions(
                db,
                model_version=model_version,
                explicit_model_name=played_model_name,
                from_date=played_from,
                to_date=played_to,
                outcome=outcome,
                limit=limit,
                offset=offset - upcoming_total,
                player_name=player_name,
                odds_required=odds_required,
                event_type=event_type,
            )
            extra_by_key = _extra_markets_by_event_key(
                db, [fixture.event_key for fixture, _ in played_rows]
            )
            results = [
                _wrap_played_fixture(
                    fixture,
                    stored_prediction,
                    extra_by_key.get(fixture.event_key),
                )
                for fixture, stored_prediction in played_rows
            ]

    return FixturesWithPredictionsPage(
        items=results,
        total=total,
        offset=offset,
        limit=limit,
    )


def compute_daily_prediction_stats(
    db: Session,
    model_version: ModelVersion,
    model_name: str | None = None,
    from_day: int = 0,
    to_day: int | None = None,
    reference_date: date | None = None,
) -> DailyPredictionStatsResponse:
    today = reference_date or date.today()
    days: list[DailyPredictionStatsDay] = []

    stmt = select(MatchPrediction).where(MatchPrediction.model_version == model_version)
    if model_name is not None:
        stmt = stmt.where(MatchPrediction.model_name == model_name)
    predictions = list(db.scalars(stmt).all())
    event_dates, actual_winners = _prediction_match_context(db, predictions)
    odds_by_key = _prediction_odds_context(db, predictions)

    if to_day is None:
        available_offsets = [
            (today - event_date).days
            for event_date in event_dates.values()
            if event_date is not None and event_date <= today
        ]
        to_day = max(available_offsets, default=from_day)
        to_day = max(to_day, from_day)

    for day_offset in range(from_day, to_day + 1):
        target_date = today - timedelta(days=day_offset)
        day_predictions = [
            prediction
            for prediction in predictions
            if event_dates.get(prediction.event_key) == target_date
        ]
        resolved = [
            prediction
            for prediction in day_predictions
            if _actual_winner(prediction, actual_winners) is not None
        ]
        correct = [
            prediction
            for prediction in resolved
            if _is_correct(prediction, actual_winners)
        ]
        pending = len(day_predictions) - len(resolved)
        lost = len(resolved) - len(correct)
        accuracy_pct = (
            (len(correct) / len(resolved) * 100.0) if resolved else None
        )
        odds_stats = _odds_stats_payload(resolved, actual_winners, odds_by_key)
        days.append(
            DailyPredictionStatsDay(
                day_offset=day_offset,
                date=target_date,
                predictions_total=len(day_predictions),
                predictions_resolved=len(resolved),
                predictions_correct=len(correct),
                predictions_lost=lost,
                accuracy_pct=accuracy_pct,
                pending=pending,
                predictions_with_odds=odds_stats.predictions_with_odds,
                avg_predicted_winner_odds=odds_stats.avg_predicted_winner_odds,
                avg_winning_odds=odds_stats.avg_winning_odds,
                theoretical_profit_units=odds_stats.theoretical_profit_units,
                theoretical_roi_pct=odds_stats.theoretical_roi_pct,
            )
        )

    return DailyPredictionStatsResponse(model_version=model_version, days=days)


def _prediction_match_context(
    db: Session,
    predictions: list[MatchPrediction],
) -> tuple[dict[int, date | None], dict[int, str | None]]:
    event_dates: dict[int, date | None] = {}
    actual_winners: dict[int, str | None] = {}
    for prediction in predictions:
        if prediction.event_key not in event_dates:
            event_dates[prediction.event_key] = _event_date_for_prediction(
                db,
                prediction.event_key,
            )
        if prediction.event_key not in actual_winners:
            actual_winners[prediction.event_key] = prediction.actual_winner or db.scalar(
                select(Fixture.event_winner).where(Fixture.event_key == prediction.event_key)
            )
    return event_dates, actual_winners


def _prediction_odds_context(
    db: Session,
    predictions: list[MatchPrediction],
) -> dict[int, MatchWinnerOddsAverage | None]:
    odds_by_key: dict[int, MatchWinnerOddsAverage | None] = {}
    for prediction in predictions:
        if prediction.event_key in odds_by_key:
            continue

        fixture = db.scalar(
            select(Fixture).where(
                Fixture.event_key == prediction.event_key,
                has_real_odds(Fixture.odds),
            )
        )
        if fixture is not None:
            odds_by_key[prediction.event_key] = _fixture_odds(fixture)
            continue

        next_fixture = db.scalar(
            select(NextFixture).where(
                NextFixture.event_key == prediction.event_key,
                has_real_odds(NextFixture.odds),
            )
        )
        odds_by_key[prediction.event_key] = (
            _next_fixture_odds(next_fixture) if next_fixture is not None else None
        )
    return odds_by_key


def _actual_winner(
    prediction: MatchPrediction,
    actual_winners: dict[int, str | None],
) -> str | None:
    return prediction.actual_winner or actual_winners.get(prediction.event_key)


def _is_correct(
    prediction: MatchPrediction,
    actual_winners: dict[int, str | None],
) -> bool:
    actual_winner = _actual_winner(prediction, actual_winners)
    if actual_winner is None:
        return False
    return prediction.predicted_winner == actual_winner


def _average(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _odds_stats_payload(
    resolved_predictions: list[MatchPrediction],
    actual_winners: dict[int, str | None],
    odds_by_key: dict[int, MatchWinnerOddsAverage | None],
) -> PredictionOddsStats:
    """Unit-stake P/L for resolved singles only (void/cancelled never enter here).

    Callers pass predictions that already have a bettable winner; cancelled /
    non-played matches are excluded so they cannot count as losses.
    """
    predicted_winner_odds: list[float] = []
    winning_odds: list[float] = []
    profits: list[float] = []
    stake_total = 0.0

    for prediction in resolved_predictions:
        odds = _predicted_winner_odds(
            prediction.predicted_winner,
            odds_by_key.get(prediction.event_key),
        )
        if odds is None:
            continue

        actual_winner = _actual_winner(prediction, actual_winners)
        settlement = settle_simulated_bet(
            lifecycle="completed",
            predicted_winner=prediction.predicted_winner,
            actual_winner=actual_winner,
            market_odds=odds,
        )
        if not settlement.include_in_roi:
            continue

        predicted_winner_odds.append(odds)
        if settlement.is_correct:
            winning_odds.append(odds)
        profits.append(settlement.profit_units)
        stake_total += settlement.stake_units

    profit = sum(profits)
    stake_count = len(profits)
    return PredictionOddsStats(
        predictions_with_odds=stake_count,
        avg_predicted_winner_odds=_average(predicted_winner_odds),
        avg_winning_odds=_average(winning_odds),
        theoretical_profit_units=profit,
        theoretical_roi_pct=(profit / stake_total * 100.0) if stake_total else None,
    )


def _summary_payload(
    predictions: list[MatchPrediction],
    actual_winners: dict[int, str | None],
) -> tuple[int, int, int, int, float | None]:
    resolved = [
        prediction
        for prediction in predictions
        if _actual_winner(prediction, actual_winners) is not None
    ]
    correct = [
        prediction
        for prediction in resolved
        if _is_correct(prediction, actual_winners)
    ]
    pending = len(predictions) - len(resolved)
    lost = len(resolved) - len(correct)
    accuracy_pct = (len(correct) / len(resolved) * 100.0) if resolved else None
    return len(resolved), len(correct), lost, pending, accuracy_pct


def _model_breakdown(
    predictions: list[MatchPrediction],
    actual_winners: dict[int, str | None],
    odds_by_key: dict[int, MatchWinnerOddsAverage | None],
) -> list[PredictionModelBreakdown]:
    grouped: dict[tuple[str, str | None], list[MatchPrediction]] = defaultdict(list)
    for prediction in predictions:
        grouped[(prediction.model_version, prediction.model_name)].append(prediction)

    breakdown: list[PredictionModelBreakdown] = []
    for (model_version, model_name), group in sorted(grouped.items()):
        resolved, correct, lost, pending, accuracy_pct = _summary_payload(
            group,
            actual_winners,
        )
        resolved_group = [
            prediction
            for prediction in group
            if _actual_winner(prediction, actual_winners) is not None
        ]
        odds_stats = _odds_stats_payload(resolved_group, actual_winners, odds_by_key)
        breakdown.append(
            PredictionModelBreakdown(
                model_version=model_version,
                model_name=model_name,
                predictions_total=len(group),
                predictions_resolved=resolved,
                predictions_correct=correct,
                predictions_lost=lost,
                accuracy_pct=accuracy_pct,
                pending=pending,
                predictions_with_odds=odds_stats.predictions_with_odds,
                avg_predicted_winner_odds=odds_stats.avg_predicted_winner_odds,
                avg_winning_odds=odds_stats.avg_winning_odds,
                theoretical_profit_units=odds_stats.theoretical_profit_units,
                theoretical_roi_pct=odds_stats.theoretical_roi_pct,
            )
        )
    return breakdown


def compute_prediction_summary(
    db: Session,
    model_version: ModelVersion,
    model_name: str | None = None,
) -> PredictionSummaryResponse:
    stmt = select(MatchPrediction).where(MatchPrediction.model_version == model_version)
    if model_name is not None:
        stmt = stmt.where(MatchPrediction.model_name == model_name)
    predictions = list(db.scalars(stmt).all())
    _event_dates, actual_winners = _prediction_match_context(db, predictions)
    odds_by_key = _prediction_odds_context(db, predictions)
    resolved, correct, lost, pending, accuracy_pct = _summary_payload(
        predictions,
        actual_winners,
    )
    resolved_predictions = [
        prediction
        for prediction in predictions
        if _actual_winner(prediction, actual_winners) is not None
    ]
    odds_stats = _odds_stats_payload(resolved_predictions, actual_winners, odds_by_key)
    return PredictionSummaryResponse(
        model_version=model_version,
        predictions_total=len(predictions),
        predictions_resolved=resolved,
        predictions_correct=correct,
        predictions_lost=lost,
        accuracy_pct=accuracy_pct,
        pending=pending,
        predictions_with_odds=odds_stats.predictions_with_odds,
        avg_predicted_winner_odds=odds_stats.avg_predicted_winner_odds,
        avg_winning_odds=odds_stats.avg_winning_odds,
        theoretical_profit_units=odds_stats.theoretical_profit_units,
        theoretical_roi_pct=odds_stats.theoretical_roi_pct,
        breakdown=_model_breakdown(predictions, actual_winners, odds_by_key),
    )
