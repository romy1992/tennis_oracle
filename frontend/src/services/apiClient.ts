import type {
  BettingSlipCalendarResponse,
  BettingSlipModelStatsParams,
  BettingSlipModelStatsResponse,
  BettingSlipStatsParams,
  BettingSlipStatsResponse,
  BettingSlipsDailyResponse,
  BettingSlipsQueryParams,
  BettingSlipsRefreshResponse,
  DailyPredictionStatsResponse,
  DailyStatsParams,
  FixturesWithPredictionsPage,
  GlobalUpdateReportRead,
  GlobalUpdateRunRead,
  ForceSlipsResponse,
  GlobalUpdateStartResponse,
  ImportFixturesResponse,
  ImportStatusResponse,
  MLModelVersion,
  ModelsVersionsResultsResponse,
  PredictionQueryParams,
  PredictionSummaryResponse,
  RefreshMatchesResponse,
  SingleMatchValueQueryParams,
  SingleMatchValueResponse,
  TelegramBotEventsParams,
  TelegramBotEventsResponse,
  TelegramBotStatsParams,
  TelegramBotStatsResponse,
  TelegramUser,
  TelegramUserInviteCreate,
  TelegramUserListResponse,
  TelegramUsersParams,
  TelegramFeedback,
  TelegramFeedbackListResponse,
  TelegramFeedbackParams,
  TelegramFeedbackStatusUpdate,
  PublishedPrediction,
  PublishedPredictionListResponse,
  PublishedPredictionVersionChainResponse,
  PublishedPredictionsParams,
  PublishedLiveStatsParams,
  PublishedLiveStatsSummary,
  LiveBetaDashboardParams,
  LiveBetaDashboardResponse,
  WeeklyBetaReport,
  WeeklyBetaReportGenerateRequest,
  WeeklyBetaReportGenerateResponse,
  WeeklyBetaReportListResponse,
  WalkForwardRun,
  WalkForwardRunListResponse,
  WalkForwardTriggerRequest,
  WalkForwardTriggerResponse,
  WalkForwardCancelResponse,
  CalibrationRun,
  CalibrationRunListResponse,
  CalibrationTriggerRequest,
  CalibrationTriggerResponse,
  CalibrationCancelResponse,
  ProbabilityBandAnalysis,
  ProbabilityBandAnalysisParams,
  SegmentRoiAnalysis,
  SegmentRoiAnalysisParams,
  SlipShapeTrial,
  PublicModelRegistryListResponse,
  PublicModelRegistryCandidateCreate,
  PublicModelRegistryActionResponse,
  PublicModelRegistryStatus,
  PaymentCheckoutRequest,
  PaymentCheckoutResponse,
  FeatureFlagListResponse,
  FeatureFlagRead,
  SubscriptionDashboardSummaryResponse,
  SubscriptionDashboardUserListResponse,
  SubscriptionDashboardEventListResponse,
  SubscriptionDashboardManualActionResponse,
  ApiTennisProviderSettings,
  ApiTennisConnectionTestResponse,
  ApiTennisKeyUpdateResponse,
  ScheduledJob,
  ScheduledJobListResponse,
  ScheduledJobUpdateRequest
} from "../types/api";
import { getStoredToken } from "../auth/session";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null) {
  unauthorizedHandler = handler;
}

function withQuery(
  path: string,
  params: Record<string, string | number | boolean | undefined> = {}
) {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined) {
      search.set(key, String(value));
    }
  });
  const query = search.toString();
  return `${path}${query ? `?${query}` : ""}`;
}

function authHeaders(extra?: HeadersInit): HeadersInit {
  const headers = new Headers(extra);
  const token = getStoredToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  return headers;
}

