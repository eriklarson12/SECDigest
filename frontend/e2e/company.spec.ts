import { test, expect } from "@playwright/test";
import { ANALYSIS, COMPANY_PROFILE, FINANCIALS, mockApi } from "./mocks";

/** roadmap 4.2 — the company page aggregates chart, filings, and analyses
 * for one ticker behind /company/{ticker}. */

test("company page aggregates chart, filings, and analyses", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  await expect(page.getByRole("heading", { name: "AAPL" })).toBeVisible();
  await expect(page.getByText("Apple Inc.").first()).toBeVisible();
  await expect(page.getByText("Financial Trend")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Recent Filings" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Analyze" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Past Analyses" })).toBeVisible();
  await expect(
    page.getByRole("link", { name: "10-Q filed May 2, 2026" }),
  ).toBeVisible();

  // Analyzing from this page runs the same flow as the homepage
  await page.getByRole("button", { name: "Analyze" }).click();
  await expect(page).toHaveURL(/\/analysis\/1$/);
});

test("invalid ticker format shows the empty state", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/1AAPL");
  await expect(page.getByText("Invalid ticker")).toBeVisible();
});

test("unknown ticker shows the empty state", async ({ page }) => {
  // mockApi's search fixture only ever resolves to AAPL, so a well-formed
  // ticker it doesn't return exercises the "no exact match" branch.
  await mockApi(page);
  await page.goto("/company/ZZZZ");
  await expect(page.getByText("Unknown ticker")).toBeVisible();
});

/** roadmap 8.1 — the SEC industry classification, named as the SEC's own code
 * rather than presented as a neutral industry label. */

test("company page shows the SEC industry classification", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  await expect(page.getByTestId("industry-badge")).toHaveText(
    "SIC 3571 · Electronic Computers",
  );
});

test("the company page industry line links to the filtered history", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  await page.getByTestId("industry-badge").getByRole("link").click();

  await expect(page).toHaveURL(/\/history\?sic=3571$/);
});

test("an unclassified filer renders no industry line", async ({ page }) => {
  await mockApi(page);
  // EDGAR leaves roughly a quarter of listed filers unclassified.
  await page.route("**/api/companies/*/profile", (route) =>
    route.fulfill({
      json: { cik: "0000320193", sic: null, sic_description: null, owner_org: null },
    }),
  );
  await page.goto("/company/AAPL");

  await expect(page.getByRole("heading", { name: "AAPL" })).toBeVisible();
  await expect(page.getByTestId("industry-badge")).toHaveCount(0);
});

