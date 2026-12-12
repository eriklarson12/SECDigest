import { createServer } from "node:http";
import type { AddressInfo, Socket } from "node:net";
import type { Page } from "@playwright/test";

/** Shared API fixtures — every spec mocks the backend at the network layer. */

export const COMPANY = { cik: "320193", ticker: "AAPL", name: "Apple Inc." };

export const MSFT = {
  cik: "789019",
  ticker: "MSFT",
  name: "Microsoft Corporation",
};

/** Company-scoped history reads filter by CIK (roadmap 19.4); a mock that keys its rows on
 * ticker resolves either parameter to one. */
export function tickerOf(url: string): string | null {
  const params = new URL(url).searchParams;
  const cik = params.get("cik");
  if (cik) return [COMPANY, MSFT].find((c) => c.cik === cik)?.ticker ?? null;
  return params.get("ticker");
}

export const COMPANY_PROFILE = {
  cik: "0000320193",
  sic: "3571",
  sic_description: "Electronic Computers",
  owner_org: "06 Technology",
};

/** GET /companies/{cik}/insiders (roadmap 12.5). Six trades so the 5-row cut shows; the last is
 * the only purchase and the only unplanned one, and sits beyond the cut. */
function sale(i: number, day: string, shares: number, price: number) {
  return {
    accession_number: `0001140361-26-03830${i}`,
    filing_date: day,
    transaction_date: day,
    owner_name: "Newstead Jennifer",
    role: "SVP, GC and Government Affairs",
    code: "S" as const,
    shares,
    price,
    value: shares * price,
    planned: true,
  };
}

export const INSIDERS = {
  cik: "0000320193",
  window_days: 90,
  filings_scanned: 9,
  filings_failed: 0,
  filings_without_trades: 3,
  truncated: false,
  net_shares: -2000,
  net_value: -600000,
  unpriced_count: 0,
  transactions: [
    sale(1, "2026-09-29", 2399, 336.18),
    sale(2, "2026-09-22", 2399, 340.06),
    sale(3, "2026-09-15", 1438, 330.19),
    sale(4, "2026-09-08", 1438, 317.23),
    sale(5, "2026-09-01", 1439, 317.01),
    {
      ...sale(6, "2026-07-20", 7113, 300),
      owner_name: "Doe John",
      role: "Director",
      code: "P" as const,
      planned: false,
    },
  ],
};

/** A filer whose Form 4s were all grants: WKHS on 2026-10-03. */
export const INSIDERS_NO_TRADES = {
  ...INSIDERS,
  filings_scanned: 13,
  filings_without_trades: 13,
  net_shares: 0,
  net_value: 0,
  transactions: [],
};

/** The corpus by SEC review office. Deliberately not in office order — ordering is
 * `compareSectors`' job, and a pre-sorted fixture would test nothing. */
export const SECTORS = {
  sectors: [
    { owner_org: "06 Technology", count: 9 },
    { owner_org: null, count: 3 },
    { owner_org: "International Corp Fin", count: 1 },
    { owner_org: "02 Finance", count: 4 },
  ],
};

export const FILINGS = [
  {
    accession_number: "0000320193-26-000057",
    form_type: "10-Q",
    filing_date: "2026-05-02",
    primary_document: "aapl-q2.htm",
    primary_doc_description: "10-Q",
    items: [] as string[],
  },
];

/** 8-K rows, carried in the same response as FILINGS (roadmap 9.2). The amendment is newest
 * because AAPL's really is, and 7.02 is deliberately not in the label map — an item the SEC
 * adds later has to render as its code rather than disappear. */
export const EVENTS = [
  {
    accession_number: "0000320193-26-000071",
    form_type: "8-K/A",
    filing_date: "2026-09-01",
    primary_document: "aapl-8ka.htm",
    primary_doc_description: "8-K/A",
    items: ["5.02"],
  },
  {
    accession_number: "0000320193-26-000068",
    form_type: "8-K",
    filing_date: "2026-07-30",
    primary_document: "aapl-8k.htm",
    primary_doc_description: "8-K",
    items: ["2.02", "9.01"],
  },
  {
    accession_number: "0000320193-26-000064",
    form_type: "8-K",
    filing_date: "2026-07-01",
    primary_document: "aapl-8k-wide.htm",
    primary_doc_description: "8-K",
    // XOM's real 2026-07-01 filing, plus an unmapped code. Seven labels on one row is the
    // 375px case the middot line exists to survive.
    items: ["1.01", "2.01", "3.01", "3.03", "5.02", "5.03", "7.02", "9.01"],
  },
];

/** Serves the filing list and the 8-K rows out of one response, the way the backend does.
 * Honouring `form_type` is the point: a caller that never asks for 8-K must never see one. */
export function filingsFor(formType: string): typeof FILINGS {
  const wanted = new Set(formType.split(","));
  return [...FILINGS, ...EVENTS].filter((f) => wanted.has(f.form_type));
}

/** An ISO date `days` before today. Red flags keep a three-year window against the real
 * clock, so a fixed fixture date would age out of it. */
function daysAgo(days: number): string {
  return new Date(Date.now() - days * 86_400_000).toISOString().slice(0, 10);
}

/** Red-flag rows (roadmap 12.4): an auditor change and a late-filing notice inside the
 * three-year window, and an auditor change outside it that must not show. */