async function parseError(response: Response): Promise<ApiError> {
  let message = `HTTP ${response.status}`;
  try {
    const payload = (await response.json()) as { detail?: string | { msg?: string }[] };
    if (typeof payload.detail === "string") {
      message = payload.detail;
    } else if (Array.isArray(payload.detail) && payload.detail[0]?.msg) {
      message = payload.detail[0].msg;
    }
  } catch {
    // Keep the generic HTTP message when the backend does not return JSON.
  }
  if (response.status === 401 && unauthorizedHandler) {
    unauthorizedHandler();
  }
  return new ApiError(message, response.status);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers: authHeaders(init?.headers)
  });
  if (!response.ok) {
    throw await parseError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined
  });
}

async function patch<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: "PATCH",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined
  });
}

function parseContentDispositionFilename(value: string | null): string | null {
  if (!value) return null;
  const match = /filename="?([^";]+)"?/i.exec(value);
  if (!match) return null;
  return match[1] ?? null;
}

async function getFile(path: string): Promise<{ blob: Blob; filename: string | null }> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
    headers: authHeaders()
  });
  if (!response.ok) {
    throw await parseError(response);
  }
  const filename = parseContentDispositionFilename(response.headers.get("Content-Disposition"));
  return {
    blob: await response.blob(),
    filename
  };
}

export type LoginResponse = {
  access_token: string;
  token_type: string;
  expires_at: string;
};

export type AdminSessionResponse = {
  id: number;
  username: string;
  is_active: boolean;
  authenticated: boolean;
};

