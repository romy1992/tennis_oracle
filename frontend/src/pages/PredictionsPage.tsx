import { Fragment, useCallback, useEffect, useMemo, useState } from "react";

import { EmptyState, ErrorState, LoadingState } from "../components/Status";
import { LiveMatchesPanel, MatchScoreSnapshot } from "../components/LiveMatchesPanel";
import { useGlobalUpdate } from "../hooks/useGlobalUpdate";
import { apiClient } from "../services/apiClient";
import type {
  ImportStatusResponse,
  MLModelVersion,
  MatchPrediction,
  ModelsVersionsResultsResponse,
  ExtraMarketPrediction,
  NextFixtureWithPrediction,
  SingleMatchValueDecision,
  SingleMatchValueResponse
} from "../types/api";
import { classifySingleBetValue } from "../utils/minEdge";
import {
  DEFAULT_MODEL_VERSION,
  modelVersionLabel,
  resolvePreferredModelVersion,
  writeStoredModelVersion
} from "../utils/modelVersion";
import { formatDate } from "../utils/tennis";
import { formatLiveScore, isLiveMatch } from "../utils/liveScore";


type FixtureStatusFilter = "upcoming" | "played" | "all";
type OutcomeFilter = "all" | "won" | "lost";
type MarketTab =
  | "match_winner"
  | "first_set_winner"
  | "over_under_games"
  | "first_set_games"
  | "number_of_sets"
  | "handicap_games"
  | "tiebreak_in_match";
type TournamentTypeFilter = "all" | "atp" | "wta" | "challenger" | "itf";

const PAGE_SIZE = 50;
const LIVE_UI_REFRESH_MS = 60_000;

const statusTabs: Array<{ value: FixtureStatusFilter; label: string }> = [
  { value: "upcoming", label: "Da giocare" },
  { value: "played", label: "Giocate" },
  { value: "all", label: "Tutte" }
];

const outcomeTabs: Array<{ value: OutcomeFilter; label: string }> = [
  { value: "all", label: "Tutte" },
  { value: "won", label: "Prese" },
  { value: "lost", label: "Perse" }
];

const marketTabs: Array<{ value: MarketTab; label: string }> = [
  { value: "match_winner", label: "Vincitore partita" },
  { value: "first_set_winner", label: "Vincitore 1° set" },
  { value: "over_under_games", label: "Over/Under Games" },
  { value: "first_set_games", label: "Game 1° set" },
  { value: "number_of_sets", label: "Numero di set" },
  { value: "handicap_games", label: "Handicap game" },
  { value: "tiebreak_in_match", label: "Tie-break" }
];

const tournamentTypeTabs: Array<{ value: TournamentTypeFilter; label: string }> = [
  { value: "all", label: "Tutti i tipi" },
  { value: "atp", label: "ATP" },
  { value: "wta", label: "WTA" },
  { value: "challenger", label: "Challenger" },
  { value: "itf", label: "ITF" }
];

function formatProb(value: number | null | undefined) {
  if (value === null || value === undefined) return "-";
  return `${(value * 100).toLocaleString("it-IT", { maximumFractionDigits: 1 })}%`;
}

function formatTime(value: string | null | undefined) {
  if (!value) return "-";
  return value.slice(0, 5);
}