export const FLAG_EVENTS = [
  {
    accession_number: "0000799850-26-000031",
    form_type: "8-K",
    filing_date: daysAgo(40),
    primary_document: "crmt-8k.htm",
    primary_doc_description: "8-K",
    items: ["4.01", "9.01"],
  },
  {
    accession_number: "0000799850-26-000027",
    form_type: "NT 10-K",
    filing_date: daysAgo(90),
    primary_document: "crmt-nt10k.htm",
    primary_doc_description: "NT 10-K",
    items: [] as string[],
  },
  {
    accession_number: "0000799850-21-000012",
    form_type: "8-K",
    filing_date: daysAgo(4 * 365),
    primary_document: "crmt-8k-old.htm",
    primary_doc_description: "8-K",
    items: ["4.01"],
  },
];

/** `filingsFor`, plus the red-flag rows. */
export function flaggedFilingsFor(formType: string): typeof FILINGS {
  const wanted = new Set(formType.split(","));
  return [...FILINGS, ...EVENTS, ...FLAG_EVENTS].filter((f) => wanted.has(f.form_type));
}

/** Deliberately not a filing in FILINGS. The default history lists it, and a stored filing
 * reads "View analysis" rather than "Analyze" (roadmap 16.1), so sharing an accession would
 * leave every analyze journey with nothing to click. `ANALYZED_FILING` covers the overlap. */
export const ANALYSIS = {
  id: 1,
  accession_number: "000032019326000041",
  cik: COMPANY.cik,
  ticker: COMPANY.ticker,
  company_name: COMPANY.name,
  form_type: "10-Q",
  filing_date: "2026-05-02",
  revenue_current: 1_000_000_000,
  revenue_yoy_change_pct: 5.5,
  net_income_current: 200_000_000,
  net_income_yoy_change_pct: -1.2,
  risk_factors: ["Supply chain concentration risk."],
  management_guidance: "Management expects continued growth.",
  summary: "Revenue grew 5.5% year over year.",
  sic: "3571",
  sic_description: "Electronic Computers",
  owner_org: "06 Technology",
  created_at: "2026-07-04T00:00:00+00:00",
};

/** The stored analysis of FILINGS[0] (roadmap 16.1): its row reads "View analysis". The
 * table keeps the accession dashless, the feed does not, which the match has to survive. */
export const ANALYZED_FILING = {
  ...ANALYSIS,
  id: 150,
  accession_number: FILINGS[0].accession_number.replace(/-/g, ""),
};

/** ANALYSIS with a going-concern flag read from its text (America's Car-Mart's real
 * sentence). Dated today so the company page's window keeps it. */
export const ANALYSIS_FLAGGED = {
  ...ANALYSIS,
  filing_date: daysAgo(0),
  flags: [
    {
      kind: "going_concern",
      filed_date: daysAgo(0),
      accession_number: ANALYSIS.accession_number,
      form_type: "10-Q",
      excerpt:
        "These conditions collectively raise substantial doubt about the Company's ability to continue as a going concern.",
    },
  ],
};

/** ANALYSIS with a revenue breakdown (roadmap 12.8): Apple's real Q3 FY2026 quarter by
 * region. A 10-Q carries segments but no geography, so only one table renders. */
export const ANALYSIS_SEGMENTED = {
  ...ANALYSIS,
  segments: {
    period_start: "2026-03-29",
    period_end: "2026-06-27",
    segments: {
      concept: "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
      total: 109_417_000_000,
      rows: [
        { member: "aapl:AmericasSegmentMember", label: "Americas", value: 45_781_000_000 },
        { member: "aapl:EuropeSegmentMember", label: "Europe", value: 29_395_000_000 },
        { member: "aapl:GreaterChinaSegmentMember", label: "Greater China", value: 18_816_000_000 },
        { member: "aapl:RestOfAsiaPacificSegmentMember", label: "Rest of Asia Pacific", value: 8_871_000_000 },
        { member: "aapl:JapanSegmentMember", label: "Japan", value: 6_554_000_000 },
      ],
      reconciling: [],
    },
    geography: null,
  },
};

/** JPMorgan's real FY2025 10-K breakdown: segments that add up only with Corporate and the
 * reconciling items, and a geography whose International subtotal the backend dropped. */
export const JPM_SEGMENTS = {
  period_start: "2025-01-01",
  period_end: "2025-12-31",
  segments: {
    concept: "us-gaap:RevenuesNetOfInterestExpense",
    total: 182_447_000_000,
    rows: [
      { member: "jpm:CommercialAndInvestmentBankMember", label: "Commercial and Investment Bank", value: 78_454_000_000 },
      { member: "jpm:ConsumerCommunityBankingMember", label: "Consumer Community Banking", value: 76_029_000_000 },
      { member: "jpm:AssetandWealthManagementSegmentMember", label: "Asset and Wealth Management", value: 24_073_000_000 },
    ],
    reconciling: [
      { member: "us-gaap:CorporateNonSegmentMember", label: "Corporate", value: 7_025_000_000 },
      { member: "us-gaap:MaterialReconcilingItemsMember", label: "Reconciling items", value: -3_134_000_000 },
    ],
  },
  geography: {
    concept: "us-gaap:Revenues",
    total: 182_447_000_000,
    rows: [
      { member: "srt:NorthAmericaMember", label: "North America", value: 139_689_000_000 },
      { member: "us-gaap:EMEAMember", label: "EMEA", value: 24_478_000_000 },
      { member: "srt:AsiaPacificMember", label: "Asia Pacific", value: 14_065_000_000 },
      { member: "srt:LatinAmericaMember", label: "Latin America", value: 4_215_000_000 },
    ],
    reconciling: [],
  },
};