export const apiClient = {
  login: (username: string, password: string) =>
    request<LoginResponse>("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password })
    }),
  getSession: () => request<AdminSessionResponse>("/api/auth/me"),
  revealCredentials: () =>
    request<{ username: string; password: string | null }>("/api/auth/credentials/reveal"),
  updateCredentials: (payload: {
    current_password: string;
    new_username?: string;
    new_password?: string;
  }) =>
    request<LoginResponse>("/api/auth/credentials", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }),
  logout: () => post<{ ok: boolean; message: string }>("/api/auth/logout"),
  getApiTennisSettings: () =>
    request<ApiTennisProviderSettings>("/api/settings/providers/api-tennis"),
  testApiTennisConnection: (payload: { api_key?: string } = {}) =>
    post<ApiTennisConnectionTestResponse>(
      "/api/settings/providers/api-tennis/test",
      payload
    ),
  updateApiTennisKey: (payload: {
    api_key: string;
    admin_password: string;
    verify_before_save?: boolean;
  }) =>
    patch<ApiTennisKeyUpdateResponse>(
      "/api/settings/providers/api-tennis/key",
      payload
    ),
  getScheduledJobs: () =>
    request<ScheduledJobListResponse>("/api/settings/scheduled-jobs"),
  updateScheduledJob: (jobKey: string, payload: ScheduledJobUpdateRequest) =>
    patch<ScheduledJob>(
      `/api/settings/scheduled-jobs/${encodeURIComponent(jobKey)}`,
      payload
    ),
  runScheduledJob: (jobKey: string) =>
    post<ScheduledJob>(`/api/settings/scheduled-jobs/${encodeURIComponent(jobKey)}/run`),
  createPaymentCheckout: (payload: PaymentCheckoutRequest) =>
    post<PaymentCheckoutResponse>("/api/payments/checkout", payload),
  getSubscriptionsDashboardSummary: (params: { months?: number } = {}) =>
    request<SubscriptionDashboardSummaryResponse>(
      withQuery("/api/subscriptions/dashboard/summary", params)
    ),
  getSubscriptionsDashboardFeatureFlags: () =>
    request<FeatureFlagListResponse>("/api/subscriptions/dashboard/feature-flags"),
  updateSubscriptionsDashboardFeatureFlag: (
    featureKey: string,
    payload: { enabled: boolean }
  ) =>
    patch<FeatureFlagRead>(
      `/api/subscriptions/dashboard/feature-flags/${encodeURIComponent(featureKey)}`,
      payload
    ),
  getSubscriptionsDashboardUsers: (
    params: {
      q?: string;
      plan_code?: string;
      status?: string;
      payment_failed?: boolean;
      trialing_only?: boolean;
      expiring_within_days?: number;
      cancel_at_period_end?: boolean;
      limit?: number;
      offset?: number;
    } = {}
  ) =>
    request<SubscriptionDashboardUserListResponse>(
      withQuery("/api/subscriptions/dashboard/users", params)
    ),
  getSubscriptionsDashboardEvents: (
    params: {
      q?: string;
      source?: "payment" | "admin_action";
      event_type?: string;
      user_id?: number;
      subscription_id?: number;
      limit?: number;
      offset?: number;
    } = {}
  ) =>
    request<SubscriptionDashboardEventListResponse>(
      withQuery("/api/subscriptions/dashboard/events", params)
    ),
  suspendDashboardSubscription: (subscriptionId: number, reason?: string) =>
    post<SubscriptionDashboardManualActionResponse>(
      `/api/subscriptions/dashboard/subscriptions/${subscriptionId}/suspend`,
      { reason }
    ),
  resumeDashboardSubscription: (subscriptionId: number) =>
    post<SubscriptionDashboardManualActionResponse>(
      `/api/subscriptions/dashboard/subscriptions/${subscriptionId}/resume`,
      {}
    ),
  cancelDashboardSubscription: (
    subscriptionId: number,
    payload: { immediate?: boolean; reason?: string } = {}
  ) =>
    post<SubscriptionDashboardManualActionResponse>(
      `/api/subscriptions/dashboard/subscriptions/${subscriptionId}/cancel`,
      payload
    ),
  exportSubscriptionsDashboardCsv: (
    params: {
      q?: string;
      plan_code?: string;
      status?: string;
      payment_failed?: boolean;
      trialing_only?: boolean;
      expiring_within_days?: number;
      cancel_at_period_end?: boolean;
    } = {}
  ) => getFile(withQuery("/api/subscriptions/dashboard/export.csv", params)),
  getNextFixturesPredictions: (params: PredictionQueryParams = {}) =>
    request<FixturesWithPredictionsPage>(
      withQuery("/api/next-fixtures/predictions", params)
    ),
  getUpcomingPredictions: (params: PredictionQueryParams = {}) =>
    request<FixturesWithPredictionsPage>(
      withQuery("/api/next-fixtures/predictions", params)
    ),
  getDailyPredictionStats: (params: DailyStatsParams = {}) =>
    request<DailyPredictionStatsResponse>(
      withQuery("/api/predictions/stats/daily", params)
    ),
  getPredictionSummary: (params: { model_version?: MLModelVersion | string; model_name?: string } = {}) =>
    request<PredictionSummaryResponse>(
      withQuery("/api/predictions/stats/summary", params)
    ),
  getSingleMatchValueAnalysis: (params: SingleMatchValueQueryParams = {}) =>
    request<SingleMatchValueResponse>(
      withQuery("/api/single-match-value", params)
    ),
  getImportStatus: () => request<ImportStatusResponse>("/api/imports/status"),
  refreshMatches: (params: {
    model_version?: MLModelVersion;
    model_name?: string;
    force_next_import?: boolean;
  } = {}) =>
    post<RefreshMatchesResponse>(
      withQuery("/api/imports/refresh", params)
    ),
  importPlayedFixtures: (daysBack: number) =>
    post<ImportFixturesResponse>("/api/imports/fixtures", { days_back: daysBack }),
  getDailyBettingSlips: (params: BettingSlipsQueryParams = {}) =>
    request<BettingSlipsDailyResponse>(withQuery("/api/betting-slips/daily", params)),
  regenerateDailyBettingSlips: (params: BettingSlipsQueryParams = {}) =>
    post<BettingSlipsDailyResponse>(
      withQuery("/api/betting-slips/daily", { ...params, regenerate: true })
    ),
  refreshBettingSlips: (params: BettingSlipsQueryParams = {}) =>
    post<BettingSlipsRefreshResponse>(withQuery("/api/betting-slips/refresh", params)),
  getBettingSlipStats: (params: BettingSlipStatsParams = {}) =>
    request<BettingSlipStatsResponse>(withQuery("/api/betting-slips/stats", params)),
  getBettingSlipModelStats: (params: BettingSlipModelStatsParams = {}) =>
    request<BettingSlipModelStatsResponse>(
      withQuery("/api/betting-slips/stats/by-model", params)
    ),
  getBettingSlipCalendar: (params: { model_version?: MLModelVersion; model_name?: string } = {}) =>
    request<BettingSlipCalendarResponse>(withQuery("/api/betting-slips/calendar", params)),
  downloadBettingSlipImage: (params: BettingSlipsQueryParams & { slip_key: string }) =>
    getFile(withQuery("/api/betting-slips/daily/image.png", params)),
  downloadBettingSlipImagesZip: (params: BettingSlipsQueryParams = {}) =>
    getFile(withQuery("/api/betting-slips/daily/images.zip", params)),
  startGlobalUpdate: (
    params: {
      force?: boolean;
      force_outside_hours?: boolean;
      days_forward?: number;
      days_back_fixtures?: number;
      versions?: string[];
    } = {}
  ) => post<GlobalUpdateStartResponse>("/api/global-update", params),
  forceSlips: () => post<ForceSlipsResponse>("/api/global-update/force-slips", {}),
  getGlobalUpdateStatus: () => request<GlobalUpdateRunRead | null>("/api/global-update/status"),
  getGlobalUpdateLatest: () => request<GlobalUpdateRunRead | null>("/api/global-update/latest"),
  cancelGlobalUpdate: (runId: number) =>
    post<GlobalUpdateStartResponse>(`/api/global-update/${runId}/cancel`, {}),
  getGlobalUpdateRun: (runId: number) =>
    request<GlobalUpdateRunRead>(`/api/global-update/${runId}`),
  getGlobalUpdateReport: (runId: number) =>
    request<GlobalUpdateReportRead>(`/api/global-update/${runId}/report`),
  getModelsVersionsResults: (params: { date?: string } = {}) =>
    request<ModelsVersionsResultsResponse>(withQuery("/api/models-versions/results", params)),
  getTelegramBotStats: (params: TelegramBotStatsParams = {}) =>
    request<TelegramBotStatsResponse>(withQuery("/api/telegram/stats", params)),
  getTelegramBotEvents: (params: TelegramBotEventsParams = {}) =>
    request<TelegramBotEventsResponse>(withQuery("/api/telegram/events", params)),
  getTelegramUsers: (params: TelegramUsersParams = {}) =>
    request<TelegramUserListResponse>(withQuery("/api/telegram/users", params)),
  inviteTelegramUser: (payload: TelegramUserInviteCreate) =>
    post<TelegramUser>("/api/telegram/users", payload),
  activateTelegramUser: (telegramUserId: number) =>
    post<TelegramUser>(`/api/telegram/users/${telegramUserId}/activate`, {}),
  suspendTelegramUser: (telegramUserId: number) =>
    post<TelegramUser>(`/api/telegram/users/${telegramUserId}/suspend`, {}),
  blockTelegramUser: (telegramUserId: number) =>
    post<TelegramUser>(`/api/telegram/users/${telegramUserId}/block`, {}),
  getTelegramFeedback: (params: TelegramFeedbackParams = {}) =>
    request<TelegramFeedbackListResponse>(withQuery("/api/telegram/feedback", params)),
  updateTelegramFeedbackStatus: (
    feedbackId: number,
    payload: TelegramFeedbackStatusUpdate
  ) => patch<TelegramFeedback>(`/api/telegram/feedback/${feedbackId}`, payload),
  getPublishedPredictions: (params: PublishedPredictionsParams = {}) =>
    request<PublishedPredictionListResponse>(
      withQuery("/api/published-predictions", params)
    ),
  getPublishedPrediction: (id: number) =>
    request<PublishedPrediction>(`/api/published-predictions/${id}`),
  getPublishedPredictionVersions: (publicationId: string) =>
    request<PublishedPredictionVersionChainResponse>(
      `/api/published-predictions/by-publication/${publicationId}`
    ),
  getPublishedLiveStats: (params: PublishedLiveStatsParams = {}) =>
    request<PublishedLiveStatsSummary>(
      withQuery("/api/published-predictions/stats", params)
    ),
  getLiveBetaDashboard: (params: LiveBetaDashboardParams = {}) =>
    request<LiveBetaDashboardResponse>(
      withQuery("/api/live-beta-dashboard", {
        ...params,
        market: params.market ?? "match_winner",
        include_archived: params.include_archived ?? false,
        official_only: params.official_only ?? false
      })
    ),
  getWeeklyBetaReports: (params: { limit?: number; offset?: number } = {}) =>
    request<WeeklyBetaReportListResponse>(withQuery("/api/weekly-beta-reports", params)),
  getLatestWeeklyBetaReport: () =>
    request<WeeklyBetaReport>("/api/weekly-beta-reports/latest"),
  getWeeklyBetaReport: (reportId: number) =>
    request<WeeklyBetaReport>(`/api/weekly-beta-reports/${reportId}`),
  generateWeeklyBetaReport: (payload: WeeklyBetaReportGenerateRequest = {}) =>
    post<WeeklyBetaReportGenerateResponse>("/api/weekly-beta-reports/generate", payload),
  getWalkForwardRuns: (params: { limit?: number; offset?: number } = {}) =>
    request<WalkForwardRunListResponse>(withQuery("/api/walk-forward", params)),
  getLatestWalkForwardRun: () => request<WalkForwardRun>("/api/walk-forward/latest"),
  getWalkForwardRun: (runId: number) =>
    request<WalkForwardRun>(`/api/walk-forward/runs/${runId}`),
  startWalkForwardRun: (payload: WalkForwardTriggerRequest = {}) =>
    post<WalkForwardTriggerResponse>("/api/walk-forward/runs", payload),
  cancelWalkForwardRun: (runId: number) =>
    post<WalkForwardCancelResponse>(`/api/walk-forward/runs/${runId}/cancel`),
  getCalibrationRuns: (params: { limit?: number; offset?: number } = {}) =>
    request<CalibrationRunListResponse>(withQuery("/api/calibration", params)),
  getLatestCalibrationRun: () => request<CalibrationRun>("/api/calibration/latest"),
  getCalibrationRun: (runId: number) =>
    request<CalibrationRun>(`/api/calibration/runs/${runId}`),
  startCalibrationRun: (payload: CalibrationTriggerRequest = {}) =>
    post<CalibrationTriggerResponse>("/api/calibration/runs", payload),
  cancelCalibrationRun: (runId: number) =>
    post<CalibrationCancelResponse>(`/api/calibration/runs/${runId}/cancel`),
  getProbabilityBandAnalysis: (params: ProbabilityBandAnalysisParams) =>
    request<ProbabilityBandAnalysis>(withQuery("/api/probability-bands", params)),
  getSegmentRoiAnalysis: (params: SegmentRoiAnalysisParams) =>
    request<SegmentRoiAnalysis>(withQuery("/api/segment-roi", params)),
  getSlipShapeTrial: () => request<SlipShapeTrial>("/api/slip-shape-trial"),
  getPublicModelRegistry: (params: { status?: PublicModelRegistryStatus; limit?: number; offset?: number } = {}) =>
    request<PublicModelRegistryListResponse>(withQuery("/api/public-model-registry", params)),
  createPublicModelCandidate: (payload: PublicModelRegistryCandidateCreate) =>
    post<PublicModelRegistryListResponse["items"][number]>("/api/public-model-registry/candidates", payload),
  activatePublicModelEntry: (entryId: number, motivation: string) =>
    post<PublicModelRegistryActionResponse>(
      `/api/public-model-registry/entries/${entryId}/activate`,
      { motivation }
    ),
  rollbackPublicModel: (motivation: string) =>
    post<PublicModelRegistryActionResponse>("/api/public-model-registry/rollback", { motivation })
};