function formatOdds(value: number | null | undefined) {
  if (value === null || value === undefined) return "—";
  return value.toLocaleString("it-IT", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
}

function formatSignedPct(value: number | null | undefined) {
  if (value === null || value === undefined) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toLocaleString("it-IT", { maximumFractionDigits: 1 })}%`;
}

function formatDateTime(value: string | null | undefined) {
  if (!value) return "-";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("it-IT", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit"
  });
}

function winnerLabel(
  fixture: NextFixtureWithPrediction,
  winner: string | null | undefined
) {
  if (!winner) return "-";
  if (winner === "First Player") return fixture.event_first_player ?? "Player 1";
  if (winner === "Second Player") return fixture.event_second_player ?? "Player 2";
  return winner;
}

function resultDot(fixture: MergedFixtureRow, show: boolean) {
  if (!show || !fixture.is_completed) return null;
  const anyPrediction = Object.values(fixture.predictionsByModel).find(Boolean);
  if (anyPrediction?.is_correct === null || anyPrediction?.is_correct === undefined) {
    return null;
  }
  return anyPrediction.is_correct ? "win" : "loss";
}

function predictionOutcomeLabel(prediction: MatchPrediction | null | undefined) {
  if (prediction?.is_correct === true) return "Previsione presa";
  if (prediction?.is_correct === false) return "Previsione persa";
  return null;
}

function decisionClass(decision: SingleMatchValueDecision) {
  return decision.toLowerCase().replace(/\s+/g, "-");
}

function modelProbForWinner(
  predictedWinner: string | null | undefined,
  probPlayer1Win: number | null | undefined
): number | null {
  if (probPlayer1Win == null || !predictedWinner) return null;
  if (predictedWinner === "First Player") return probPlayer1Win;
  if (predictedWinner === "Second Player") return 1 - probPlayer1Win;
  return null;
}

function resolveValueItem(
  analysis: SingleMatchValueResponse | undefined,
  eventKey: number,
  globalMinEdge: number,
  prediction?: MatchPrediction | null
): { void_odds: number; decision: SingleMatchValueDecision } | null {
  const item = analysis?.items.find((entry) => entry.match_id === eventKey);
  if (item) {
    const decision = classifySingleBetValue(item.market_odds, item.void_odds, globalMinEdge);
    return {
      void_odds: item.void_odds,
      decision
    };
  }

  // Fallback for played rows: derive void/decision from the prediction already on the fixture.
  const modelProb = modelProbForWinner(
    prediction?.predicted_winner,
    prediction?.prob_player_1_win
  );
  const marketOdds = prediction?.predicted_winner_odds;
  if (modelProb == null || modelProb <= 0 || marketOdds == null) {
    return null;
  }
  const voidOdds = 1 / modelProb;
  const decision = classifySingleBetValue(marketOdds, voidOdds, globalMinEdge);
  return {
    void_odds: voidOdds,
    decision
  };
}

type ExtraMarketValue = {
  void_odds: number | null;
  decision: SingleMatchValueDecision | null;
  expected_roi: number | null;
};

/** Void odds is always computable from the model probability alone; odds/edge
 * (and therefore PLAY/BORDERLINE/NO BET + expected ROI) require a real market
 * quote for this exact selection (only over_under_games has one so far). */
function resolveExtraMarketValue(
  item: ExtraMarketPrediction | undefined,
  globalMinEdge: number
): ExtraMarketValue {
  if (!item) {
    return { void_odds: null, decision: null, expected_roi: null };
  }
  if (item.odds == null || item.void_odds == null) {
    return { void_odds: item.void_odds, decision: null, expected_roi: null };
  }
  const decision = classifySingleBetValue(item.odds, item.void_odds, globalMinEdge);
  const expectedRoi = item.probability != null ? item.odds * item.probability - 1 : null;
  return { void_odds: item.void_odds, decision, expected_roi: expectedRoi };
}

function PaginationControls({
  page,
  totalPages,
  onPrevious,
  onNext
}: {
  page: number;
  totalPages: number;
  onPrevious: () => void;
  onNext: () => void;
}) {
  if (totalPages <= 1) return null;

  return (
    <div className="pagination">
      <button
        type="button"
        className="action-button"
        disabled={page <= 1}
        onClick={onPrevious}
      >
        Precedente
      </button>
      <span className="pagination-label">
        Pagina {page} di {totalPages}
      </span>
      <button
        type="button"
        className="action-button"
        disabled={page >= totalPages}
        onClick={onNext}
      >
        Successiva
      </button>
    </div>
  );
}

type MergedFixtureRow = NextFixtureWithPrediction & {
  predictionsByModel: Record<string, MatchPrediction | null>;
};

function modelLabel(name: string) {
  if (name === "logistic_regression") return "Logistic";
  if (name === "random_forest") return "Random Forest";
  return name;
}

function extraMarketLabel(market: string) {
  if (market === "first_set_winner") return "1° Set";
  if (market === "over_under_games") return "O/U Games";
  if (market === "first_set_games") return "Game 1° set";
  if (market === "number_of_sets") return "Numero di set";
  if (market === "handicap_games") return "Handicap game";
  if (market === "tiebreak_in_match") return "Tie-break";
  return market;
}

/** "First Player"/"Second Player" → nome giocatore reale; altre selection (es.
 * "Over 20.5") passano invariate. Riusa winnerLabel gia' definita sopra. */
function extraMarketSelectionLabel(
  fixture: NextFixtureWithPrediction,
  item: ExtraMarketPrediction
) {
  // Anche le selezioni con linea (handicap "First Player -4.5") mostrano il nome del giocatore.
  const match = /^(First Player|Second Player)(.*)$/.exec(item.selection);
  if (match) {
    return `${winnerLabel(fixture, match[1])}${match[2]}`;
  }
  return item.selection;
}

export function PredictionsPage() {
  const { status: globalStatus, isRunning: globalUpdating, lastCompletedAt } = useGlobalUpdate();
  const [availableVersions, setAvailableVersions] = useState<ModelsVersionsResultsResponse["versions"]>([]);
  const [activeVersion, setActiveVersion] = useState<MLModelVersion>(DEFAULT_MODEL_VERSION);
  const [fixtures, setFixtures] = useState<MergedFixtureRow[]>([]);
  const [modelNames, setModelNames] = useState<string[]>([]);
  const [totalFixtures, setTotalFixtures] = useState(0);
  const [singleValueByModel, setSingleValueByModel] = useState<Record<string, SingleMatchValueResponse>>({});
  const [importStatus, setImportStatus] = useState<ImportStatusResponse | null>(null);
  const [statusFilter, setStatusFilter] = useState<FixtureStatusFilter>("upcoming");
  const [tournamentTypeFilter, setTournamentTypeFilter] = useState<TournamentTypeFilter>("all");
  const [outcomeFilter, setOutcomeFilter] = useState<OutcomeFilter>("all");
  const [marketTab, setMarketTab] = useState<MarketTab>("match_winner");
  const [page, setPage] = useState(1);
  const [daysBack, setDaysBack] = useState(1);
  const [loading, setLoading] = useState(true);
  const [importingFixtures, setImportingFixtures] = useState(false);
  const [actionMessage, setActionMessage] = useState<string | null>(null);
  const [playerSearch, setPlayerSearch] = useState("");
  const [playerQuery, setPlayerQuery] = useState("");
  const [minEdgePercent, setMinEdgePercent] = useState(2);
  const [error, setError] = useState<string | null>(null);
  const [lastReloadToken, setLastReloadToken] = useState<string | null>(null);
  const [catalogLoaded, setCatalogLoaded] = useState(false);

  const totalPages = Math.max(1, Math.ceil(totalFixtures / PAGE_SIZE));
  const showResultDots = statusFilter === "played" || statusFilter === "all";

  useEffect(() => {
    async function loadCatalog() {
      try {
        const catalog = await apiClient.getModelsVersionsResults();
        setAvailableVersions(catalog.versions);
        if (catalog.versions.length > 0) {
          setActiveVersion(resolvePreferredModelVersion(catalog.versions));
        }
      } catch {
        setAvailableVersions([]);
      } finally {
        setCatalogLoaded(true);
      }
    }
    void loadCatalog();
  }, [lastCompletedAt]);

  useEffect(() => {
    setPage(1);
  }, [statusFilter, outcomeFilter, playerQuery, activeVersion, marketTab, tournamentTypeFilter]);

  const activeModels = useMemo(
    () =>
      availableVersions.find((entry) => entry.version === activeVersion)?.models.map((m) => m.model) ??
      [],
    [availableVersions, activeVersion]
  );

  const loadPageData = useCallback(async () => {
    const offset = (page - 1) * PAGE_SIZE;
    const trimmedPlayer = playerQuery.trim();
    const models = activeModels.length ? activeModels : ["logistic_regression"];
    const eventType = tournamentTypeFilter === "all" ? undefined : tournamentTypeFilter;

    const fixtureResponses = await Promise.all(
      models.map((modelName) =>
        apiClient.getUpcomingPredictions({
          model_version: activeVersion,
          model_name: modelName,
          status: statusFilter,
          outcome:
            statusFilter === "played" && marketTab === "match_winner"
              ? outcomeFilter
              : undefined,
          limit: PAGE_SIZE,
          offset,
          player: trimmedPlayer || undefined,
          event_type: eventType
        })
      )
    );

    // Fetch odds/void once; PLAY/BORDERLINE/NO BET is reclassified client-side from minEdgePercent.
    const valueResponses = await Promise.all(
      models.map((modelName) =>
        apiClient.getSingleMatchValueAnalysis({
          model_version: activeVersion,
          model_name: modelName,
          status: statusFilter,
          outcome:
            statusFilter === "played" && marketTab === "match_winner"
              ? outcomeFilter
              : undefined,
          limit: 200,
          offset: 0,
          player: trimmedPlayer || undefined,
          event_type: eventType,
          min_edge_percent: 0
        })
      )
    );

    const statusData = await apiClient.getImportStatus();
    const base = fixtureResponses[0];
    const merged: MergedFixtureRow[] = (base?.items ?? []).map((fixture) => {
      const predictionsByModel: Record<string, MatchPrediction | null> = {};
      models.forEach((modelName, index) => {
        const match = fixtureResponses[index]?.items.find((item) => item.event_key === fixture.event_key);
        predictionsByModel[modelName] = match?.prediction ?? null;
      });
      return { ...fixture, predictionsByModel };
    });

    const values: Record<string, SingleMatchValueResponse> = {};
    models.forEach((modelName, index) => {
      values[modelName] = valueResponses[index];
    });

    setFixtures(merged);
    setModelNames(models);
    setTotalFixtures(base?.total ?? 0);
    setSingleValueByModel(values);
    setImportStatus(statusData);
  }, [
    statusFilter,
    outcomeFilter,
    page,
    playerQuery,
    activeVersion,
    activeModels,
    marketTab,
    tournamentTypeFilter
  ]);

  const decisionCounts = useMemo(() => {
    const counts = { PLAY: 0, BORDERLINE: 0, "NO BET": 0, missing: 0 };
    for (const fixture of fixtures) {
      let decision: SingleMatchValueDecision | null = null;
      if (marketTab === "match_winner") {
        const primaryModel = modelNames[0];
        const analysis = primaryModel ? singleValueByModel[primaryModel] : undefined;
        const prediction = primaryModel ? fixture.predictionsByModel[primaryModel] : null;
        decision = resolveValueItem(
          analysis,
          fixture.event_key,
          minEdgePercent,
          prediction
        )?.decision ?? null;
      } else {
        const items = (fixture.extra_markets ?? []).filter((entry) => entry.market === marketTab);
        if (items.length === 0) {
          counts.missing += 1;
          continue;
        }
        for (const item of items) {
          const itemDecision = resolveExtraMarketValue(item, minEdgePercent).decision;
          if (itemDecision) {
            counts[itemDecision] += 1;
          } else {
            counts.missing += 1;
          }
        }
        continue;
      }
      if (!decision) {
        counts.missing += 1;
        continue;
      }
      counts[decision] += 1;
    }
    return counts;
  }, [fixtures, singleValueByModel, modelNames, minEdgePercent, marketTab]);

  useEffect(() => {
    if (!catalogLoaded) {
      return;
    }
    async function load() {
      try {
        setLoading(true);
        await loadPageData();
        setError(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Errore inatteso.");
      } finally {
        setLoading(false);
      }
    }
    void load();
  }, [catalogLoaded, loadPageData]);

  useEffect(() => {
    if (!lastCompletedAt || lastCompletedAt === lastReloadToken) {
      return;
    }
    setLastReloadToken(lastCompletedAt);
    void loadPageData();
    setActionMessage("Dati aggiornati dall'ultima run globale.");
  }, [lastCompletedAt, lastReloadToken, loadPageData]);

  useEffect(() => {
    if (!catalogLoaded) return;
    const timer = window.setInterval(() => {
      void loadPageData().catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Aggiornamento live non riuscito.");
      });
    }, LIVE_UI_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [catalogLoaded, loadPageData, statusFilter]);

  async function handleImportFixtures() {
    try {
      setImportingFixtures(true);
      setActionMessage(null);
      await apiClient.importPlayedFixtures(daysBack);
      const status = await apiClient.getImportStatus();
      setImportStatus(status);
      if (statusFilter !== "upcoming") {
        setPage(1);
        await loadPageData();
      }
      setActionMessage(`Import disputate completato (${daysBack} giorni indietro).`);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Errore durante l'import fixtures.");
    } finally {
      setImportingFixtures(false);
    }
  }

  if (loading) {
    return <LoadingState title="Caricamento partite..." />;
  }

  if (error && fixtures.length === 0 && !importStatus) {
    return <ErrorState title="Partite non disponibili" message={error} />;
  }

  const calendarCoverageNote =
    importStatus?.next_fixtures_max_date &&
    importStatus.next_fixtures_window_until &&
    importStatus.next_fixtures_max_date < importStatus.next_fixtures_window_until
      ? `Calendario coperto fino al ${formatDate(importStatus.next_fixtures_max_date)} (previsto fino al ${formatDate(importStatus.next_fixtures_window_until)}). Usa Aggiorna tutto nella sidebar.`
      : importStatus?.next_fixtures_window_until
        ? `Finestra da giocare: oggi → ${formatDate(importStatus.next_fixtures_window_until)} (${importStatus.next_fixtures_window_days} giorni).`
        : null;
  const livePanelItems = fixtures.filter(isLiveMatch).map((fixture) => ({
    eventKey: fixture.event_key,
    player1: fixture.event_first_player,
    player2: fixture.event_second_player,
    tournament: fixture.tournament_name,
    score: formatLiveScore(fixture.live_score),
    status: fixture.event_status,
    detail: fixture.match_lifecycle_label
  }));

  return (
    <section className="page">
      <header className="page-header">
        <div>
          <h2>Partite</h2>
          <p>
            Calendario e previsioni salvate per tutte le versioni e i modelli disponibili.
            L&apos;aggiornamento globale e nella sidebar.
          </p>
        </div>
        <div className="page-header-actions">
          <label className="min-edge-field">
            <span>Margine sicurezza</span>
            <input
              type="number"
              min={0}
              max={100}
              step={0.5}
              value={minEdgePercent}
              onChange={(event) => {
                const raw = event.target.value;
                const next = Number(raw) || 0;
                setMinEdgePercent(next);
              }}
              disabled={globalUpdating || importingFixtures}
            />
            <small>% sopra quota void (default 2). A 0% solo BORDERLINE → PLAY.</small>
            <small>
              {marketTab !== "match_winner"
                ? `Pagina: PLAY ${decisionCounts.PLAY} · BORDERLINE ${decisionCounts.BORDERLINE} · NO BET ${decisionCounts["NO BET"]} · senza quota ${decisionCounts.missing}`
                : `Pagina: PLAY ${decisionCounts.PLAY} · BORDERLINE ${decisionCounts.BORDERLINE} · NO BET ${decisionCounts["NO BET"]}`}
            </small>
          </label>
          {globalStatus ? (
            <div className="header-actions">
              <span className="pill">{globalStatus.current_phase ?? globalStatus.status}</span>
              {globalUpdating ? <span className="pill">Run in corso</span> : null}
            </div>
          ) : null}
        </div>
      </header>

      {availableVersions.length > 1 ? (
        <div className="tab-list" aria-label="Versioni modello">
          {availableVersions.map((entry) => (
            <button
              key={entry.version}
              type="button"
              className={activeVersion === entry.version ? "active" : undefined}
              onClick={() => {
                const next = entry.version as MLModelVersion;
                writeStoredModelVersion(next);
                setActiveVersion(next);
              }}
            >
              {modelVersionLabel(entry.version)}
            </button>
          ))}
        </div>
      ) : null}

      <LiveMatchesPanel items={livePanelItems} />

      <article className="panel">
        <div className="panel-header">
          <h3>Stato import</h3>
        </div>
        <div className="import-status-grid">
          <div>
            <span className="import-status-label">Copertura calendario (da giocare)</span>
            <strong>
              {importStatus?.next_fixtures_max_date
                ? formatDate(importStatus.next_fixtures_max_date)
                : "-"}
            </strong>
            <small>
              {importStatus?.next_fixtures_window_until
                ? `Previsto fino al ${formatDate(importStatus.next_fixtures_window_until)}`
                : "Non disponibile"}
            </small>
          </div>
          <div>
            <span className="import-status-label">Ultimo aggiornamento calendario</span>
            <strong>{formatDateTime(importStatus?.next_fixtures_last_imported_at)}</strong>
            <small>
              {importStatus?.next_fixtures_imported_today
                ? "Gia aggiornato oggi"
                : "Non ancora aggiornato oggi"}
            </small>
          </div>
          <div>
            <span className="import-status-label">Ultima giornata disputata importata</span>
            <strong>{formatDate(importStatus?.fixtures_last_match_date ?? null)}</strong>
            <small>
              Import eseguito il {formatDateTime(importStatus?.fixtures_last_imported_at)}
            </small>
          </div>
        </div>

        <div className="import-actions">
          <label className="import-days-field">
            <span>Giorni indietro (fixtures disputate)</span>
            <select
              value={daysBack}
              onChange={(event) => setDaysBack(Number(event.target.value))}
              disabled={importingFixtures || globalUpdating}
            >
              {[0, 1, 2, 3, 5, 7, 14, 30].map((value) => (
                <option key={value} value={value}>
                  {value === 0 ? "Solo oggi" : `${value} giorni`}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="action-button"
            onClick={() => void handleImportFixtures()}
            disabled={importingFixtures || globalUpdating}
          >
            {importingFixtures ? "Import in corso..." : "Importa disputate"}
          </button>
        </div>

        {actionMessage ? <p className="note action-note">{actionMessage}</p> : null}
        {error ? <p className="note action-error">{error}</p> : null}
      </article>

      <article className="panel">
        <div className="panel-header">
          <h3>Calendario</h3>
          <span className="pill pill-ok">
            {totalFixtures === 0
              ? "0 match"
              : `${fixtures.length} di ${totalFixtures} match`}
          </span>
        </div>

        <div className="tab-list" aria-label="Filtro stato partite">
          {statusTabs.map((tab) => (
            <button
              key={tab.value}
              type="button"
              className={statusFilter === tab.value ? "active" : undefined}
              onClick={() => setStatusFilter(tab.value)}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div className="tab-list tournament-type-tabs" aria-label="Filtro tipo torneo">
          {tournamentTypeTabs.map((tab) => (
            <button
              key={tab.value}
              type="button"
              className={tournamentTypeFilter === tab.value ? "active" : undefined}
              onClick={() => setTournamentTypeFilter(tab.value)}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {statusFilter === "played" && marketTab === "match_winner" ? (
          <div className="tab-list outcome-tabs" aria-label="Filtro esito previsione">
            {outcomeTabs.map((tab) => (
              <button
                key={tab.value}
                type="button"
                className={outcomeFilter === tab.value ? "active" : undefined}
                onClick={() => setOutcomeFilter(tab.value)}
              >
                {tab.value === "won" ? (
                  <>
                    <span className="result-dot win" aria-hidden="true" /> {tab.label}
                  </>
                ) : tab.value === "lost" ? (
                  <>
                    <span className="result-dot loss" aria-hidden="true" /> {tab.label}
                  </>
                ) : (
                  tab.label
                )}
              </button>
            ))}
          </div>
        ) : null}

        <div className="tab-list" aria-label="Filtro mercato">
          {marketTabs.map((tab) => (
            <button
              key={tab.value}
              type="button"
              className={marketTab === tab.value ? "active" : undefined}
              onClick={() => {
                setMarketTab(tab.value);
                if (tab.value !== "match_winner") {
                  setOutcomeFilter("all");
                }
              }}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {marketTab === "first_set_winner" ? (
          <p className="note">
            Vincitore 1° set: quota media bookmaker sul mercato Home/Away (1st Set). Edge/ROI/Valore
            calcolati come per il vincitore partita (stesso margine di sicurezza in alto).
            Senza quella quota la selezione resta visibile solo come probabilità (nessun PLAY).
          </p>
        ) : null}
        {["first_set_games", "number_of_sets", "handicap_games", "tiebreak_in_match"].includes(marketTab) ? (
          <p className="note">
            {extraMarketLabel(marketTab)}: una riga per ogni linea prevista dal modello. Quota, Edge e Valore
            compaiono solo quando il bookmaker quota quella linea esatta; altrimenti resta la probabilità.
          </p>
        ) : null}
        {marketTab === "over_under_games" ? (
          <p className="note">
            Over/Under Games: linee 20.5, 21.5 e 22.5 (una riga ciascuna), quota media bookmaker sulla selezione scelta. Edge/ROI/
            Valore calcolati come per il vincitore partita (stesso margine di sicurezza impostato
            in alto).
          </p>
        ) : null}

        {calendarCoverageNote && statusFilter !== "played" ? (
          <p className="note">{calendarCoverageNote}</p>
        ) : null}

        {statusFilter === "played" ? (
          <p className="note">
            Mostra tutte le partite concluse negli ultimi 30 giorni, anche senza previsione.
            Le partite appena terminate compaiono automaticamente dopo il polling live.
          </p>
        ) : null}

        <div className="player-search-row">
          <label htmlFor="player-search">Cerca giocatore</label>
          <div className="player-search-controls">
            <input
              id="player-search"
              type="search"
              placeholder="Es. Sinner, Alcaraz..."
              value={playerSearch}
              onChange={(event) => setPlayerSearch(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  setPlayerQuery(playerSearch.trim());
                  setPage(1);
                }
              }}
            />
            <button
              type="button"
              className="action-button"
              onClick={() => {
                setPlayerQuery(playerSearch.trim());
                setPage(1);
              }}
            >
              Cerca
            </button>
            {playerQuery ? (
              <button
                type="button"
                className="pill"
                onClick={() => {
                  setPlayerSearch("");
                  setPlayerQuery("");
                  setPage(1);
                }}
              >
                Cancella
              </button>
            ) : null}
          </div>
        </div>

        {showResultDots && marketTab === "match_winner" ? (
          <p className="note result-legend">
            <span className="result-dot win" aria-hidden="true" /> Previsione corretta
            <span className="result-dot loss" aria-hidden="true" /> Previsione errata
          </p>
        ) : null}

        <p className="note">
          {marketTab === "match_winner" ? (
            <>
              Per ogni modello: quota void e stato PLAY / BORDERLINE / NO BET in base al margine di
              sicurezza impostato in alto nella pagina.
            </>
          ) : (
            <>
              Mercato: {extraMarketLabel(marketTab)}. Stessa logica PLAY / BORDERLINE / NO BET del
              vincitore partita, quando la quota è disponibile. Le righe «indicativo» vengono da un modello
              che sul test non batte il bookmaker: restano visibili ma non entrano nelle giocate ufficiali.
            </>
          )}
          {statusFilter === "played" && marketTab === "match_winner"
            ? " In Giocate compaiono prima le partite con pronostico salvato; senza previsione restano vuote (usa Aggiorna tutto prima che finiscano)."
            : null}
        </p>

        {fixtures.length === 0 ? (
          <EmptyState
            title="Nessuna partita"
            message={
              tournamentTypeFilter === "all"
                ? "Usa Aggiorna per importare il calendario e generare le previsioni."
                : "Nessuna partita di questo tipo nel periodo selezionato."
            }
          />
        ) : (
          <>
            <PaginationControls
              page={page}
              totalPages={totalPages}
              onPrevious={() => setPage((current) => Math.max(1, current - 1))}
              onNext={() => setPage((current) => Math.min(totalPages, current + 1))}
            />

            {marketTab === "match_winner" ? (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      {showResultDots ? <th /> : null}
                      <th>Data</th>
                      <th>Ora</th>
                      <th>Torneo</th>
                      <th>Surface</th>
                      <th>Match</th>
                      {modelNames.map((name) => (
                        <th key={name} colSpan={4}>
                          {modelLabel(name)}
                        </th>
                      ))}
                      <th>Stato</th>
                    </tr>
                    <tr>
                      <th colSpan={showResultDots ? 6 : 5} />
                      {modelNames.map((name) => (
                        <Fragment key={name}>
                          <th>Predetto</th>
                          <th>Conf.</th>
                          <th>Void</th>
                          <th>Valore</th>
                        </Fragment>
                      ))}
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {fixtures.map((fixture) => {
                      const dot = resultDot(fixture, showResultDots);
                      const hasAnyPrediction = Object.values(fixture.predictionsByModel).some(Boolean);
                      const live = isLiveMatch(fixture);
                      const completed =
                        Boolean(fixture.is_completed) || fixture.match_lifecycle_status === "completed";
                      return (
                        <tr key={fixture.event_key}>
                          {showResultDots ? (
                            <td className="result-dot-cell">
                              {dot ? (
                                <span
                                  className={`result-dot ${dot}`}
                                  title={dot === "win" ? "Previsione corretta" : "Previsione errata"}
                                />
                              ) : null}
                            </td>
                          ) : null}
                          <td>{formatDate(fixture.event_date)}</td>
                          <td>{formatTime(fixture.event_time)}</td>
                          <td>{fixture.tournament_name ?? "-"}</td>
                          <td>{fixture.surface ?? "-"}</td>
                          <td>
                            {fixture.event_first_player ?? "?"} vs{" "}
                            {fixture.event_second_player ?? "?"}
                            <MatchScoreSnapshot
                              live={live}
                              completed={completed}
                              score={fixture.live_score}
                              winnerLabel={
                                fixture.event_winner
                                  ? `Vincitore: ${winnerLabel(fixture, fixture.event_winner)}`
                                  : null
                              }
                            />
                          </td>
                          {modelNames.map((name) => {
                            const prediction = fixture.predictionsByModel[name];
                            const valueItem = resolveValueItem(
                              singleValueByModel[name],
                              fixture.event_key,
                              minEdgePercent,
                              prediction
                            );
                            return (
                              <Fragment key={`${fixture.event_key}-${name}`}>
                                <td>
                                  {winnerLabel(fixture, prediction?.predicted_winner)}
                                  {predictionOutcomeLabel(prediction) ? (
                                    <small
                                      className={`prediction-outcome ${prediction?.is_correct ? "won" : "lost"}`}
                                    >
                                      {predictionOutcomeLabel(prediction)}
                                    </small>
                                  ) : null}
                                </td>
                                <td>{formatProb(prediction?.confidence)}</td>
                                <td>{formatOdds(valueItem?.void_odds)}</td>
                                <td>
                                  {valueItem ? (
                                    <span
                                      className={`value-decision-badge ${decisionClass(valueItem.decision)}`}
                                    >
                                      {valueItem.decision}
                                    </span>
                                  ) : (
                                    "-"
                                  )}
                                </td>
                              </Fragment>
                            );
                          })}
                          <td>
                            {fixture.match_lifecycle_label
                              ? fixture.match_lifecycle_label
                              : fixture.is_completed
                                ? "Giocata"
                                : hasAnyPrediction
                                  ? "Da giocare"
                                  : "Da generare"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Data</th>
                      <th>Ora</th>
                      <th>Torneo</th>
                      <th>Surface</th>
                      <th>Match</th>
                      <th>Selezione</th>
                      <th>Probabilita</th>
                      <th>Quota</th>
                      <th>Void</th>
                      <th>Edge</th>
                      <th>ROI atteso</th>
                      <th>Valore</th>
                      <th>Stato</th>
                    </tr>
                  </thead>
                  <tbody>
                    {fixtures.flatMap((fixture) => {
                      const marketItems = (fixture.extra_markets ?? []).filter(
                        (entry) => entry.market === marketTab
                      );
                      const hasSelectedPrediction = marketItems.length > 0;
                      const live = isLiveMatch(fixture);
                      const completed =
                        Boolean(fixture.is_completed) || fixture.match_lifecycle_status === "completed";
                      const rowItems: Array<ExtraMarketPrediction | undefined> = hasSelectedPrediction
                        ? marketItems
                        : [undefined];
                      return rowItems.map((item, index) => {
                      const value = resolveExtraMarketValue(item, minEdgePercent);
                      return (
                        <tr key={`${fixture.event_key}-${index}`}>
                          <td>{formatDate(fixture.event_date)}</td>
                          <td>{formatTime(fixture.event_time)}</td>
                          <td>{fixture.tournament_name ?? "-"}</td>
                          <td>{fixture.surface ?? "-"}</td>
                          <td>
                            {fixture.event_first_player ?? "?"} vs{" "}
                            {fixture.event_second_player ?? "?"}
                            <MatchScoreSnapshot
                              live={live}
                              completed={completed}
                              score={fixture.live_score}
                              winnerLabel={
                                fixture.event_winner
                                  ? `Vincitore: ${winnerLabel(fixture, fixture.event_winner)}`
                                  : null
                              }
                            />
                          </td>
                          <td>
                            {item ? extraMarketSelectionLabel(fixture, item) : "-"}
                            {item?.model_name?.includes("indicativo") ? (
                              <small className="note"> · indicativo: non batte il bookmaker</small>
                            ) : null}
                          </td>
                          <td>{formatProb(item?.probability)}</td>
                          <td>{formatOdds(item?.odds)}</td>
                          <td>{formatOdds(value.void_odds)}</td>
                          <td>{item?.edge != null ? formatSignedPct(item.edge) : "—"}</td>
                          <td>
                            {value.expected_roi != null ? formatSignedPct(value.expected_roi * 100) : "—"}
                          </td>
                          <td>
                            {value.decision ? (
                              <span className={`value-decision-badge ${decisionClass(value.decision)}`}>
                                {value.decision}
                              </span>
                            ) : (
                              "—"
                            )}
                          </td>
                          <td>
                            {fixture.match_lifecycle_label
                              ? fixture.match_lifecycle_label
                              : fixture.is_completed
                                ? "Giocata"
                                : hasSelectedPrediction
                                  ? "Da giocare"
                                  : "Da generare"}
                          </td>
                        </tr>
                      );
                      });
                    })}
                  </tbody>
                </table>
              </div>
            )}

            <PaginationControls
              page={page}
              totalPages={totalPages}
              onPrevious={() => setPage((current) => Math.max(1, current - 1))}
              onNext={() => setPage((current) => Math.min(totalPages, current + 1))}
            />
          </>
        )}
      </article>
    </section>
  );
}