/** Language peers for ANALYSIS (roadmap 9.1). AVGO and AMZN deliberately carry codes other
 * than ANALYSIS's own "3571": the feature's acceptance criterion is that it crosses SIC rather
 * than re-deriving it, so the fixture has to be able to fail that. */
export const SIMILAR = {
  pool: 56,
  available: true,
  peers: [
    {
      analysis_id: 2,
      accession_number: "000000248842",
      ticker: "AVGO",
      company_name: "Broadcom Inc",
      form_type: "10-Q",
      filing_date: "2026-06-05",
      sic: "3674",
      sic_description: "Semiconductors & Related Devices",
      similarity: 0.9469,
    },
    {
      analysis_id: 3,
      accession_number: "000000248843",
      ticker: "AMZN",
      company_name: "Amazon.com Inc",
      form_type: "10-Q",
      filing_date: "2026-05-01",
      sic: "5961",
      sic_description: "Retail-Catalog & Mail-Order Houses",
      similarity: 0.9434,
    },
    {
      analysis_id: 4,
      accession_number: "000000248844",
      ticker: "DELL",
      company_name: "Dell Technologies Inc",
      form_type: "10-K",
      filing_date: "2026-03-20",
      sic: "3571",
      sic_description: "Electronic Computers",
      similarity: 0.9401,
    },
  ],
};

/** The corpus can place this filing, but nothing is near enough to rank. */
/** Language drift against the prior same-form filing (roadmap 12.1). */
export const DRIFT = {
  state: "ok",
  prior_analysis_id: 2,
  prior_form_type: "10-Q",
  prior_filing_date: "2026-01-30",
  carried_over: 0.9634,
  mean_similarity: 0.959,
  novel_passages: [
    {
      chunk_index: 41,
      excerpt:
        "In addition, component suppliers may fail, be subject to consolidation within a particular industry, or decide to concentrate on the production of common components.",
      prior_excerpt: null,
    },
    {
      chunk_index: 38,
      excerpt:
        "In addition to competition for talent, workforce dynamics are constantly evolving and the Company must navigate changes effectively in order to achieve its strategic initiatives.",
      prior_excerpt:
        "In addition to intense competition for talent, workforce dynamics are constantly evolving.",
    },
  ],
};

export const DRIFT_NO_PRIOR = {
  state: "no_prior",
  prior_analysis_id: null,
  prior_form_type: null,
  prior_filing_date: null,
  carried_over: null,
  mean_similarity: null,
  novel_passages: [],
};

export const DRIFT_NOT_INDEXED = {
  ...DRIFT_NO_PRIOR,
  state: "not_indexed",
  prior_analysis_id: 2,
  prior_form_type: "10-Q",
  prior_filing_date: "2026-01-30",
};

export const SIMILAR_EMPTY = { pool: 1, available: true, peers: [] };

/** The subject has no centroid: never indexed, or indexed short. */
export const SIMILAR_UNAVAILABLE = { pool: 0, available: false, peers: [] };

/** GET /companies/{cik}/pay (roadmap 15.1). FY2024 has two CEOs, so a year gives two rows, and
 * one of them has a negative "actually paid". The period ends deliberately match nothing in
 * `FINANCIALS`, which has none; `e2e/pay.spec.ts` adds them where it tests the join. */
/** A summary of EVENTS' 2.02 release (roadmap 15.3). The backend stores accessions dashless. */
export const EARNINGS = {
  accession_number: "000032019326000068",
  cik: "320193",
  document: "a8-kex991q3202606272026.htm",
  summary:
    "Apple posted June-quarter revenue of $94.0 billion, up 10 percent. It expects revenue to grow at a similar rate next quarter.",
  figures: [
    {
      label: "Total revenue",
      value: "$94.0 billion",
      period: "third quarter fiscal 2026",
      quote: "The Company posted quarterly revenue of $94.0 billion, up 10 percent year over year.",
      is_guidance: false,
    },
    {
      label: "Diluted EPS",
      value: "$1.57",
      period: "third quarter fiscal 2026",
      quote: "Diluted earnings per share was $1.57, up 12 percent year over year.",
      is_guidance: false,
    },
    {
      label: "Revenue growth outlook",
      value: "10 percent",
      period: "fourth quarter fiscal 2026",
      quote: "we expect revenue to grow about 10 percent year over year",
      is_guidance: true,
    },
  ],
  model: "gemini-3.6-flash",
  created_at: "2026-11-04T12:00:00+00:00",
};

export const PAY = {
  cik: "0000320193",
  accession_number: "0001308179-26-000008",
  filing_date: "2026-01-08",
  measure_name: "Net Sales",
  years: [
    {
      period_end: "2025-09-27",
      executives: [
        { name: "Mr. Cook", total_comp: 74_294_811, comp_actually_paid: 108_423_733 },
      ],
      tsr: 233.88,
      peer_tsr: 279.51,
      measure_value: 416_161_000_000,
      measure_unit: "USD",
    },
    {
      period_end: "2024-09-28",
      executives: [
        { name: "Mr. Cook", total_comp: 60_000_000, comp_actually_paid: 90_000_000 },
        { name: "Jane Interim", total_comp: 2_500_000, comp_actually_paid: -409_935 },
      ],
      tsr: 207.59,
      peer_tsr: 206.32,
      measure_value: 391_035_000_000,
      measure_unit: "USD",
    },
    {
      period_end: "2023-09-30",
      executives: [
        { name: "Mr. Cook", total_comp: 63_209_845, comp_actually_paid: 106_643_588 },
      ],
      tsr: 155.24,
      peer_tsr: 132.03,
      measure_value: 383_285_000_000,
      measure_unit: "USD",
    },
  ],
};