test("the industry line does not overflow a 375px viewport", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/companies/*/profile", (route) =>
    route.fulfill({
      json: {
        cik: "0000320193",
        // One of the longest descriptions EDGAR issues.
        sic: "7372",
        sic_description: "Services-Computer Programming, Data Processing, Etc.",
        owner_org: "06 Technology",
      },
    }),
  );
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/company/AAPL");

  await expect(page.getByTestId("industry-badge")).toBeVisible();
  const scrollWidth = await page.evaluate(
    () => document.documentElement.scrollWidth,
  );
  expect(scrollWidth).toBeLessThanOrEqual(375);
});

test("the peers button carries the ticker to the benchmark", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  await page.getByRole("link", { name: "Benchmark against peers" }).click();
  // A ticker, not a SIC: the endpoint behind it is keyed on a company, and it is the
  // subject that guarantees itself a row in a list its own industry feed can omit.
  await expect(page).toHaveURL(/\/benchmark\?peers=AAPL$/);
});

test("no control named Compare leads to the benchmark", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(
    page.getByRole("link", { name: "Benchmark against peers" }),
  ).toBeVisible();

  // "Compare" is the two-company page; /benchmark is a different table.
  const names = await page
    .locator('a[href^="/benchmark"]')
    .evaluateAll((links) => links.map((a) => a.textContent ?? ""));
  expect(names.length).toBeGreaterThan(0);
  for (const name of names) expect(name).not.toMatch(/compare/i);
});

test("an unclassified filer gets a disabled peers button with a reason", async ({
  page,
}) => {
  await mockApi(page);
  await page.route("**/api/companies/*/profile", (route) =>
    route.fulfill({
      json: { cik: "0000320193", sic: null, sic_description: null, owner_org: null },
    }),
  );
  await page.goto("/company/AAPL");

  const button = page.getByRole("button", { name: "Benchmark against peers" });
  await expect(button).toBeDisabled();
  // The reason is wired with aria-describedby, so it is not visual-only.
  await expect(
    page.getByText("EDGAR has not classified this filer"),
  ).toBeVisible();
});

test("the peers button waits for the classification rather than flipping state", async ({
  page,
}) => {
  await mockApi(page);
  let release: () => void = () => {};
  const held = new Promise<void>((r) => (release = r));
  await page.route("**/api/companies/*/profile", async (route) => {
    await held;
    await route.fulfill({ json: COMPANY_PROFILE });
  });
  await page.goto("/company/AAPL");

  await expect(page.getByRole("heading", { name: "AAPL" })).toBeVisible();
  // Neither form of the control exists yet — one that enables itself under the
  // cursor is worse than one that arrives.
  await expect(page.getByText("Benchmark against peers")).toHaveCount(0);

  release();
  await expect(
    page.getByRole("link", { name: "Benchmark against peers" }),
  ).toBeVisible();
});

/** roadmap 9.3 — figures a company has re-reported at a different value, read out of the
 * XBRL payloads the metrics table already fetched. */

test("revisions are collapsed under the metrics table until opened", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  const disclosure = page.getByText(
    "Revisions to previously reported figures (3)",
  );
  await expect(disclosure).toBeVisible();
  // Collapsed: the row exists in the DOM but is not shown. (The chart's axis carries
  // "FY2023" too, so the assertion has to be on a string only this section renders.)
  await expect(page.getByText("$67.95B → $35.35B")).toBeHidden();

  await disclosure.click();
  const rows = page.locator("details", { hasText: "Revisions to" }).locator("li");
  await expect(rows).toHaveCount(3);
  // Newest fiscal year leads; the second row is another metric and the other direction.
  await expect(rows.first()).toContainText("FY2023");
  await expect(rows.first()).toContainText("Revenue");
  await expect(rows.first()).toContainText("$67.95B → $35.35B");
  await expect(rows.first()).toContainText("▼ -48.0%");
  await expect(rows.nth(1)).toContainText("FY2022");
  await expect(rows.nth(1)).toContainText("Net Income");
  await expect(rows.nth(1)).toContainText("▲ +22.5%");
});

test("the disclosure sits under the table it annotates", async ({ page }) => {
  // It may sit above other sections, unlike RecentEvents: these rows arrive in the same
  // response as the metrics table, so they displace nothing the table has not already.
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Annual metrics")).toBeVisible();

  const order = await page.evaluate(() => {
    const table = document.querySelector("table");
    const details = document.querySelector("details");
    if (!table || !details) return null;
    return table.compareDocumentPosition(details) &
      Node.DOCUMENT_POSITION_FOLLOWING
      ? "after"
      : "before";
  });
  expect(order).toBe("after");
});

test("the wording never accuses the company of an error", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/AAPL");
  await page
    .getByText("Revisions to previously reported figures (3)")
    .click();

  const section = page.locator("details", { hasText: "Revisions to" });
  await expect(section).toContainText("does not classify which");
  for (const word of ["restated", "error", "discrepancy", "correction"]) {
    await expect(section).not.toContainText(new RegExp(word, "i"));
  }
});

test("both filings are linked so the reader can check the claim", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");
  await page
    .getByText("Revisions to previously reported figures (3)")
    .click();

  const first = page.getByRole("link", { name: "First report" }).first();
  const latest = page.getByRole("link", { name: "Latest report" }).first();
  // Unpadded CIK, dashless accession — lib/edgar.ts owns both quirks.
  await expect(first).toHaveAttribute(
    "href",
    "https://www.sec.gov/Archives/edgar/data/320193/000004054524000027/",
  );
  await expect(latest).toHaveAttribute(
    "href",
    "https://www.sec.gov/Archives/edgar/data/320193/000004054526000008/",
  );
});

test("a filer with no revisions renders no disclosure at all", async ({
  page,
}) => {
  await mockApi(page);
  await page.route("**/api/financials/**", (route) =>
    route.fulfill({ json: { ...FINANCIALS, revisions: [] } }),
  );
  await page.goto("/company/AAPL");

  await expect(page.getByText("Annual metrics")).toBeVisible();
  await expect(page.getByText(/Revisions to previously reported/)).toHaveCount(
    0,
  );
});

/** roadmap 9.4 — where this filer's figures sit among every filer that tagged the same
 * concept for the same XBRL frame period. Rides in on the same /api/financials response. */

