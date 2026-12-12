import type {
  CompanyProfile,
  CompanyPeers,
  CompanySearchResult,
  Filing,
  AnalysisRequest,
  AnalysisResponse,
  AnalysisListResponse,
  AskResponse,
  AskScopeResponse,
  CompanyAskResponse,
  IndexStatus,
  FinancialsResponse,
  SectorCountsResponse,
  SimilarFilingsResponse,
  DriftResponse,
  EarningsSummary,
  InsiderActivity,
  PayVersusPerformance,
} from "./types";

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api";

const GET_TIMEOUT_MS = 30_000;

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** slowapi sends whole seconds; the header is also legal as an HTTP-date, which we ignore. */
function retryAfterSeconds(res: Response): number | null {
  const raw = res.headers.get("Retry-After");
  if (raw === null) return null;
  const seconds = Number(raw);
  return Number.isInteger(seconds) && seconds > 0 ? seconds : null;
}

/** One endpoint's own sentence for a status, checked before the shared defaults. */
type ErrorCopy = Partial<Record<number, string>>;

/** The daily cap answers with an hour; Gemini's per-minute limit with a minute. */
const DAILY_RETRY_AFTER = 3600;

/** Users never see raw backend errors — every status maps to friendly copy. */
function friendlyMessage(
  status: number,
  detail: string | null,
  retryAfter: number | null,
  copy?: ErrorCopy,
): string {
  const own = copy?.[status];
  if (own !== undefined) return own;
  switch (status) {
    case 404:
      return "That could not be found.";
    case 422:
      return detail ?? "The request was invalid — try a different filing.";
    case 429:
      return retryAfter === null
        ? "Rate limit reached — try again in a minute."
        : `Rate limit reached — try again in ${retryAfter}s.`;
    case 502:
      return "SEC EDGAR or the analysis service is having trouble — try again shortly.";
    case 503:
      return retryAfter !== null && retryAfter >= DAILY_RETRY_AFTER
        ? "Daily analysis capacity reached — try again tomorrow."
        : "Analysis service is at capacity — try again in a minute.";
    case 504:
      return "The answer took too long — try again.";
    default:
      return "Something went wrong — try again.";
  }
}

async function fetchJson<T>(
  url: string,
  init?: RequestInit,
  timeoutMs: number | null = GET_TIMEOUT_MS,
  copy?: ErrorCopy,
): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, {
      ...init,
      signal: timeoutMs === null ? undefined : AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    if (e instanceof DOMException && e.name === "TimeoutError") {
      throw new ApiError(0, "Request timed out — try again.");
    }
    throw new ApiError(
      0,
      "Could not reach the server — check your connection.",
    );
  }

  if (!res.ok) await throwApiError(res, copy);
  return res.json();
}

/** The single place a non-2xx becomes user-facing copy. Shared by the JSON and
 * streaming paths so the two mappings cannot drift apart. */
async function throwApiError(res: Response, copy?: ErrorCopy): Promise<never> {
  let detail: string | null = null;
  try {
    const body = await res.json();
    if (typeof body?.detail === "string") detail = body.detail;
  } catch {
    // non-JSON error body — fall through to the generic message
  }
  throw new ApiError(
    res.status,
    friendlyMessage(res.status, detail, retryAfterSeconds(res), copy),
  );
}

export async function searchCompanies(
  query: string,
): Promise<CompanySearchResult[]> {
  return fetchJson<CompanySearchResult[]>(
    `${API_URL}/companies/search?q=${encodeURIComponent(query)}`,
  );
}

/** Atom feed of a company's new filings (roadmap 14.1). Served by the API, not the site. */
export function companyFeedUrl(ticker: string): string {
  return `${API_URL}/feeds/${encodeURIComponent(ticker)}.atom`;
}

/** Atom feed across a watchlist. The API drops tickers it does not know. */
export function watchlistFeedUrl(tickers: string[]): string {
  return `${API_URL}/feeds/watchlist.atom?tickers=${tickers.map(encodeURIComponent).join(",")}`;
}

export async function getFilings(
  cik: string,
  formType = "10-K,10-Q",
  limit = 10,
): Promise<Filing[]> {
  return fetchJson<Filing[]>(
    `${API_URL}/filings/${cik}?form_type=${encodeURIComponent(formType)}&limit=${limit}`,
    undefined,
    GET_TIMEOUT_MS,
    { 404: "SEC has no filings for this company." },
  );
}

export async function createAnalysis(
  request: AnalysisRequest,
): Promise<AnalysisResponse> {
  // No timeout: analyzing a large filing legitimately runs 10–60s
  return fetchJson<AnalysisResponse>(
    `${API_URL}/analysis`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    null,
  );
}

/** Pipeline stages the backend streams, in the order it emits them
 * (`backend/app/routers/analysis_pipeline.py`). LoadingState renders its checklist from this. */
export const ANALYSIS_STAGES = [
  "cache_check",
  "fetching_filing",
  "extracting",
  "storing",
] as const;

export type AnalysisStage = (typeof ANALYSIS_STAGES)[number];