export const FINANCIALS = {
  cik: COMPANY.cik,
  years: [
    {
      fiscal_year: 2023,
      revenue: 900_000_000,
      net_income: 150_000_000,
      eps_diluted: 5.89,
      operating_cash_flow: 300_000_000,
      cash: 60_000_000,
      total_assets: 1_800_000_000,
      stockholders_equity: 700_000_000,
    },
    {
      fiscal_year: 2024,
      revenue: 950_000_000,
      net_income: 180_000_000,
      eps_diluted: 6.11,
      operating_cash_flow: 320_000_000,
      cash: 65_000_000,
      total_assets: 1_900_000_000,
      stockholders_equity: 750_000_000,
      capex: 90_000_000,
      gross_profit: 420_000_000,
      operating_income: 280_000_000,
      liabilities: 1_150_000_000,
      current_assets: null,
      current_liabilities: null,
    },
    {
      fiscal_year: 2025,
      revenue: 1_000_000_000,
      net_income: 200_000_000,
      eps_diluted: 6.42,
      operating_cash_flow: 350_000_000,
      cash: 70_000_000,
      total_assets: 2_000_000_000,
      stockholders_equity: 800_000_000,
      capex: 100_000_000,
      gross_profit: 450_000_000,
      operating_income: 300_000_000,
      liabilities: 1_200_000_000,
      current_assets: 400_000_000,
      current_liabilities: 320_000_000,
    },
  ],
  quarters: [
    { period_end: "2025-03-29", revenue: 240_000_000, net_income: 45_000_000 },
    { period_end: "2025-06-28", revenue: 250_000_000, net_income: 48_000_000 },
    { period_end: "2025-09-27", revenue: 255_000_000, net_income: 50_000_000 },
    { period_end: "2025-12-27", revenue: 260_000_000, net_income: 52_000_000 },
  ],
  /** Revised figures (roadmap 9.3). The first row is GE's real FY2023 revenue — 67,954M in the
   * 2024 10-K, 35,348M by the 2026 one, as businesses moved to discontinued operations. The
   * second is upward and on another metric, so both arrows and both labels render, newest
   * fiscal year first. */
  revisions: [
    {
      fiscal_year: 2023,
      metric: "revenue",
      // The longest tag the revenue candidates can produce (50 characters), so the 375px
      // assertion measures the worst case rather than a comfortable one.
      concept: "RevenueFromContractWithCustomerExcludingAssessedTax",
      first_val: 67_954_000_000,
      latest_val: 35_348_000_000,
      delta_pct: -47.98,
      first_accn: "0000040545-24-000027",
      latest_accn: "0000040545-26-000008",
    },
    {
      fiscal_year: 2022,
      metric: "net_income",
      concept: "NetIncomeLoss",
      first_val: 200_000_000,
      latest_val: 245_000_000,
      delta_pct: 22.5,
      first_accn: "0000040545-23-000023",
      latest_accn: "0000040545-25-000015",
    },
    {
      fiscal_year: 2021,
      metric: "operating_cash_flow",
      // The longest tag any candidate list can produce (61 characters). A us-gaap tag is one
      // unbroken word, so this is what the 375px assertion has to fold.
      concept: "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
      first_val: 3_331_000_000,
      latest_val: 3_478_000_000,
      delta_pct: 4.41,
      first_accn: "0000040545-22-000012",
      latest_accn: "0000040545-24-000027",
    },
  ],
  /** Population percentiles (roadmap 9.4). Values are Apple's real CY2025 standing, and the
   * revenue row carries the union's longest concept tag so the 375px assertion measures the
   * worst case. `period_end` deliberately differs from the calendar year end: that mismatch is
   * the calendar-alignment fact the caption has to admit. */
  percentiles: [
    {
      metric: "revenue",
      concept: "RevenueFromContractWithCustomerExcludingAssessedTax",
      period: "CY2025",
      period_end: "2025-09-27",
      value: 416_161_000_000,
      percentile: 99.92,
      population: 4665,
    },
    {
      metric: "net_income",
      concept: "NetIncomeLoss",
      period: "CY2025",
      period_end: "2025-09-27",
      value: 112_010_000_000,
      percentile: 99.94,
      population: 5638,
    },
    {
      metric: "operating_cash_flow",
      // The longest tag any candidate list can produce (61 characters), so the 375px
      // assertion measures the worst case rather than a comfortable one.
      concept: "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
      period: "CY2025",
      period_end: "2025-09-27",
      value: 111_482_000_000,
      percentile: 99.92,
      population: 5736,
    },
  ],
};

/** Four fiscal years, so a 3-yr CAGR has both of its endpoints — the shared
 * FINANCIALS above has three and FINANCIALS_MSFT derives from that array, so a
 * fourth year there would move the compare overlay's numbers.
 *
 * Hand-checkable on purpose: FY2025 revenue 1331 over FY2022's 1000 is exactly
 * 10.0% a year; net income 266.2 is a 20.0% margin, OCF 399.3 a 30.0% one. */