test("percentile ranks render under the metrics table for all three metrics", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  const ranks = page.locator("li", { hasText: "of 4,665 filers" });
  await expect(page.getByText("Rank among filers")).toBeVisible();
  await expect(ranks).toContainText("Revenue");
  await expect(ranks).toContainText("99.9th");
  await expect(page.getByText("of 5,638 filers")).toBeVisible();
  await expect(page.getByText("of 5,736 filers")).toBeVisible();
});

test("the ranking sits after the table and the revisions it follows", async ({
  page,
}) => {
  // Same exemption Revisions earned: it arrives in the metrics table's own response, so it
  // displaces nothing the table has not already displaced.
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Rank among filers")).toBeVisible();

  const order = await page.evaluate(() => {
    const details = document.querySelector("details");
    const heading = Array.from(document.querySelectorAll("h2")).find(
      (h) => h.textContent === "Rank among filers",
    );
    if (!details || !heading) return null;
    return details.compareDocumentPosition(heading) &
      Node.DOCUMENT_POSITION_FOLLOWING
      ? "after"
      : "before";
  });
  expect(order).toBe("after");
});

test("the caption admits what the population is and is not", async ({
  page,
}) => {
  // Both facts are load-bearing: a reader who assumes "all public companies" or an exact
  // fiscal-year match is reading the number as something it is not.
  await mockApi(page);
  await page.goto("/company/AAPL");

  const caption = page.getByText("not against all public companies");
  await expect(caption).toBeVisible();
  await expect(caption).toContainText("approximate calendar alignment");
  await expect(caption).toContainText("CY2025");
});

test("a percentile carries no direction colour", async ({ page }) => {
  // A percentile is a position, not a direction: positive/negative mean good and bad and
  // belong to Delta. The bar is decoration and every value it encodes is text beside it.
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Rank among filers")).toBeVisible();

  const colours = await page.evaluate(() => {
    const heading = Array.from(document.querySelectorAll("h2")).find(
      (h) => h.textContent === "Rank among filers",
    );
    const block = heading?.parentElement?.parentElement;
    return Array.from(block?.querySelectorAll("*") ?? []).map((el) =>
      getComputedStyle(el).color,
    );
  });
  // #2f5d3a positive, #a6300e negative.
  expect(colours).not.toContain("rgb(47, 93, 58)");
  expect(colours).not.toContain("rgb(166, 48, 14)");
});

test("no ranking renders for a filer absent from every population", async ({
  page,
}) => {
  await mockApi(page);
  await page.route("**/api/financials/**", (route) =>
    route.fulfill({ json: { ...FINANCIALS, percentiles: [] } }),
  );
  await page.goto("/company/AAPL");
  await expect(page.getByText("Annual metrics")).toBeVisible();
  await expect(page.getByText("Rank among filers")).toBeHidden();
});

test("the ranking does not overflow a 375px viewport", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Rank among filers")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBe(0);
});

test("an opened revision does not overflow a 375px viewport", async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await mockApi(page);
  await page.goto("/company/AAPL");
  await page
    .getByText("Revisions to previously reported figures (3)")
    .click();
  await expect(page.getByText("$67.95B → $35.35B")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBe(0);
});

/** roadmap 12.6. FY2025 is 25.0% FCF, 45.0% gross, 30.0% operating, 1.50× and 1.25×; FY2024
 * tags no current assets or liabilities, and FY2023 predates every ratio input. */
test("annual ratios derive from the same response and show dashes, never zeros", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Annual ratios")).toBeVisible();

  const table = page.locator("table", { hasText: "Current Ratio" });
  const row = (fy: string) => table.locator("tbody tr", { hasText: fy });
  await expect(row("2025").locator("td")).toHaveText([
    "2025",
    "$250.0M",
    "25.0%",
    "45.0%",
    "30.0%",
    "1.50×",
    "1.25×",
  ]);
  await expect(row("2024").locator("td").last()).toHaveText("—");
  await expect(row("2023").locator("td")).toHaveText(["2023", "—", "—", "—", "—", "—", "—"]);
  await expect(page.getByText("not debt over equity")).toBeVisible();
});