/** Anything that leaves the caller without a result *and* without a mapped backend
 * status: a dropped connection, or a stream that ended mid-pipeline. `useAnalyze`
 * keys its one non-streaming retry on this status. */
const TRANSPORT = 0;

const INTERRUPTED = "Analysis was interrupted — try again.";

/** Trusts the body as `fetchJson` trusts `res.json()`, and only rejects a frame that is not an
 * analysis at all: the caller navigates to `/analysis/{id}`. */
function isAnalysisResult(
  payload: Record<string, unknown>,
): payload is Record<string, unknown> & AnalysisResponse {
  return typeof payload.id === "number";
}

/** One SSE frame. Returns the analysis on `result`, null on anything the caller
 * should keep reading past, and throws on `error`. */
function readFrame(
  frame: string,
  onStage: (stage: AnalysisStage) => void,
): AnalysisResponse | null {
  let event = "";
  let data = "";
  for (const line of frame.split(/\r?\n/)) {
    // A leading colon opens an SSE comment, which is what the keepalives are.
    if (line.startsWith(":")) continue;
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data += line.slice(5).trim();
  }
  if (!data) return null;

  let payload: Record<string, unknown>;
  try {
    payload = JSON.parse(data);
  } catch {
    // A malformed frame is a broken server, not a message for the user — the
    // raw SyntaxError would otherwise reach the screen as the error copy.
    throw new ApiError(TRANSPORT, INTERRUPTED);
  }

  if (event === "stage") {
    onStage(payload.stage as AnalysisStage);
    return null;
  }
  if (event === "result") {
    if (!isAnalysisResult(payload)) throw new ApiError(TRANSPORT, INTERRUPTED);
    return payload;
  }
  if (event === "error") {
    const status =
      typeof payload.status === "number" ? payload.status : TRANSPORT;
    const detail = typeof payload.detail === "string" ? payload.detail : null;
    // A stream has no headers, so the backend puts Retry-After in the frame.
    // An older backend omits the key and gets the generic wait.
    const retryAfter = Number.isInteger(payload.retry_after)
      ? (payload.retry_after as number)
      : null;
    throw new ApiError(status, friendlyMessage(status, detail, retryAfter));
  }
  return null;
}

/** Same analysis as `createAnalysis`, with stage progress reported as it happens.
 * `EventSource` cannot POST, so this reads the SSE body off `fetch` itself. */
export async function createAnalysisStream(
  request: AnalysisRequest,
  onStage: (stage: AnalysisStage) => void,
): Promise<AnalysisResponse> {
  let res: Response;
  try {
    // No timeout, for the same reason createAnalysis has none.
    res = await fetch(`${API_URL}/analysis`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(request),
    });
  } catch {
    throw new ApiError(
      TRANSPORT,
      "Could not reach the server — check your connection.",
    );
  }

  // Rejections that land before the stream opens (429, 413) are still statuses.
  if (!res.ok) await throwApiError(res);
  if (!res.body) throw new ApiError(TRANSPORT, INTERRUPTED);

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // A frame ends at a blank line; whatever trails the last one is incomplete.
    const frames = buffer.split(/\r?\n\r?\n/);
    buffer = frames.pop() ?? "";
    for (const frame of frames) {
      const result = readFrame(frame, onStage);
      if (result) return result;
    }
  }

  // The backend always closes with `result` or `error`, so reaching here means
  // the connection dropped mid-pipeline.
  throw new ApiError(TRANSPORT, INTERRUPTED);
}

export async function getAnalysis(id: number): Promise<AnalysisResponse> {
  return fetchJson<AnalysisResponse>(
    `${API_URL}/analysis/${id}`,
    undefined,
    GET_TIMEOUT_MS,
    { 404: "That analysis could not be found." },
  );
}

export async function askFiling(
  id: number,
  question: string,
): Promise<AskResponse> {
  // No timeout: retrieval + generation is a two-call LLM round trip
  return fetchJson<AskResponse>(
    `${API_URL}/analysis/${id}/ask`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    },
    null,
    // 404 here means "this filing has no chunks", not "no such analysis" —
    // filings analyzed before Q&A shipped have none and can't get them.
    { 404: "Q&A isn't available for this filing." },
  );
}

/** Polled by the Ask card while a filing's background index fills in. */
export async function getIndexStatus(id: number): Promise<IndexStatus> {
  return fetchJson<IndexStatus>(`${API_URL}/analysis/${id}/index-status`);
}

/** Re-runs indexing for a filing whose index is missing or short, resuming from the
 * chunks already stored. Analyzing the filing again cannot do this — one analysis per
 * filing, ever, so the cached row comes back without the indexer ever running. */
export async function reindexFiling(id: number): Promise<IndexStatus> {
  return fetchJson<IndexStatus>(
    `${API_URL}/analysis/${id}/reindex`,
    { method: "POST" },
    null,
    // This endpoint's only 503 is the daily embedding budget, which resets on Google's
    // clock — the generic "try again in a minute" would send the user back 59 times.
    { 503: "Daily indexing budget spent — this filing can be indexed tomorrow." },
  );
}

