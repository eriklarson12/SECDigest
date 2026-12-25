export interface CompanySearchResult {
  cik: string;
  ticker: string;
  name: string;
}

export interface Filing {
  accession_number: string;
  form_type: string;
  filing_date: string;
  primary_document: string;
  primary_doc_description: string | null;
  /** 8-K item codes ("2.02", "9.01"), ascending. Empty for every other form. */
  items: string[];
}

export interface AnalysisRequest {
  accession_number: string;
  cik: string;
  ticker: string;
  company_name: string;
  form_type: string;
  filing_date: string | null;
  primary_document: string;
}

export interface AnalysisResponse {
  id: number;
  accession_number: string;
  cik: string;
  ticker: string;
  company_name: string;
  form_type: string;
  filing_date: string | null;
  revenue_current: number | null;
  revenue_yoy_change_pct: number | null;
  net_income_current: number | null;
  net_income_yoy_change_pct: number | null;
  risk_factors: string[];
  management_guidance: string | null;
  summary: string | null;
  /** Chunks the filing splits into, persisted so coverage survives a dyno restart. Null for
   * rows analyzed before it was recorded. Nothing renders it: Q&A coverage comes from
   * /index-status, which compares this against what actually landed. */
  chunks_expected: number | null;
  // SEC classification, stamped at analysis time. Null for rows analyzed before it was
  // recorded and for filers EDGAR never classified. `owner_org` is carried but not yet
  // rendered — roadmap 8.5 groups the corpus by it.
  sic: string | null;
  sic_description: string | null;
  owner_org: string | null;
  /** Going-concern and material-weakness flags read from the filing text (roadmap 12.4).
   * Optional so an older backend still type-checks; render through `lib/redflags.ts`. */
  flags?: RedFlag[];
  /** Revenue by segment and geography from the filing's inline XBRL (roadmap 12.8). Null when
   * never computed; optional so an older backend still type-checks. Render through `lib/segments.ts`. */
  segments?: SegmentRevenue | null;
  /** The Gemini model that wrote the analysis, the quota fallback included. Null for rows
   * analyzed before it was recorded. Nothing renders it. */
  model: string | null;
  created_at: string;
}

export interface SegmentRow {
  member: string;
  label: string;
  value: number;
}

/** One axis of revenue. `rows` plus `reconciling` sum to `total` within 1%: the backend never
 * sends a split that does not. */
export interface RevenueSplit {
  concept: string;
  total: number;
  rows: SegmentRow[];
  reconciling: SegmentRow[];
}

/** Both splits null means the filing was read and reports neither (a single-segment filer). */
export interface SegmentRevenue {
  period_start: string | null;
  period_end: string | null;
  segments: RevenueSplit | null;
  geography: RevenueSplit | null;
}

/** A condition the filing's own text states. Event flags (8-K 4.01/4.02, NT filings) are not
 * on the wire: `lib/redflags.ts` reads them from the filings feed. */
export interface RedFlag {
  kind: "going_concern" | "material_weakness";
  filed_date: string | null;
  accession_number: string;
  form_type: string;
  excerpt: string | null;
}

/** GET /api/analysis/sectors — the whole corpus counted by SEC review office (roadmap 8.5).
 * `owner_org` is EDGAR's raw value ("06 Technology"); null is the unclassified bucket.
 * The display label and the ordering are `formatSector`/`compareSectors`, not the wire. */
export interface SectorCount {
  owner_org: string | null;
  count: number;
}

export interface SectorCountsResponse {
  sectors: SectorCount[];
}

export interface CompanyProfile {
  cik: string;
  sic: string | null;
  sic_description: string | null;
  owner_org: string | null;
}

/** GET /api/companies/{cik}/peers — companies filed under the same SEC industry code.
 * `peers` leads with the requested company, which the backend guarantees: the feed it
 * scans is alphabetical and depth-capped, so a late-alphabet filer is missing from it. */
export interface CompanyPeers {
  cik: string;
  sic: string | null;
  sic_description: string | null;
  peers: CompanySearchResult[];
}

/** One open-market trade from a Form 4 (roadmap 12.5). P is a purchase, S a sale; grants,
 * exercises and tax withholding are never on the wire. */
export interface InsiderTransaction {
  accession_number: string;
  filing_date: string;
  transaction_date: string | null;
  owner_name: string;
  role: string;
  code: "P" | "S";
  shares: number;
  price: number | null;
  value: number | null;
  /** Filed as executed under a Rule 10b5-1 plan, so scheduled in advance. */
  planned: boolean;
}

/** GET /api/companies/{cik}/insiders — open-market trades in Form 4s filed within
 * `window_days`, newest first. Render through `lib/insiders.ts`. */