test("a filer with no ratio inputs renders no ratios table", async ({ page }) => {
  await mockApi(page);
  await page.route("**/api/financials/**", (route) =>
    route.fulfill({
      json: {
        ...FINANCIALS,
        years: FINANCIALS.years.map(({ fiscal_year, revenue, net_income, cash }) => ({
          fiscal_year,
          revenue,
          net_income,
          eps_diluted: null,
          operating_cash_flow: null,
          cash,
          total_assets: null,
          stockholders_equity: null,
        })),
      },
    }),
  );
  await page.goto("/company/AAPL");
  await expect(page.getByText("Annual metrics")).toBeVisible();
  await expect(page.getByText("Annual ratios")).toHaveCount(0);
});

test("the ratios table does not overflow a 375px viewport", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await mockApi(page);
  await page.goto("/company/AAPL");
  await expect(page.getByText("Annual ratios")).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBe(0);
});

/** roadmap 14.1 — a visible feed link and head autodiscovery, both on the API. */
test("company page links its Atom feed", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/AAPL");

  await expect(
    page.getByRole("link", { name: "Atom feed of new filings" }),
  ).toHaveAttribute("href", /\/api\/feeds\/AAPL\.atom$/);
  await expect(
    page.locator('head link[rel="alternate"][type="application/atom+xml"]'),
  ).toHaveAttribute("href", /\/api\/feeds\/AAPL\.atom$/);
});

test("the company feed link explains itself and can be copied", async ({
  page,
}) => {
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
  await mockApi(page);
  await page.goto("/company/AAPL");

  await expect(
    page.getByRole("link", { name: "Atom feed of new filings" }),
  ).toHaveAttribute("title", "Open in a feed reader to get new filings");
  await page.getByRole("button", { name: "Copy feed link" }).click();
  await expect(
    page.getByRole("button", { name: "Feed link copied" }),
  ).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toMatch(
    /\/api\/feeds\/AAPL\.atom$/,
  );
});

test("a lowercase URL still advertises the uppercase feed", async ({ page }) => {
  await mockApi(page);
  await page.goto("/company/aapl");
  await expect(
    page.locator('head link[rel="alternate"][type="application/atom+xml"]'),
  ).toHaveAttribute("href", /\/api\/feeds\/AAPL\.atom$/);
});

/** Each section fails and retries on its own. A flag, not a call count: Strict Mode's
 * dev server runs the page effect twice. */
