<div align="center">

<img src="frontend/src/app/opengraph-image.png" alt="SECDigest" width="640">

# SECDigest

**Turn a 300-page SEC filing into a financial dashboard in under a minute.**

[![CI](https://github.com/eriklarson12/SECDigest/actions/workflows/ci.yml/badge.svg)](https://github.com/eriklarson12/SECDigest/actions/workflows/ci.yml)
[![Live demo](https://img.shields.io/badge/demo-secdigest.tech-A6300E)](https://secdigest.tech)
[![Tests](https://img.shields.io/badge/tests-1713%20passing-3E4A5C)](#development--testing)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Next.js](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white)](https://nextjs.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[**Live app →**](https://secdigest.tech) · [API health](https://secdigest-api-4cea35f62561.herokuapp.com/api/health) · [API docs](https://secdigest-api-4cea35f62561.herokuapp.com/docs)

</div>

---

Search a ticker, pick a 10-K or 10-Q, and SECDigest pulls the filing straight from SEC EDGAR, extracts the numbers and narrative with Google Gemini, and renders it as a financial dashboard: revenue and net income with YoY deltas, key risk factors, management guidance, a plain-English summary, and multi-year trend charts. You can also ask the filing questions in plain English and get answers cited back to the passages they came from.

Every analysis is cached permanently, so the app accumulates a searchable historical record. The whole stack runs on free tiers.

<img src="assets/dashboard.png" alt="SECDigest dashboard: Meta's 10-Q with revenue and net income, YoY deltas, and an eight-year XBRL trend chart" width="900">

## Features

- **Ticker search:** typeahead over the full SEC company list (10,000+ tickers), fully keyboard-navigable
- **Structured LLM extraction:** Gemini with a Pydantic-enforced JSON schema pulls revenue, net income, YoY changes, top risk factors, guidance, and a summary out of the raw filing
- **"Ask this filing":** retrieval-augmented Q&A over the filing's own text (pgvector), answered from the nearest excerpts with those excerpts shown as sources
- **"Ask across filings":** one question over a company's latest analyzed filings, with every claim attributed to a filing by form and date and every citation linking to that filing's analysis
- **Risk-factor drift:** each dashboard flags risks that are new versus the company's previous filing, and risks that were dropped
- **Company pages and comparison:** per-company trend history at `/company/{ticker}`, two companies side by side at `/compare?a=AAPL&b=MSFT`
- **Material events:** each company page lists its recent 8-K filings with the SEC item codes spelled out, so what happened between quarterly reports is readable at a glance
- **Earnings summaries:** an 8-K earnings release gets a Summarize button that turns the press release into two sentences and its key figures, each shown with the sentence it came from; a figure whose quote is not in the release is dropped, and the summary is stored for every later visitor
- **Red flags:** company and analysis pages surface an auditor change, a non-reliance notice, a late filing, going-concern doubt or a material weakness from the last three years, each linked to its source filing on EDGAR. Detected from SEC item codes and the filing's own wording, with no model call; with nothing detected, no panel appears
- **Revenue by segment and geography:** each analysis splits revenue by reportable segment and by region or country, read from the XBRL tags inside the filing it already downloaded, so it costs no extra request. A split appears only when its rows, corporate and reconciling items included, add up to the reported total
- **Insider activity:** each company page nets the open-market buys and sells in the Form 4s filed over the last 90 days and lists the latest trades, marking any scheduled in advance under a Rule 10b5-1 plan, each linked to its filing on EDGAR
- **Pay versus performance:** each company page shows the CEO pay table from the latest proxy, total pay and pay actually paid beside shareholder return, peer return and the company's own chosen measure, with net income taken from the 10-K rather than the proxy
- **Revised figures:** when a company reports a fiscal year again at a different number, its company page says so, links both filings, and names no cause: the XBRL payload cannot tell a reclassification from a correction
- **Rank against every filer:** each company page and the benchmark table place a figure among all SEC filers that tagged the same concept for the same period, roughly 5,600 of them for net income, read from one shared XBRL frames request rather than one per company
- **Peer benchmarking:** net, gross, operating, operating cash flow and free cash flow margins, liabilities to equity, current ratio, and three-year revenue CAGR, computed from XBRL and sortable by any column, at `/benchmark`. Each company page shows the same ratios year by year, with a dash where a filer does not report a figure (banks file no current assets) rather than a zero. Seed it from the companies you follow, or from one company's SEC industry code in a click, then drop any row you disagree with
- **Language drift:** each analysis shows how much of the filer's own wording carried over from its previous 10-K or 10-Q, and sets each changed passage beside the closest wording in that filing, in whole sentences, at no model cost
- **What changed:** `/analysis/{id}/changes` sets a filing against its prior 10-K or 10-Q on one page: headline figures for both periods, risks added and dropped, language drift, the 8-Ks filed in between, and figures the filing revised, with no model call
- **Language peers:** each analysis lists the filings whose wording sits nearest it, drawn from the corpus analyzed on the site, and hands the set straight to the benchmark table
- **Watchlist:** star companies (browser-local, no account), see when EDGAR has a filing newer than your latest analysis, and carry the list to another browser with a share link
- **Atom feeds:** every company page and every watchlist links a feed of new 10-K, 10-Q and 8-K filings, so a feed reader delivers new-filing alerts with no account and nothing stored on the server
- **Corpus by sector:** the homepage counts every stored analysis by the SEC review office that classified the filer, and the history page turns those counts into a picker that filters the table without dropping the filters already on it
- **Installable, and readable offline:** Chrome and Android offer to install it as an app; with no connection the watchlist still opens and lists the companies you follow, since they were never stored on a server to begin with
- **History and CSV export:** every analysis stored, paginated, and downloadable

<details>
<summary><b>Screenshot: risk drift and cited Q&A</b></summary>

<img src="assets/risk-drift-and-qa.png" alt="Key Risk Factors with new and dropped risks flagged against the prior filing, and a Q&A answer with its source excerpts" width="900">

</details>

## Engineering Highlights

A few problems that shaped the design:

- **Exact numbers where exactness is available.** LLMs misread financial tables, so no chart or table figure comes from the model. Annual and quarterly revenue and net income, diluted EPS, and operating cash flow all come from SEC's XBRL API. The LLM is reserved for what only it can do: summarizing narrative and identifying risks.
- **Token budgets, spent where they matter.** A 10-K can exceed the model's practical input budget, so filing text is truncated section-aware. Risk Factors and MD&A take priority over exhibits and boilerplate, putting the budget on the parts an analyst actually reads.
- **Two rate limits, two different responses.** The embedding API caps tokens-per-minute and requests-per-day, where a "request" is one text, not one HTTP call. The per-minute ceiling is paceable, so a rolling-window pacer smooths work under it; the daily ceiling is not, so hitting it raises a distinct error that stops the run cleanly.
- **Indexing that doesn't block the user.** Embedding a filing takes minutes, so `POST /api/analysis` embeds nothing synchronously; it returns immediately and hands off to a background task. The UI shows a fourth state beyond loading, empty, and error: partial. Q&A stays enabled throughout, because what's already indexed is already answerable.
- **A long wait that explains itself.** Analysis takes 10 to 60 seconds, and a silent spinner is indistinguishable from a hung request, so the endpoint streams its pipeline stages over Server-Sent Events. `EventSource` cannot issue a POST, so the stream is read off `fetch` directly, and a dropped stream falls back to the plain request once.
- **Units resolved out of band.** A filing declares "(in millions, except per share data)" once, in a header that vector search almost never returns. The scale governing the matched passage is looked up separately and surfaced with the answer, so `$11,133` isn't silently read as eleven thousand dollars.

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS v4, Recharts |
| Backend | Python 3.12, FastAPI, Pydantic v2, `httpx` |
| AI | Google Gemini (`google-genai` SDK) for extraction and Q&A; `gemini-embedding-001` for retrieval |
| Database | Supabase Postgres with pgvector |
| Data source | SEC EDGAR REST and XBRL APIs |
| Testing | pytest, pyright, Vitest, Playwright |
| Modeling | scikit-learn and XGBoost, trained offline in their own environment; the deployed backend imports neither |
| Observability | `prometheus-client` metrics; Prometheus and its alert rules run locally in Docker, tested with `promtool` |
| Infrastructure | Vercel (frontend), Heroku container dyno (backend), GitHub Actions CI |

## Architecture

```
┌──────────────┐      ┌───────────────┐      ┌─────────────────────┐
│   Next.js    │ ───► │    FastAPI    │ ───► │  SEC EDGAR          │
│   (Vercel)   │      │   (Heroku)    │ ───► │  Google Gemini      │
└──────────────┘      └───────────────┘ ───► │  Supabase + pgvector│
                                             └─────────────────────┘
```

A request for a filing is cache-first: the backend checks Supabase by accession number, and only on a miss does it fetch from EDGAR, truncate the text to a token budget weighted toward Risk Factors and MD&A, call Gemini with a response schema, and persist the result. Filing text is chunked and embedded in the background so Q&A becomes available while the dashboard is already usable.

## Getting Started

### Prerequisites

- Python 3.12+
- Node.js 22+
- A [Gemini API key](https://aistudio.google.com/apikey) (free, no card required)
- A [Supabase](https://supabase.com) project (free tier)

### Installation

```bash
git clone https://github.com/eriklarson12/SECDigest.git
cd SECDigest
```

**Database.** Create a Supabase project, open the SQL Editor, and run [`backend/schema.sql`](backend/schema.sql).

**Backend**

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # .venv\Scripts\activate on Windows
pip install -r requirements.txt
cp .env.example .env                                 # fill in your keys
uvicorn app.main:app --reload
```

**Frontend** (in a second terminal)

```bash
cd frontend
npm install
cp .env.local.example .env.local
npm run dev
```

### Usage

Open <http://localhost:3000>, search a ticker (`AAPL`), pick a filing, and hit **Analyze**. The first analysis of a filing takes 10 to 60 seconds; every view after that is served from cache.

Interactive API docs are at <http://localhost:8000/docs>.

## Configuration

Every value is an environment variable; nothing is hardcoded. Only the four marked required have no default.

<details>
<summary><b>Backend (<code>backend/.env</code>)</b>, 15 variables</summary>

| Variable | Required | Description |
|---|:--:|---|
| `GEMINI_API_KEY` | ✅ | From [AI Studio](https://aistudio.google.com/apikey) |
| `SUPABASE_URL` | ✅ | Project Settings → API → Project URL |
| `SUPABASE_KEY` | ✅ | Project Settings → API Keys → **secret key** (`sb_secret_…`). Server-only; never expose to the frontend |
| `SEC_USER_AGENT` | ✅ | Required by SEC fair-access policy, e.g. `SECDigest you@email.com` |
| `FRONTEND_URL` | | CORS origin (default `http://localhost:3000`) |
| `GEMINI_MODEL` | | Analysis model (default `gemini-3.6-flash`) |
| `GEMINI_FALLBACK_MODEL` | | Retried once when the primary model's quota is exhausted (default `gemini-3.5-flash-lite`) |
| `GEMINI_QA_MODEL` | | Model for "Ask this filing" (default `gemini-3.5-flash-lite`). Gemini meters requests per model, so Q&A draws on its own quota pool |
| `GEMINI_EMBED_MODEL` | | Embedding model (default `gemini-embedding-001`, 768 dims) |
| `MAX_FILING_CHARS` | | Filing text cap sent to the LLM (default `600000`, roughly 150K tokens) |
| `DAILY_ANALYSIS_CAP` | | Global analyses per day (default `200`) |
| `DAILY_EMBEDDING_CAP` | | Global Q&A embedding requests per day (default `950`). Metered per chunk, so this is roughly 5 to 8 filings and is the ceiling that binds first |
| `REVISION_MIN_DELTA_PCT` | | How large a re-reported figure's change must be to count as a revision (default `2.0` percent). Below it, the movement is rounding |
| `MAX_REQUEST_BYTES` | | Request body cap (default `10000`) |
| `LOG_FORMAT` | | `text` (default) or `json` for one-line structured logs carrying the request ID |
| `METRICS_TOKEN` | | Bearer token for `GET /metrics`. Unset (the default), the endpoint answers 404 |
| `LOSS_BASE_RATE_ENABLED` | | `false` (the default) keeps the stored net-loss base rates unserved: their endpoint answers 404 and no page reads them |

</details>

<details>
<summary><b>Frontend (<code>frontend/.env.local</code>)</b>, 3 variables</summary>

| Variable | Description |
|---|---|
| `NEXT_PUBLIC_API_URL` | Backend base URL, e.g. `http://localhost:8000/api` |
| `NEXT_PUBLIC_SITE_URL` | Public origin of the site (default `http://localhost:3000`), used for `robots.txt`, `sitemap.xml`, and social card URLs |
| `NEXT_PUBLIC_UMAMI_WEBSITE_ID` | Optional. Umami website ID for product events; unset, no third-party script loads. Pageviews and Core Web Vitals go to Vercel Analytics on Vercel builds |

</details>

## Development & Testing

```bash
# Backend: 949 tests, type check, dependency audit
cd backend
pip install -r requirements.txt -r requirements-dev.txt
pytest
npx pyright
pip-audit -r requirements.txt

# Frontend: 435 unit tests, 329 E2E tests
cd frontend
npm test          # Vitest
npm run test:e2e  # Playwright (API mocked)
npm run lint
npm run build
npm run lhci     # Lighthouse budgets against a production build
```

The E2E suite runs an axe-core audit of every page and fails the build on any serious or critical WCAG 2.1 A/AA violation. GitHub Actions runs all of the above on every push and pull request, plus a dependency audit (`audit-ci`, failing on high severity, with each allowlisted advisory justified in `frontend/audit-ci.jsonc`) and a Lighthouse pass with performance, accessibility, and layout-stability budgets. Dependabot proposes weekly dependency updates, and gitleaks scans for secrets as a pre-commit hook (`pre-commit install`).

The frontend's API types are checked against the backend rather than kept in step by hand. CI generates TypeScript from FastAPI's OpenAPI schema and fails the build when the hand-written interfaces in `src/lib/types.ts` no longer match it, so a renamed or newly nullable field cannot reach production by type-checking on both sides. Run it locally with `python -m scripts.dump_openapi ../frontend/openapi.json` from `backend`, then `npm run contract` from `frontend`. After CI passes on `main`, a second workflow waits for the Heroku release and fails if production's `/openapi.json` differs from the schema that commit produced, naming each missing, extra or changed route and model. That catches a release Heroku skips while CI is green.

The backend exports Prometheus metrics for request latency by route, EDGAR requests by outcome, Gemini calls and the analysis cache. `backend/observability/README.md` runs Prometheus against a local backend and tests the alert rules, and `backend/loadtest/README.md` records a load run measured with it.

<details>
<summary><b>Maintenance scripts</b>: backfilling Q&A chunks, red flags and revenue breakdowns, running the evals, training the net-loss model, load testing</summary>

Filings analyzed before Q&A shipped, or whose indexing a restart cut short, can be indexed in place without re-running the LLM:

```bash
cd backend
python -m scripts.backfill_chunks --dry-run   # preview
python -m scripts.backfill_chunks --limit 5
```

Analyses stored before red flags shipped can be scanned for going-concern and material-weakness language, one EDGAR download per filing and no LLM call:

```bash
cd backend
python -m scripts.backfill_flags --dry-run    # preview what each row would get
python -m scripts.backfill_flags
```

Analyses stored before revenue breakdowns shipped can be read the same way, one EDGAR download per filing and no LLM call. Only rows never read are touched; `--all` rereads every row:

```bash
cd backend
python -m scripts.backfill_segments --dry-run    # preview what each row would get
python -m scripts.backfill_segments
```

The extraction eval (see [Extraction accuracy](#extraction-accuracy)) sits outside the test suite because it spends real LLM quota:

```bash
cd backend
python -m evals.eval_extraction run            # ~10 LLM calls, then scores and writes the report
python -m evals.eval_extraction run --resume   # reuse what already succeeded; only re-spend the rest
python -m evals.eval_extraction score          # re-score a saved run against XBRL (free)
```

The Q&A eval (see [Q&A groundedness](#qa-groundedness)) splits the same way, with one extra step: retrieval needs a local corpus, built once because embeddings are metered per chunk.

```bash
cd backend
python -m evals.eval_qa build-corpus           # chunk and embed 4 filings, once (~759 embeddings)
python -m evals.eval_qa check-golden           # verify every retrieval label is present (free)
python -m evals.eval_qa run                    # 1 embedding + 1 LLM call per question
python -m evals.eval_qa score                  # re-score a saved run (free, no corpus, no network)
```

Both `score` commands also rewrite `frontend/src/data/eval-history.json`, the run history the evals page is built from. Commit it with the run artifact: CI fails when it does not match a re-score.

The net-loss model (see [Net-loss base rate](#net-loss-base-rate)) trains in its own virtual environment, so CI and the dyno never install scikit-learn or XGBoost. It reads SEC's annual XBRL frames through the same paced client as the app, about 150 requests on a cold cache:

```bash
cd backend
python3.12 -m venv ml/.venv
ml/.venv/bin/pip install -r requirements.txt -r ml/requirements.txt
python -m ml.dataset count net_income          # filers per annual frame (any metric)
ml/.venv/bin/python -m ml.train                # fit, score, write ml/results/<date>.json
ml/.venv/bin/python -m ml.score --dry-run      # score the latest year with that model; drop --dry-run to store it
```

`ml.train` rewrites the same history file. Commit both; a backend test fails when they disagree. `ml.score` refits the same model and refuses to store anything unless the refit reproduces the newest committed run.

Load testing runs against a local server, never against production. The runbook, the profile, and the measured results are in [`backend/loadtest/README.md`](backend/loadtest/README.md):

```bash
cd backend
pip install -r loadtest/requirements.txt
python -m loadtest.warm                        # fill the filings cache first
locust -f loadtest/locustfile.py --headless -u 50 -r 10 -t 60s --host http://localhost:8000
python -m loadtest.burst --target api                 # concurrency curve on the database path
```

The app icons and the link cards are rendered from one set of design tokens, never drawn by hand:

```bash
cd frontend
npm run icons                                  # PWA icons, 192 and 512 plus a maskable variant
npm run cards                                  # the link-unfurl card
```

</details>

## API Reference

<details>
<summary><b>Twenty-four endpoints</b>: health, company and filing lookup, industry classification, XBRL financials, Atom feeds, analysis, cited Q&A, indexing, metrics</summary>

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/health` | Liveness check |
| `GET` | `/api/companies/search?q=` | Ticker/name typeahead |
| `GET` | `/api/companies/{cik}/profile` | The filer's SEC industry classification (SIC code and review office) |
| `GET` | `/api/companies/{cik}/peers` | Listed companies filed under the same SEC industry code, largest first |
| `GET` | `/api/companies/{cik}/insiders` | Open-market insider buys and sells from Form 4s filed in the last 90 days, with the net |
| `GET` | `/api/companies/{cik}/pay` | CEO pay against shareholder return from the latest proxy's tagged pay-versus-performance table |
| `GET` | `/api/companies/{cik}/earnings` | Stored earnings-release summaries for a company, newest first |
| `POST` | `/api/companies/{cik}/earnings/{accession}` | Summarize one 8-K item 2.02 earnings release (generated once, then served from the database) |
| `GET` | `/api/companies/{cik}/ask-scope` | The company's indexed filings a cross-filing question would search |
| `POST` | `/api/companies/{cik}/ask` | Ask a question across the company's latest indexed filings: cited answer, each excerpt labelled with its filing |
| `GET` | `/api/filings/{cik}` | Recent filings, filtered by form type |
| `GET` | `/api/financials/{cik}` | Exact annual and quarterly figures from SEC XBRL |
| `GET` | `/api/feeds/{ticker}.atom` | Atom feed of a company's latest 10-K, 10-Q and 8-K filings, amendments included |
| `GET` | `/api/feeds/watchlist.atom?tickers=` | The same feed merged across up to 20 tickers; unknown tickers are dropped |
| `POST` | `/api/analysis` | Analyze a filing: cache-first, then EDGAR → Gemini → Supabase. Streams stage progress as Server-Sent Events when the client sends `Accept: text/event-stream` |
| `GET` | `/api/analysis` | List analyses, optional CIK (one company across all its tickers), ticker, SEC industry code and SEC review office filters, a `q` search (ticker prefix or company name), and pagination |
| `GET` | `/api/analysis/sectors` | Stored analyses counted by SEC review office, across the whole corpus |
| `GET` | `/api/analysis/{id}` | Single analysis |
| `POST` | `/api/analysis/{id}/ask` | Ask a question about the filing: vector search → cited answer |
| `GET` | `/api/analysis/{id}/index-status` | Q&A indexing progress for a filing |
| `GET` | `/api/analysis/{id}/similar` | Filings whose language sits nearest this one's, ranked over stored embeddings |
| `GET` | `/api/analysis/{id}/drift` | Share of this filing's wording carried over from the prior same-form filing, plus its most changed passages |
| `POST` | `/api/analysis/{id}/reindex` | Re-run Q&A indexing for a filing whose index is missing or incomplete, resuming from the chunks already stored |
| `GET` | `/metrics` | Prometheus metrics, with `Authorization: Bearer $METRICS_TOKEN`; a 404 without it or when the token is unset |

</details>

Every `/api` endpoint is per-IP rate limited and advertises the limit in `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset`; a 429 carries `Retry-After`. Analysis endpoints additionally share a global daily cap.

## Extraction accuracy

The LLM reads revenue and net income out of a filing's prose. SEC publishes what the filer *tagged* for the same period in XBRL. That makes free, authoritative ground truth available for exactly the numbers the model extracts, with no labelling required, so extraction accuracy is measured rather than assumed.

`backend/evals/` scores the real pipeline (section-aware truncation and all) against XBRL across a golden set of ten diverse 10-Ks: mega-cap tech, a bank, a retailer, two companies posting net losses. A figure counts correct within ±1%. Misses are classified rather than just counted: `scale` (the filing said "in thousands" and the model didn't apply it), `sign`, or `period` (it read the comparative column). Classifying them is what turns a percentage into something actionable.

<!-- ACCURACY_TABLE -->

| Run | Model | Filings | Fields scored | Correct |
|---|---|---|---|---|
| 2026-08-14 | `gemini-3.6-flash` | 10 | 40 | 100.0% |

<!-- /ACCURACY_TABLE -->

The eval splits into `run`, the only step that spends LLM quota, and `score`, which is free and re-runnable against saved extractions. Ground truth is pinned in the repo: a restatement would otherwise silently move a months-old baseline, and CI has to score without reaching the network. Every push re-scores the saved runs against that pin and fails the build if accuracy falls below the committed floor, or if any field that was correct stops being correct. A candidate model can be measured the same way before it is adopted. Every committed run is charted at [secdigest.tech/evals](https://secdigest.tech/evals).

## Q&A groundedness

Extraction accuracy is checkable against XBRL. The Q&A half has no such oracle, and it is the half where a regression hides: a wrong number in a chart contradicts the chart beside it, while a wrong number in a paragraph of prose looks exactly like a right one. So the claim measured here is narrower and checkable without labels, which is groundedness, meaning every figure the answer states appears in the excerpts the model was given.

`backend/evals/eval_qa.py` runs the real retrieval path over 41 questions across six 10-Ks, then checks each numeric literal in the answer against the retrieved text. A figure is **verbatim** when the excerpts contain it, **computed** when it is one arithmetic step from two verbatim figures (deriving a YoY percentage is the model doing its job), and **unsupported** otherwise. Figures echoed from the question are excluded. Six of the questions are deliberately unanswerable from a 10-K, which turns hallucination into something with a number attached. Six, one of them unanswerable, are asked across a company's two latest 10-Ks through the same retrieval rule the app runs, and the report counts how many of those answers cite both filings.

<!-- GROUNDEDNESS_TABLE -->

| Run | Model | Questions | Grounded | Refused | Retrieval hit @6 |
|---|---|---|---|---|---|
| 2026-10-10 | `gemini-3.5-flash-lite` | 41 | 100.0% | 100.0% | 91.4% |

<!-- /GROUNDEDNESS_TABLE -->

Also reported: retrieval hit rate at 1, 3 and 6 against a hand-labelled target phrase per question, and citation precision, which is how many of the six returned excerpts the answer actually drew on. A source counts as used when the answer prints one of its distinctive figures, shares an eight-word run with it, or has a sentence whose closest excerpt it is by embedding similarity. The similarity floor is the 99th percentile of sentences scored against excerpts retrieved for other questions, fixed before the metric was first computed. Same split as the extraction eval, and further: `run` needs a locally built corpus and real quota, while `score` needs neither the corpus nor the network, because the artifact stores every chunk the model saw. Every push re-scores it and fails the build below the committed floors. The full run history, metric by metric, is at [secdigest.tech/evals](https://secdigest.tech/evals).

## Net-loss base rate

Whether a filer reports a net loss next year is known for every past year, so a forecast of it can be backtested honestly. `backend/ml/` builds one row per filer per year from SEC's annual XBRL frames: net, gross, operating and cash-flow margins, revenue growth and size, this year's and last year's loss, and a flag for every missing input. The label is a net loss the following year. The split is by year, never at random, because one company appears in many years: train on 2011 to 2020, early-stop on 2021 to 2022, score on 2023 to 2024.

Three models are scored on the same 11,292 held-out rows, about half of which reported a loss the next year. The run of 2026-11-20:

| Model | PR-AUC | Brier |
|---|---|---|
| Persistence (a loss this year predicts one next year) | 0.787 | 0.158 |
| Logistic regression (scikit-learn) | 0.890 | 0.120 |
| XGBoost | 0.902 | 0.115 |

Persistence is the bar, and it is a high one: a loss repeated 84.5% of the time. Both fitted models beat it, and XGBoost beat logistic regression on both measures by a narrow margin. The calibration table by predicted-probability decile is at [secdigest.tech/evals](https://secdigest.tech/evals). Two limits apply. Frames carry each figure's latest filed value, so a later revision reaches back into the features, which is mild lookahead. And a filer that stops filing leaves the population, so the models never see the companies that failed outright. No score is shown anywhere in the app.

## Deployment

Live at **[secdigest.tech](https://secdigest.tech)** on a $0 infrastructure budget.

- **Backend → Heroku**, container stack: the root `heroku.yml` builds `backend/Dockerfile`. Pinned to **one dyno, one worker**, because the embedding rate limiter is process-local by design.
- **Frontend → Vercel**, with Root Directory set to `frontend/` and `NEXT_PUBLIC_API_URL` pointed at the backend.
- Set `FRONTEND_URL` on the backend to the frontend's origin to close the CORS loop.

## Limitations

- **Free-tier LLM quotas.** Gemini's free limits shift and are enforced per model. The analyze endpoint is rate limited and returns a friendly 503 when quota is exhausted. Note that free-tier prompts may be used for training. Filings are public, but this also covers questions typed into "Ask this filing".
- **Q&A coverage ramps up.** Indexing runs for minutes after an analysis, and the daily embedding budget covers roughly 5 to 8 filings, so a busy day defers the rest until quota resets. Prioritizing Risk Factors and MD&A also means Q&A answers narrative questions well but rarely retrieves figures from statement tables; the XBRL charts cover those.
- **Background indexing doesn't survive a restart.** A deploy leaves a filing partially indexed, so the Ask card reports how many passages it actually has and offers to finish the job, resuming from stored progress. Persisting a job queue would mean infrastructure this project deliberately doesn't have.
- **Single-period LLM extraction.** Each analysis stores one period plus YoY change; multi-year trends come from XBRL instead.
- **Supabase free tier pauses** after roughly 7 days of inactivity. A scheduled GitHub Actions job pings a database backed endpoint twice a week to keep the project awake.

## License

Released under the [MIT License](LICENSE).

---

Built by [Erik Larson](https://github.com/eriklarson12). Not investment advice. Always verify figures against the original filing, linked from every dashboard.