export interface InsiderActivity {
  cik: string;
  window_days: number;
  filings_scanned: number;
  filings_failed: number;
  filings_without_trades: number;
  /** The scan hit its cap with every filing inside the window; older ones may be missing. */
  truncated: boolean;
  net_shares: number;
  /** Priced rows only; `unpriced_count` says how many it left out. */
  net_value: number;
  unpriced_count: number;
  transactions: InsiderTransaction[];
}

/** One principal executive officer's pay for one fiscal year (roadmap 15.1). */
export interface PayExecutive {
  /** Null when the filer tagged no name: the rule requires one only for a year with several PEOs. */
  name: string | null;
  /** The Summary Compensation Table total. */
  total_comp: number | null;
  /** Equity awards marked to fair value, so it can be negative. */
  comp_actually_paid: number | null;
}

/** One fiscal year of the proxy's pay-versus-performance table. Net income is not here: the
 * proxy's is tagged at the wrong scale by some filers, so it is joined from `/financials`. */
export interface PayYear {
  /** Matches `AnnualFinancials.period_end`. */
  period_end: string;
  executives: PayExecutive[];
  /** The value of $100 invested at the start of the window. */
  tsr: number | null;
  peer_tsr: number | null;
  measure_value: number | null;
  /** "USD", "USD/share" or "pure", as the filer tagged it. */
  measure_unit: string | null;
}

/** GET /companies/{cik}/pay. Empty `years` means the newest proxy has no tagged table; a null
 * accession means the company has filed no proxy. */
export interface PayVersusPerformance {
  cik: string;
  accession_number: string | null;
  filing_date: string | null;
  measure_name: string | null;
  /** Newest first. */
  years: PayYear[];
}

/** One stated figure from an earnings release. `quote` occurs in the release text and contains
 * the value's number; a figure failing either never reaches the client. */
export interface EarningsFigure {
  label: string;
  value: string;
  period: string;
  quote: string;
  is_guidance: boolean;
}

/** A stored summary of an 8-K item 2.02 earnings release (GET /companies/{cik}/earnings,
 * POST /companies/{cik}/earnings/{accession}). `accession_number` is dashless; `document` is the
 * EX-99.1 file it was read from. */
export interface EarningsSummary {
  accession_number: string;
  cik: string;
  document: string;
  summary: string;
  figures: EarningsFigure[];
  model: string;
  created_at: string;
}

/** One filing excerpt an answer was drawn from (POST /analysis/{id}/ask). */
export interface AskSource {
  chunk_index: number;
  excerpt: string;
}

export interface AskResponse {
  answer: string;
  sources: AskSource[];
  /** Filing's own scale declaration (e.g. "Amounts in millions..."). Retrieval rarely
   * surfaces it, so without this caption "$11,133" reads a million times too small. Null if undeclared. */
  unit_scale: string | null;
}

/** Q&A coverage for one filing (GET /analysis/{id}/index-status). Indexing runs in the
 * background, so coverage is time-varying — unanswerable seconds after analysis, answerable minutes later. */
export interface IndexStatus {
  /** "partial" means some chunks landed and some didn't — answerable, but from an
   * incomplete filing. It reads as "complete" to a user unless the card says otherwise. */
  state: "indexing" | "complete" | "partial" | "unavailable";
  chunks_indexed: number;
  chunks_total: number;
}

/** One filing a company-level question would search (GET /companies/{cik}/ask-scope). */
export interface AskScopeFiling {
  analysis_id: number;
  accession_number: string;
  form_type: string;
  filing_date: string | null;
}

/** Newest first. `eligible` is false below two filings: one filing is the per-filing ask's job. */
export interface AskScopeResponse {
  filings: AskScopeFiling[];
  eligible: boolean;
}

/** One excerpt a cross-filing answer drew on, labelled with its filing (POST /companies/{cik}/ask). */
export interface CompanyAskSource {
  analysis_id: number;
  accession_number: string;
  form_type: string;
  filing_date: string | null;
  chunk_index: number;
  excerpt: string;
  /** This filing's own scale declaration; two years of 10-Ks need not share one. */
  unit_scale: string | null;
}

export interface CompanyAskResponse {
  answer: string;
  /** In excerpt order: the answer's "(excerpt N)" is sources[N - 1]. */
  sources: CompanyAskSource[];
}

/** One language peer (GET /analysis/{id}/similar). `similarity` is cosine distance on the
 * filings' chunk-embedding centroids: comparable between rows, but not a percentage. Across
 * this corpus it spans roughly 0.80 to 0.99, so the ordering is the signal and the value is
 * not rendered. */