test("a failed financials request retries in its own section", async ({ page }) => {
  await mockApi(page);
  let failing = true;
  await page.route("**/api/financials/**", (route) =>
    failing
      ? route.fulfill({ status: 502, json: { detail: "EDGAR down" } })
      : route.fulfill({ json: FINANCIALS }),
  );
  await page.goto("/company/AAPL");
  const section = page.getByRole("region", { name: "Financials" });
  await expect(section.getByRole("button", { name: "Retry" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Past Analyses" })).toBeVisible();

  failing = false;
  await section.getByRole("button", { name: "Retry" }).click();
  await expect(section.getByText("Annual ratios")).toBeVisible();
});

test("a failed history request retries in its own section", async ({ page }) => {
  await mockApi(page);
  let failing = true;
  await page.route("**/api/analysis*", (route) =>
    failing && route.request().method() === "GET"
      ? route.fulfill({ status: 502, json: { detail: "Database down" } })
      : route.fallback(),
  );
  await page.goto("/company/AAPL");
  const section = page.getByRole("region", { name: "Past analyses" });
  await expect(section.getByRole("button", { name: "Retry" })).toBeVisible();
  await expect(page.getByText("Annual ratios")).toBeVisible();

  failing = false;
  await section.getByRole("button", { name: "Retry" }).click();
  await expect(
    section.getByRole("link", { name: "10-Q filed May 2, 2026" }),
  ).toBeVisible();
});

/** roadmap 16.14 — one heading style, no repeated company column, rank tags as provenance. */

test("every section heading on the company page is an h2 in the section-header style", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/company/AAPL");
  // The last section to land, so the outline is complete.
  await expect(
    page.getByRole("heading", { name: "Pay Versus Performance" }),
  ).toBeVisible();

  const headings = await page.locator("main").evaluate((main) =>
    Array.from(main.querySelectorAll("h1, h2, h3, h4, h5, h6")).map((h) => ({
      level: h.tagName,
      text: h.textContent?.trim() ?? "",
      transform: getComputedStyle(h).textTransform,
      size: getComputedStyle(h).fontSize,
    })),
  );

  expect(headings[0]).toMatchObject({ level: "H1", text: "AAPL" });
  const sections = headings.slice(1);
  expect(sections.map((h) => h.text)).toEqual([
    "Financial Trend",
    "Annual metrics",
    "Annual ratios",
    "Rank among filers",
    "Recent Filings",
    "Past Analyses",
    "Recent Events",
    "Ask Across Filings",
    "Insider Activity",
    "Pay Versus Performance",
  ]);
  expect(new Set(sections.map((h) => h.level))).toEqual(new Set(["H2"]));
  expect(new Set(sections.map((h) => h.transform))).toEqual(new Set(["uppercase"]));
  expect(new Set(sections.map((h) => h.size)).size).toBe(1);
});

test("past analyses drop the company column and read newest filing first", async ({
  page,
}) => {
  await mockApi(page);
  // Analysis order, as the API returns it: the oldest filing was analyzed last.
  await page.route("**/api/analysis*", (route) =>
    route.request().method() === "GET"
      ? route.fulfill({
          json: {
            analyses: [
              { ...ANALYSIS, id: 3, form_type: "10-K", filing_date: "2025-10-31" },
              { ...ANALYSIS, id: 2, filing_date: "2026-01-30" },
              ANALYSIS,
            ],
            total: 3,
          },
        })
      : route.fallback(),
  );
  await page.goto("/company/AAPL");

  const section = page.getByRole("region", { name: "Past analyses" });
  await expect(section.getByRole("row")).toHaveCount(4);
  await expect(section.getByRole("columnheader")).toHaveText([
    "Type",
    "Filed",
    "Revenue",
    "Net income",
    "Analyzed",
  ]);
  await expect(section.getByText("Apple Inc.")).toHaveCount(0);
  await expect(section.locator('a[href^="/company/"]')).toHaveCount(0);

  const links = section.getByRole("link");
  await expect(links).toHaveText(["May 2, 2026", "Jan 30, 2026", "Oct 31, 2025"]);
  await links.nth(2).click();
  await expect(page).toHaveURL(/\/analysis\/3$/);
});

test("a rank names its XBRL tag as a quiet provenance line", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await mockApi(page);
  await page.goto("/company/AAPL");

  const tag = page.getByText(
    "tagged as RevenueFromContractWithCustomerExcludingAssessedTax",
  );
  await expect(tag).toBeVisible();
  const rank = page.locator("li", { hasText: "of 4,665 filers" }).getByText("99.9th");
  const size = (el: Element) => parseFloat(getComputedStyle(el).fontSize);
  expect(await tag.evaluate(size)).toBeLessThan(await rank.evaluate(size));

  const box = await tag.boundingBox();
  expect(box!.x + box!.width).toBeLessThanOrEqual(375);
});

test("a company with two tickers shows one history", async ({ page }) => {
  // GOOG and GOOGL are one company (CIK 1652044). A 10-K analyzed from /company/GOOG is
  // stored as GOOG; /company/GOOGL reads its history by CIK, so it lists there too and the
  // filing row opens it rather than offering to analyze it again.
  const GOOGL = { cik: "1652044", ticker: "GOOGL", name: "Alphabet Inc." };
  const FILING = {
    accession_number: "0001652044-26-000011",
    form_type: "10-K",
    filing_date: "2026-02-04",
    primary_document: "goog-20251231.htm",
    primary_doc_description: "10-K",
    items: [] as string[],
  };
  const STORED_AS_GOOG = {
    ...ANALYSIS,
    id: 7,
    accession_number: "000165204426000011",
    cik: GOOGL.cik,
    ticker: "GOOG",
    company_name: GOOGL.name,
    form_type: "10-K",
    filing_date: "2026-02-04",
  };
  await mockApi(page);
  await page.route("**/api/companies/search*", (route) =>
    route.fulfill({ json: [GOOGL] }),
  );
  await page.route("**/api/filings/**", (route) =>
    route.fulfill({ json: [FILING] }),
  );
  await page.route("**/api/analysis*", (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const cik = new URL(route.request().url()).searchParams.get("cik");
    const analyses = cik === GOOGL.cik ? [STORED_AS_GOOG] : [];
    return route.fulfill({ json: { analyses, total: analyses.length } });
  });
  await page.goto("/company/GOOGL");

  const section = page.getByRole("region", { name: "Past analyses" });
  await expect(section.getByRole("link", { name: "Feb 4, 2026" })).toBeVisible();
  await expect(
    page.getByRole("link", { name: "View analysis of 10-K filed Feb 4, 2026" }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: /^Analyze/ })).toHaveCount(0);
});