export const BENCHMARK_FINANCIALS = {
  cik: COMPANY.cik,
  years: [
    {
      fiscal_year: 2022,
      revenue: 1_000_000_000,
      net_income: 150_000_000,
      eps_diluted: null,
      operating_cash_flow: 250_000_000,
      cash: null,
      total_assets: null,
      stockholders_equity: null,
    },
    {
      fiscal_year: 2023,
      revenue: 1_100_000_000,
      net_income: 180_000_000,
      eps_diluted: null,
      operating_cash_flow: 280_000_000,
      cash: null,
      total_assets: null,
      stockholders_equity: null,
    },
    {
      fiscal_year: 2024,
      revenue: 1_210_000_000,
      net_income: 220_000_000,
      eps_diluted: null,
      operating_cash_flow: 330_000_000,
      cash: null,
      total_assets: null,
      stockholders_equity: null,
    },
    {
      fiscal_year: 2025,
      revenue: 1_331_000_000,
      net_income: 266_200_000,
      eps_diluted: null,
      operating_cash_flow: 399_300_000,
      cash: null,
      total_assets: null,
      stockholders_equity: 1_000_000_000,
      capex: 133_100_000,
      gross_profit: 532_400_000,
      operating_income: 399_300_000,
      liabilities: 2_000_000_000,
      current_assets: 600_000_000,
      current_liabilities: 400_000_000,
    },
  ],
  quarters: [],
  revisions: [],
  percentiles: [
    {
      metric: "revenue",
      concept: "Revenues",
      period: "CY2025",
      period_end: "2025-12-31",
      value: 1331,
      percentile: 95.8,
      population: 4665,
    },
  ],
};

/** MSFT: a lower net margin (10.0%) so the default net-margin sort has a known
 * order, no FY2022 at all so its 3-yr CAGR is honestly blank, and a bank-shaped FY2025
 * whose derived ratios are blank except leverage (roadmap 12.6). */
export const BENCHMARK_FINANCIALS_MSFT = {
  cik: MSFT.cik,
  years: [
    {
      fiscal_year: 2024,
      revenue: 2_000_000_000,
      net_income: 190_000_000,
      eps_diluted: null,
      operating_cash_flow: 400_000_000,
      cash: null,
      total_assets: null,
      stockholders_equity: null,
    },
    {
      fiscal_year: 2025,
      revenue: 2_000_000_000,
      net_income: 200_000_000,
      eps_diluted: null,
      operating_cash_flow: 500_000_000,
      cash: null,
      total_assets: null,
      stockholders_equity: 1_000_000_000,
      // Bank-shaped: no capex, subtotals or classified balance sheet, so only leverage is set.
      capex: null,
      gross_profit: null,
      operating_income: null,
      liabilities: 9_000_000_000,
      current_assets: null,
      current_liabilities: null,
    },
  ],
  quarters: [],
  revisions: [],
  percentiles: [
    {
      metric: "revenue",
      concept: "Revenues",
      period: "CY2025",
      period_end: "2025-12-31",
      value: 2_000_000_000,
      percentile: 70.4,
      population: 4665,
    },
  ],
};

export const ASK_ANSWER = {
  answer: "Revenue grew on iPhone demand (excerpt 1).",
  sources: [
    {
      chunk_index: 4,
      excerpt: "iPhone net sales increased 6% year over year.",
    },
    { chunk_index: 9, excerpt: "Services revenue reached an all-time high." },
  ],
  unit_scale: "Amounts in millions, except per share data.",
};

/** A filing that never declares a scale — the caption is omitted, not blanked. */
export const ASK_ANSWER_NO_SCALE = { ...ASK_ANSWER, unit_scale: null };

/** Filing reports in thousands; model converted 931,767 to "$932 million" instead
 * of restating it — caption must read as a filing fact, not contradict the answer. */
export const ASK_ANSWER_CONVERTED = {
  ...ASK_ANSWER,
  answer: "Total revenue increased by $932 million, or 93% (excerpt 2).",
  unit_scale: "In thousands.",
};

/** Two indexed 10-Ks, newest first (GET /companies/{cik}/ask-scope). */
export const ASK_SCOPE = {
  filings: [
    {
      analysis_id: 1,
      accession_number: "0000320193-25-000079",
      form_type: "10-K",
      filing_date: "2025-10-31",
    },
    {
      analysis_id: 2,
      accession_number: "0000320193-24-000123",
      form_type: "10-K",
      filing_date: "2024-11-01",
    },
  ],
  eligible: true,
};

export const ASK_SCOPE_SINGLE = {
  filings: ASK_SCOPE.filings.slice(0, 1),
  eligible: false,
};

export const COMPANY_ASK_ANSWER = {
  answer:
    "The 10-K filed 2025-10-31 says Greater China net sales decreased (excerpt 1), as the 10-K filed 2024-11-01 also reported (excerpts 2, 9).",
  sources: [
    {
      analysis_id: 1,
      accession_number: "0000320193-25-000079",
      form_type: "10-K",
      filing_date: "2025-10-31",
      chunk_index: 40,
      excerpt: "Greater China net sales decreased during 2025 compared to 2024.",
      unit_scale: "Amounts in millions.",
    },
    {
      analysis_id: 2,
      accession_number: "0000320193-24-000123",
      form_type: "10-K",
      filing_date: "2024-11-01",
      chunk_index: 38,
      excerpt: "Greater China net sales decreased during 2024 compared to 2023.",
      unit_scale: null,
    },
  ],
};