/** Filings whose language sits nearest this one's (roadmap 9.1). Reads centroids derived from
 * the Q&A embedding corpus, so it costs no model call. */
export async function getSimilarFilings(
  id: number,
  limit = 5,
): Promise<SimilarFilingsResponse> {
  return fetchJson<SimilarFilingsResponse>(
    `${API_URL}/analysis/${id}/similar?limit=${limit}`,
  );
}

/** How much of this filing's text carries over from the prior same-form filing (roadmap 12.1).
 * Reads stored embeddings, so it costs no model call. */
export async function getDrift(id: number): Promise<DriftResponse> {
  return fetchJson<DriftResponse>(`${API_URL}/analysis/${id}/drift`);
}

export async function getFinancials(cik: string): Promise<FinancialsResponse> {
  return fetchJson<FinancialsResponse>(`${API_URL}/financials/${cik}`);
}

/** The indexed filings a cross-filing question would search (roadmap 13.2). Spends no quota. */
export async function getAskScope(cik: string): Promise<AskScopeResponse> {
  return fetchJson<AskScopeResponse>(`${API_URL}/companies/${cik}/ask-scope`);
}

export async function askCompany(
  cik: string,
  question: string,
): Promise<CompanyAskResponse> {
  // No timeout, as askFiling: retrieval + generation is a two-call LLM round trip
  return fetchJson<CompanyAskResponse>(
    `${API_URL}/companies/${cik}/ask`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    },
    null,
    // The scope said two filings, but one can lose its last chunk between the two requests.
    { 404: "Asking across filings needs at least two indexed filings." },
  );
}

export async function getCompanyProfile(cik: string): Promise<CompanyProfile> {
  return fetchJson<CompanyProfile>(`${API_URL}/companies/${cik}/profile`);
}

// EDGAR's peer feed answers a page in 0.7s or in 18s at random, so a cold scan of one
// industry measured 10-25s and the backend allows itself 30. The default 30s here would
// abort on the slow ones just as the server answered. Warm, this returns in milliseconds.
const PEERS_TIMEOUT_MS = 45_000;

export async function getPeers(cik: string): Promise<CompanyPeers> {
  return fetchJson<CompanyPeers>(
    `${API_URL}/companies/${cik}/peers`,
    undefined,
    PEERS_TIMEOUT_MS,
  );
}

// A cold call reads up to 21 EDGAR documents; warm, it returns from the backend's cache.
export async function getInsiders(cik: string): Promise<InsiderActivity> {
  return fetchJson<InsiderActivity>(`${API_URL}/companies/${cik}/insiders`);
}

// Two EDGAR requests cold (the feed and the proxy's XBRL instance); the backend caches a day.
export async function getPay(cik: string): Promise<PayVersusPerformance> {
  return fetchJson<PayVersusPerformance>(`${API_URL}/companies/${cik}/pay`);
}

/** Every stored earnings-release summary for a company (roadmap 15.3). Our own database, never EDGAR. */
export async function getEarningsSummaries(
  cik: string,
): Promise<EarningsSummary[]> {
  return fetchJson<EarningsSummary[]>(`${API_URL}/companies/${cik}/earnings`);
}

export async function summarizeEarnings(
  cik: string,
  accession: string,
): Promise<EarningsSummary> {
  // No timeout: one LLM call over the release, measured at 7–18s.
  return fetchJson<EarningsSummary>(
    `${API_URL}/companies/${cik}/earnings/${accession}`,
    { method: "POST" },
    null,
    // No exhibit 99.1, outside the newest ten 8-Ks, or an API older than the route.
    { 404: "This release can't be summarized." },
  );
}

export interface ListAnalysesOptions {
  limit?: number;
  offset?: number;
  ticker?: string;
  /** A company's history: one company can list under two tickers (GOOG, GOOGL). */
  cik?: string;
  sic?: string;
  ownerOrg?: string;
  q?: string;
}

/** One options object, never positional: six optional strings in a row is how a `sic`
 * lands in the `ticker` slot. */
export async function listAnalyses({
  limit = 20,
  offset = 0,
  ticker,
  cik,
  sic,
  ownerOrg,
  q,
}: ListAnalysesOptions = {}): Promise<AnalysisListResponse> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (ticker) params.set("ticker", ticker);
  if (cik) params.set("cik", cik);
  if (sic) params.set("sic", sic);
  if (ownerOrg) params.set("owner_org", ownerOrg);
  if (q) params.set("q", q);
  return fetchJson<AnalysisListResponse>(`${API_URL}/analysis?${params}`);
}

/** The whole corpus counted by SEC review office — a sub-kilobyte aggregate, not the rows.
 * Counting client-side would mean pulling every risk_factors array and summary in the
 * table (measured 117 KB against 67 analyses, uncompressed) to derive ten integers. */
export async function getSectorCounts(): Promise<SectorCountsResponse> {
  return fetchJson<SectorCountsResponse>(`${API_URL}/analysis/sectors`);
}