export interface SimilarFiling {
  analysis_id: number;
  accession_number: string;
  ticker: string;
  company_name: string;
  form_type: string;
  filing_date: string | null;
  sic: string | null;
  sic_description: string | null;
  similarity: number;
}

/** Peers come from the analyzed corpus, never EDGAR at large, so `pool` is what any honest
 * caption has to name. It counts distinct companies, matching the backend's one-row-per-company
 * rule. `available` is false when the *subject* has no centroid — never indexed, or indexed
 * short — which an empty `peers` list cannot tell apart from "nothing sits near this filing". */
export interface SimilarFilingsResponse {
  peers: SimilarFiling[];
  pool: number;
  available: boolean;
}

export interface NovelPassage {
  chunk_index: number;
  /** Whole sentences of changed wording. */
  excerpt: string;
  /** The prior filing's closest wording; null when nothing there is close. Optional for a
   * backend that predates it. */
  prior_excerpt?: string | null;
}

/** Language drift against the prior same-form filing (GET /analysis/{id}/drift, roadmap 12.1).
 * `carried_over` is the figure to show. `mean_similarity` is not: cosine sits near 0.96 for any
 * same-company pair, so it reads as "unchanged" for every filing. */
export interface DriftResponse {
  state: "ok" | "no_prior" | "not_indexed";
  prior_analysis_id: number | null;
  prior_form_type: string | null;
  prior_filing_date: string | null;
  carried_over: number | null;
  mean_similarity: number | null;
  novel_passages: NovelPassage[];
}

export interface AnalysisListResponse {
  analyses: AnalysisResponse[];
  total: number;
}

/** Exact as-reported annual figures from SEC XBRL (GET /financials/{cik}). */
export interface AnnualFinancials {
  fiscal_year: number;
  /** End date of the year's income-statement fact; matches a 10-K to its row (roadmap 12.2).
   * Null on a backend that predates it. */
  period_end?: string | null;
  revenue: number | null;
  net_income: number | null;
  eps_diluted: number | null;
  operating_cash_flow: number | null;
  /** Balance-sheet figures — instant XBRL facts, measured at fiscal-year end. */
  cash: number | null;
  total_assets: number | null;
  stockholders_equity: number | null;
  /** Ratio inputs (roadmap 12.6), null on a backend that predates them. Capex is a positive
   * payment; liabilities fall back to total liabilities and equity minus equity when untagged. */
  capex?: number | null;
  gross_profit?: number | null;
  operating_income?: number | null;
  liabilities?: number | null;
  current_assets?: number | null;
  current_liabilities?: number | null;
}

/** Quarterly XBRL figures, labelled by period end date (fiscal quarters vary). */
export interface QuarterlyFinancials {
  period_end: string;
  revenue: number | null;
  net_income: number | null;
}

/** A fiscal period this company has reported more than once, at materially different values
 * (roadmap 9.3). "Revised" is the only available word: the payload cannot tell an error
 * correction from a reclassification or a standard adoption. */
export interface Revision {
  fiscal_year: number;
  /** "revenue" | "net_income" | "operating_cash_flow" — labelled by `lib/revisions.ts`. */
  metric: string;
  /** The us-gaap tag the figures were diffed on. */
  concept: string;
  first_val: number;
  latest_val: number;
  delta_pct: number;
  first_accn: string;
  latest_accn: string;
}

/** Where one of this company's figures sits among every filer that tagged the same concept for
 * the same XBRL frame period (roadmap 9.4). Two facts the caption must carry: `population` counts
 * filers that tagged this concept for this period, not all public companies, and frames bucket by
 * approximate calendar alignment, so `period_end` can fall outside the year `period` names. */
export interface Percentile {
  /** "revenue" | "net_income" | "operating_cash_flow" — labelled by `lib/revisions.ts`. */
  metric: string;
  /** The us-gaap tag that supplied this filer's figure. Revenue is a union of candidates, so
   * this varies between companies in the same population. */
  concept: string;
  /** The frame period, e.g. "CY2025". */
  period: string;
  /** This filer's own period end inside that frame. */
  period_end: string;
  value: number;
  percentile: number;
  population: number;
}

export interface FinancialsResponse {
  cik: string;
  years: AnnualFinancials[];
  quarters: QuarterlyFinancials[];
  revisions: Revision[];
  percentiles: Percentile[];
}

/** A company on the localStorage watchlist (lib/watchlist.ts). */
export interface WatchItem {
  ticker: string;
  cik: string;
  name: string;
}

/** One x-axis point on the trend chart, whatever the data source. */
export interface TrendPoint {
  label: string;
  revenue: number | null;
  netIncome: number | null;
}