export const INDEX_COMPLETE = {
  state: "complete",
  chunks_indexed: 102,
  chunks_total: 102,
};

export const INDEX_IN_PROGRESS = {
  state: "indexing",
  chunks_indexed: 24,
  chunks_total: 102,
};

/** One SSE frame, exactly as `backend/app/routers/analysis_pipeline.py` writes it. */
export function sseFrame(event: string, data: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

/** The full stream a successful analysis produces, as one string. */
export const SSE_ANALYSIS =
  ["cache_check", "fetching_filing", "extracting", "storing"]
    .map((stage) => sseFrame("stage", { stage }))
    .join("") + sseFrame("result", ANALYSIS);

/** A real chunked SSE server, because `route.fulfill` sends one body in one chunk
 * and so can never show the checklist advancing — which is the whole feature.
 * Tests that need stages to arrive separately point the analyze POST here. */
/** `stopAfter` holds the connection open once that stage has been sent, instead
 * of finishing the stream. An audit of the checklist needs it: axe's own runtime
 * varies with machine load, and a stream that completes mid-analyze navigates
 * away, leaving axe on a document that has no <title> yet. That surfaced as a
 * `document-title` violation failing roughly one full suite run in three. */
export async function startStageServer(gapMs = 250, stopAfter?: string) {
  const cors = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "content-type, accept",
  };
  const server = createServer(async (req, res) => {
    if (req.method === "OPTIONS") {
      res.writeHead(204, cors).end();
      return;
    }
    res.writeHead(200, {
      ...cors,
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache",
    });
    for (const stage of ["cache_check", "fetching_filing", "extracting", "storing"]) {
      res.write(sseFrame("stage", { stage }));
      // Held open deliberately; `close()` in the caller's finally tears it down.
      if (stage === stopAfter) return;
      await new Promise((r) => setTimeout(r, gapMs));
    }
    res.write(sseFrame("result", ANALYSIS));
    res.end();
  });
  // `server.close()` waits for open connections to end, and a held stream never
  // does, so the sockets have to be destroyed by hand or close() hangs until the
  // test times out.
  const sockets = new Set<Socket>();
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
  });

  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}/`,
    close: () =>
      new Promise<void>((resolve) => {
        for (const socket of sockets) socket.destroy();
        server.close(() => resolve());
      }),
  };
}

export async function mockApi(page: Page) {
  // Later registrations win in Playwright, so go general → specific.
  await page.route("**/api/analysis*", async (route) => {
    if (route.request().method() === "POST") {
      // The client asks for SSE first and falls back to JSON, so both shapes of
      // the same response have to be here or every analyze test breaks.
      const accept = route.request().headers()["accept"] ?? "";
      if (accept.includes("text/event-stream")) {
        await route.fulfill({
          contentType: "text/event-stream",
          body: SSE_ANALYSIS,
        });
      } else {
        await route.fulfill({ json: ANALYSIS });
      }
    } else {
      await route.fulfill({ json: { analyses: [ANALYSIS], total: 1 } });
    }
  });
  await page.route("**/api/analysis/1", (route) =>
    route.fulfill({ json: ANALYSIS }),
  );
  // Its own pattern for the same reason as /ask below: `**/api/analysis*` stops at the
  // slash, so without this the homepage's sector call reaches the real network.
  await page.route("**/api/analysis/sectors", (route) =>
    route.fulfill({ json: SECTORS }),
  );
  // `*` does not cross `/` in Playwright globs, so the routes above never see
  // this path — the ask endpoint needs its own pattern.
  await page.route("**/api/analysis/*/ask", (route) =>
    route.fulfill({ json: ASK_ANSWER }),
  );
  // Fully indexed by default; tests that care about the ramp-up re-route this.
  await page.route("**/api/analysis/*/index-status", (route) =>
    route.fulfill({ json: INDEX_COMPLETE }),
  );
  // Its own pattern for the same reason as /ask: `*` does not cross `/`. The trailing `*`
  // catches the `?limit=` the client always sends.
  await page.route("**/api/analysis/*/similar*", (route) =>
    route.fulfill({ json: SIMILAR }),
  );
  await page.route("**/api/analysis/*/drift", (route) =>
    route.fulfill({ json: DRIFT }),
  );
  await page.route("**/api/companies/search*", (route) =>
    route.fulfill({ json: [COMPANY] }),
  );
  // Distinct glob from search — an unrouted profile request goes to the real network.
  await page.route("**/api/companies/*/profile", (route) =>
    route.fulfill({ json: COMPANY_PROFILE }),
  );
  await page.route("**/api/companies/*/insiders", (route) =>
    route.fulfill({ json: INSIDERS }),
  );
  await page.route("**/api/companies/*/pay", (route) =>
    route.fulfill({ json: PAY }),
  );
  // Nothing stored by default, so every release offers Summarize. `*` stops at a segment, so the
  // list and the POST need a glob each.
  await page.route("**/api/companies/*/earnings", (route) =>
    route.fulfill({ json: [] }),
  );
  await page.route("**/api/companies/*/earnings/*", (route) =>
    route.fulfill({ json: EARNINGS }),
  );
  // Two indexed filings by default, so every company page audits the panel. `*/ask` stops
  // at its own segment, so it never answers the scope request.
  await page.route("**/api/companies/*/ask-scope", (route) =>
    route.fulfill({ json: ASK_SCOPE }),
  );
  await page.route("**/api/companies/*/ask", (route) =>
    route.fulfill({ json: COMPANY_ASK_ANSWER }),
  );
  await page.route("**/api/filings/**", (route) =>
    route.fulfill({
      json: filingsFor(
        new URL(route.request().url()).searchParams.get("form_type") ?? "",
      ),
    }),
  );
  await page.route("**/api/financials/**", (route) =>
    route.fulfill({ json: FINANCIALS }),
  );
}

/** A seeded two-company watchlist. AAPL's latest filing matches its stored
 * analysis (no badge); MSFT has a filing but nothing analyzed (badge). Shared
 * by the watchlist page and the homepage strip, which read the same lookups. */
export async function mockWatchlistApi(page: Page) {
  await page.addInitScript(
    ([aapl, msft]) => {
      window.localStorage.setItem(
        "secdigest.watchlist",
        JSON.stringify([aapl, msft]),
      );
    },
    [COMPANY, MSFT],
  );
  await page.route("**/api/filings/**", async (route) => {
    const isMsft = route.request().url().includes(MSFT.cik);
    await route.fulfill({
      json: isMsft ? [{ ...FILINGS[0], filing_date: "2026-06-15" }] : FILINGS,
    });
  });
  await page.route("**/api/analysis?*", async (route) => {
    const ticker = tickerOf(route.request().url());
    const analyses = ticker === COMPANY.ticker ? [ANALYSIS] : [];
    await route.fulfill({ json: { analyses, total: analyses.length } });
  });
}

/** An import link's lookups (roadmap 14.2). Search resolves only an exact ticker
 * from `companies`; filings and analyses answer empty, so seeded filler cards
 * never reach the real network. */
export async function mockImportApi(
  page: Page,
  companies: { cik: string; ticker: string; name: string }[],
) {
  await page.route("**/api/companies/search*", (route) => {
    const q = new URL(route.request().url()).searchParams.get("q") ?? "";
    const match = companies.find((c) => c.ticker === q.toUpperCase());
    return route.fulfill({ json: match ? [match] : [] });
  });
  await page.route("**/api/filings/**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/analysis?*", (route) =>
    route.fulfill({ json: { analyses: [], total: 0 } }),
  );
}

/** Two watched companies with four- and two-year XBRL series. Financials only —
 * the benchmark table needs no analyses and makes no filings request. */
export async function mockBenchmarkApi(page: Page) {
  await page.addInitScript(
    ([aapl, msft]) => {
      window.localStorage.setItem(
        "secdigest.watchlist",
        JSON.stringify([aapl, msft]),
      );
    },
    [COMPANY, MSFT],
  );
  await page.route("**/api/companies/search*", (route) =>
    route.fulfill({ json: [MSFT] }),
  );
  await page.route("**/api/financials/**", async (route) => {
    const isMsft = route.request().url().includes(MSFT.cik);
    await route.fulfill({
      json: isMsft ? BENCHMARK_FINANCIALS_MSFT : BENCHMARK_FINANCIALS,
    });
  });
}

/** The peer response for AAPL's industry (roadmap 8.4). Twelve companies against the
 * page's cap of ten, so the truncation note is exercised; AAPL leads, which is the
 * subject-first guarantee the backend makes. The description is a long real one on
 * purpose — the caption has to wrap at 375px rather than overflow. */
export const PEERS = {
  cik: COMPANY.cik,
  sic: "7372",
  sic_description: "Services-Computer Programming, Data Processing, Etc.",
  peers: [
    COMPANY,
    MSFT,
    ...Array.from({ length: 10 }, (_, i) => ({
      cik: String(900000 + i),
      ticker: `PEER${i}`,
      name: `Peer Company ${i}`,
    })),
  ],
};

/** A peer-seeded benchmark. Deliberately seeds a watchlist too: a peer seed replacing
 * it rather than merging with it is only observable when there is one to ignore. */
export async function mockPeersApi(page: Page) {
  await page.addInitScript(
    ([aapl, msft]) => {
      window.localStorage.setItem(
        "secdigest.watchlist",
        JSON.stringify([aapl, msft]),
      );
    },
    [COMPANY, MSFT],
  );
  await page.route("**/api/companies/*/peers", (route) =>
    route.fulfill({ json: PEERS }),
  );
  await page.route("**/api/companies/search*", (route) => {
    const q = new URL(route.request().url()).searchParams.get("q") ?? "";
    const match = [COMPANY, MSFT].find(
      (c) => c.ticker === q.toUpperCase(),
    );
    return route.fulfill({ json: match ? [match] : [] });
  });
  await page.route("**/api/financials/**", async (route) => {
    const isMsft = route.request().url().includes(MSFT.cik);
    await route.fulfill({
      json: isMsft ? BENCHMARK_FINANCIALS_MSFT : BENCHMARK_FINANCIALS,
    });
  });
}

/** MSFT's XBRL series, doubled off the shared one. Compare was the only
 * two-company surface when this lived in compare.spec.ts; the a11y audit is
 * the second, so the fixture and its routes moved here. */
export const FINANCIALS_MSFT = {
  cik: MSFT.cik,
  years: FINANCIALS.years.map((y) => ({
    ...y,
    revenue: (y.revenue ?? 0) * 2,
    net_income: (y.net_income ?? 0) * 2,
  })),
  quarters: [],
  revisions: [],
  percentiles: [],
};

/** Search resolves either company; only AAPL has a stored analysis. */
export async function mockCompareApi(page: Page) {
  await page.route("**/api/companies/search*", async (route) => {
    const q = new URL(route.request().url()).searchParams.get("q") ?? "";
    const matches = [COMPANY, MSFT].filter((c) =>
      c.ticker.startsWith(q.toUpperCase()),
    );
    await route.fulfill({ json: matches });
  });
  await page.route("**/api/analysis?*", async (route) => {
    const ticker = tickerOf(route.request().url());
    const analyses = ticker === COMPANY.ticker ? [ANALYSIS] : [];
    await route.fulfill({ json: { analyses, total: analyses.length } });
  });
  // XBRL is independent of the analysis: MSFT has a series despite having none stored.
  await page.route("**/api/financials/**", async (route) => {
    const cik = route.request().url().split("/").pop();
    await route.fulfill({
      json: cik === MSFT.cik ? FINANCIALS_MSFT : FINANCIALS,
    });
  });
}

/** A 10-K pair for the "what changed" page (roadmap 12.2). Hand-checkable: revenue 440 over
 * 400 is exactly +10.0%, and the prior year's net loss leaves that row with no percentage. */
export const CHANGES_NEW = {
  ...ANALYSIS,
  id: 10,
  // Dashless, as stored; XBRL writes revision accessions with dashes.
  accession_number: "000032019325000079",
  form_type: "10-K",
  filing_date: "2025-10-31",
  risk_factors: [
    "Supply chain concentration risk.",
    "Tariffs on imported components raise costs.",
  ],
};

export const CHANGES_PRIOR = {
  ...ANALYSIS,
  id: 11,
  accession_number: "000032019324000123",
  form_type: "10-K",
  filing_date: "2024-11-01",
  risk_factors: [
    "Supply chain concentration risk.",
    "Foreign exchange rates reduce reported revenue.",
  ],
};

export const CHANGES_FINANCIALS = {
  ...FINANCIALS,
  years: [
    { ...FINANCIALS.years[0], fiscal_year: 2023, period_end: "2023-09-30" },
    {
      ...FINANCIALS.years[0],
      fiscal_year: 2024,
      period_end: "2024-09-28",
      revenue: 400_000_000_000,
      net_income: -2_000_000_000,
      eps_diluted: 6.08,
      operating_cash_flow: 118_000_000_000,
    },
    {
      ...FINANCIALS.years[0],
      fiscal_year: 2025,
      period_end: "2025-09-27",
      revenue: 440_000_000_000,
      net_income: 112_000_000_000,
      eps_diluted: 7.46,
      operating_cash_flow: 111_000_000_000,
    },
  ],
  revisions: [
    {
      fiscal_year: 2024,
      metric: "revenue",
      concept: "RevenueFromContractWithCustomerExcludingAssessedTax",
      first_val: 391_035_000_000,
      latest_val: 400_000_000_000,
      delta_pct: 2.29,
      first_accn: "0000320193-24-000123",
      latest_accn: "0000320193-25-000079",
    },
    {
      fiscal_year: 2023,
      metric: "net_income",
      concept: "NetIncomeLoss",
      first_val: 97_000_000_000,
      latest_val: 93_000_000_000,
      delta_pct: -4.12,
      first_accn: "0000320193-23-000106",
      latest_accn: "0000320193-24-000123",
    },
  ],
};

/** The 8-Ks around the pair: one on the prior's own filing day (excluded), two inside the
 * window, one after the new filing (excluded). */
export const CHANGES_EVENTS = [
  { ...EVENTS[0], accession_number: "e-after", filing_date: "2025-12-01" },
  { ...EVENTS[1], accession_number: "e-earnings", filing_date: "2025-10-30" },
  { ...EVENTS[0], accession_number: "e-officer", filing_date: "2025-02-14" },
  { ...EVENTS[1], accession_number: "e-prior-day", filing_date: "2024-11-01" },
];

export const CHANGES_DRIFT = {
  ...DRIFT,
  prior_analysis_id: CHANGES_PRIOR.id,
  prior_form_type: "10-K",
  prior_filing_date: CHANGES_PRIOR.filing_date,
};

export async function mockChangesApi(page: Page) {
  await mockApi(page);
  await page.route("**/api/analysis*", (route) =>
    route.fulfill({
      json: { analyses: [CHANGES_NEW, CHANGES_PRIOR], total: 2 },
    }),
  );
  await page.route("**/api/analysis/10", (route) =>
    route.fulfill({ json: CHANGES_NEW }),
  );
  await page.route("**/api/analysis/11", (route) =>
    route.fulfill({ json: CHANGES_PRIOR }),
  );
  await page.route("**/api/analysis/*/drift", (route) =>
    route.fulfill({ json: CHANGES_DRIFT }),
  );
  await page.route("**/api/filings/**", (route) =>
    route.fulfill({ json: CHANGES_EVENTS }),
  );
  await page.route("**/api/financials/**", (route) =>
    route.fulfill({ json: CHANGES_FINANCIALS }),
  );
}
