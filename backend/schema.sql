-- SECDigest database schema (Supabase Postgres)
-- Apply by pasting into the Supabase SQL Editor, or:
--   psql "$SUPABASE_DB_URL" -f backend/schema.sql

CREATE TABLE analyses (
    id                        BIGSERIAL PRIMARY KEY,
    accession_number          TEXT NOT NULL UNIQUE,
    cik                       TEXT NOT NULL,
    ticker                    TEXT NOT NULL,
    company_name              TEXT NOT NULL,
    form_type                 TEXT NOT NULL,
    filing_date               DATE,
    revenue_current           DOUBLE PRECISION,
    revenue_yoy_change_pct    DOUBLE PRECISION,
    net_income_current        DOUBLE PRECISION,
    net_income_yoy_change_pct DOUBLE PRECISION,
    risk_factors              JSONB NOT NULL DEFAULT '[]',
    management_guidance       TEXT,
    summary                   TEXT,
    -- Chunks the filing text splits into. Written at analysis time so index coverage
    -- survives a dyno restart; without it a partial index reports itself complete.
    chunks_expected           INTEGER,
    -- The filer's SEC classification, copied from the submissions feed at analysis time.
    -- TEXT, not INTEGER: SIC codes are zero-padded four-character identifiers ('0700'
    -- is Agricultural Services) and 0700 -> 700 is a different code. All three are
    -- independently absent for roughly a quarter of listed filers.
    sic                       TEXT,
    sic_description           TEXT,
    owner_org                 TEXT,
    -- Going-concern and material-weakness flags read from the full filing text at analysis
    -- time (roadmap 12.4). Event flags (8-K 4.01/4.02, NT filings) are never stored.
    flags                     JSONB NOT NULL DEFAULT '[]',
    -- Revenue by segment and geography, read from the filing's inline XBRL (roadmap 12.8).
    -- NULL means never computed; a breakdown whose splits are both null means computed, none.
    segments                  JSONB,
    -- The Gemini model that wrote the row (roadmap 19.10): the quota fallback is a weaker one, and
    -- a row is cached forever. NULL: analyzed before 2026-12, model unknown.
    model                     TEXT,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_analyses_ticker     ON analyses(ticker);
CREATE INDEX idx_analyses_created_at ON analyses(created_at DESC);
CREATE INDEX idx_analyses_sic        ON analyses(sic);
ALTER TABLE analyses ENABLE ROW LEVEL SECURITY;  -- no policies: only the backend's secret key (service_role) can touch it

-- "Ask this filing" Q&A: filing text chunked and embedded for vector search
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE filing_chunks (
    id               BIGSERIAL PRIMARY KEY,
    accession_number TEXT NOT NULL,
    chunk_index      INTEGER NOT NULL,
    content          TEXT NOT NULL,
    embedding        VECTOR(768),
    UNIQUE (accession_number, chunk_index)
);
CREATE INDEX idx_chunks_accession ON filing_chunks(accession_number);
-- No ivfflat index: search is always scoped to one filing (a few hundred chunks), so an
-- exact scan is both faster and more accurate than an approximate index.
ALTER TABLE filing_chunks ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only

CREATE OR REPLACE FUNCTION match_chunks(p_accession TEXT, p_embedding VECTOR(768), p_k INT)
RETURNS TABLE (chunk_index INT, content TEXT, similarity FLOAT)
LANGUAGE sql STABLE AS $$
  -- Columns must be alias-qualified: bare `chunk_index` / `content` would be
  -- ambiguous against the RETURNS TABLE output names.
  SELECT c.chunk_index, c.content, 1 - (c.embedding <=> p_embedding)
  FROM filing_chunks c
  WHERE c.accession_number = p_accession
  ORDER BY c.embedding <=> p_embedding
  LIMIT p_k;
$$;
-- CREATE FUNCTION grants EXECUTE to PUBLIC, so revoking per-role is not enough
REVOKE EXECUTE ON FUNCTION match_chunks(TEXT, VECTOR(768), INT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION match_chunks(TEXT, VECTOR(768), INT) TO service_role;

-- match_chunks is SECURITY INVOKER, so it reads the table as the *caller*.
-- Without these the backend gets "permission denied for table filing_chunks".
-- (service_role has BYPASSRLS, so the deny-all RLS above still blocks anon.)
GRANT SELECT, INSERT ON TABLE public.filing_chunks TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.filing_chunks_id_seq TO service_role;

-- Language peers (roadmap 9.1): one centroid per filing, averaged over the chunk embeddings
-- above. Nothing new is embedded -- this is the Q&A corpus read a second way.

CREATE TABLE filing_vectors (
    accession_number TEXT PRIMARY KEY,
    centroid         VECTOR(768) NOT NULL,
    -- Chunks the centroid averages. Compared against the filing's stored chunk count to
    -- tell a current centroid from one predating a reindex.
    chunks           INTEGER NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- No ivfflat index here either, for a different reason than filing_chunks above: that scan is
-- narrow because it is scoped to one filing, this one is narrow because the whole corpus is a
-- few hundred rows. An ivfflat probe list small enough to suit that size costs recall and buys
-- nothing. Revisit past roughly 50k filings, not before.
-- Centroids are stored unnormalized on purpose: `<=>` is cosine distance, which normalizes at
-- comparison time, and the chunk vectors' own norms span under 3% (measured 2026-09-06), so a
-- plain mean cannot skew the ordering. Do not add a normalization step.
ALTER TABLE filing_vectors ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only

-- Recomputes one filing's centroid from its stored chunks, entirely server-side. The backend
-- never reads an embedding back over the wire: PostgREST renders VECTOR as a JSON string, and a
-- filing's chunks are ~1.4 MB of them. Deriving the value from the table rather than from a
-- caller's memory also makes this idempotent, so the index hook, /reindex and the backfill script
-- can share one path -- and matters because embeddings.index_filing(resume=True) only ever holds
-- the tail of a resumed filing.
CREATE OR REPLACE FUNCTION upsert_filing_vector(p_accession TEXT)
RETURNS INTEGER LANGUAGE plpgsql AS $$
DECLARE n INTEGER;
BEGIN
  INSERT INTO filing_vectors (accession_number, centroid, chunks)
  SELECT c.accession_number, AVG(c.embedding), COUNT(*)::INT
  FROM filing_chunks c
  WHERE c.accession_number = p_accession AND c.embedding IS NOT NULL
  GROUP BY c.accession_number
  ON CONFLICT (accession_number) DO UPDATE
    SET centroid = EXCLUDED.centroid, chunks = EXCLUDED.chunks, created_at = NOW()
  -- Alias-qualified: bare `chunks` reads as the excluded row's column here.
  RETURNING filing_vectors.chunks INTO n;
  -- A filing with no chunks yields no source row, so nothing is inserted and n stays NULL.
  RETURN COALESCE(n, 0);
END $$;

REVOKE EXECUTE ON FUNCTION upsert_filing_vector(TEXT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION upsert_filing_vector(TEXT) TO service_role;

-- Filings whose language sits nearest this one's. Two exclusions, and they are different rules:
-- `a.cik <> s.cik` drops the subject's *own* filings, which are each other's nearest neighbour by
-- a wide margin; DISTINCT ON (cik) then keeps one filing per *peer*, because 15 of 57 companies
-- have more than one analysis stored and without it 31% of subjects saw a company listed twice
-- (measured 2026-09-06). cik is stored unpadded and one ticker maps to one cik, so the plain
-- string comparison holds -- EDGAR's padding is inconsistent across surfaces (docs/edgar.md) but
-- this column is ours.
CREATE OR REPLACE FUNCTION match_companies(p_accession TEXT, p_k INT)
RETURNS TABLE (
  analysis_id      BIGINT,
  accession_number TEXT,
  ticker           TEXT,
  company_name     TEXT,
  form_type        TEXT,
  filing_date      DATE,
  sic              TEXT,
  sic_description  TEXT,
  similarity       FLOAT,
  pool             INT
)
LANGUAGE sql STABLE AS $$
  WITH subject AS (
    SELECT v.centroid AS centroid, a.cik AS cik
    FROM filing_vectors v
    JOIN analyses a ON a.accession_number = v.accession_number
    WHERE v.accession_number = p_accession
  ),
  candidates AS (
    -- Columns must be alias-qualified throughout: bare `ticker` / `similarity` would be
    -- ambiguous against the RETURNS TABLE output names.
    SELECT a.id AS id, a.accession_number AS accession_number, a.ticker AS ticker,
           a.company_name AS company_name, a.form_type AS form_type,
           a.filing_date AS filing_date, a.sic AS sic, a.sic_description AS sic_description,
           a.cik AS cik, 1 - (v.centroid <=> s.centroid) AS sim
    FROM filing_vectors v
    JOIN analyses a ON a.accession_number = v.accession_number
    CROSS JOIN subject s
    WHERE a.cik <> s.cik
  ),
  best AS (
    SELECT DISTINCT ON (c.cik) c.* FROM candidates c ORDER BY c.cik, c.sim DESC
  )
  -- `pool` counts companies, not filings: after the de-dup above that is what the ranking chose
  -- among, and it is what the card's caption names.
  SELECT b.id, b.accession_number, b.ticker, b.company_name, b.form_type, b.filing_date,
         b.sic, b.sic_description, b.sim, (SELECT COUNT(*)::INT FROM best)
  FROM best b
  ORDER BY b.sim DESC
  LIMIT p_k;
$$;

REVOKE EXECUTE ON FUNCTION match_companies(TEXT, INT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION match_companies(TEXT, INT) TO service_role;

-- Both functions are SECURITY INVOKER, so they read their tables as the caller (see match_chunks).
-- No sequence grant: filing_vectors is keyed on accession_number, not a BIGSERIAL.
GRANT SELECT, INSERT, UPDATE ON TABLE public.filing_vectors TO service_role;
GRANT SELECT ON TABLE public.analyses TO service_role;

-- Language drift (roadmap 12.1): each chunk of the newer filing with its best match in the
-- older one. An exact scan: two filings are a few hundred chunks each, and an approximate
-- index would miss exactly the near-copies this measures. Returns no content; the backend
-- reads text only for the few chunks that fall under the novelty threshold.
CREATE OR REPLACE FUNCTION filing_drift(p_new TEXT, p_old TEXT)
RETURNS TABLE (chunk_index INT, max_similarity FLOAT)
LANGUAGE sql STABLE AS $$
  -- Alias-qualified throughout: bare `chunk_index` is ambiguous against the output name.
  SELECT n.chunk_index, 1 - nearest.distance
  FROM filing_chunks n
  CROSS JOIN LATERAL (
    SELECT o.embedding <=> n.embedding AS distance
    FROM filing_chunks o
    WHERE o.accession_number = p_old AND o.embedding IS NOT NULL
    ORDER BY o.embedding <=> n.embedding
    LIMIT 1
  ) nearest
  WHERE n.accession_number = p_new AND n.embedding IS NOT NULL
  ORDER BY n.chunk_index;
$$;

REVOKE EXECUTE ON FUNCTION filing_drift(TEXT, TEXT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION filing_drift(TEXT, TEXT) TO service_role;
-- No table grant: filing_chunks already grants SELECT to service_role (see match_chunks).

-- Ask across a company's filings (roadmap 13.2). "Indexed" is the per-filing ask's test:
-- at least one chunk stored, so a partially indexed filing counts. cik is stored unpadded.
CREATE INDEX idx_analyses_cik ON analyses(cik);

CREATE OR REPLACE FUNCTION company_indexed_filings(p_cik TEXT, p_limit INT)
RETURNS TABLE (analysis_id BIGINT, accession_number TEXT, form_type TEXT, filing_date DATE)
LANGUAGE sql STABLE AS $$
  SELECT a.id, a.accession_number, a.form_type, a.filing_date
  FROM analyses a
  WHERE a.cik = p_cik
    AND EXISTS (SELECT 1 FROM filing_chunks c WHERE c.accession_number = a.accession_number)
  ORDER BY a.filing_date DESC NULLS LAST, a.id DESC
  LIMIT p_limit;
$$;

REVOKE EXECUTE ON FUNCTION company_indexed_filings(TEXT, INT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION company_indexed_filings(TEXT, INT) TO service_role;

-- The best p_per_filing chunks of each of the company's latest p_filings indexed filings.
-- The final top K is picked in Python (services/retrieval.select_balanced), so the Q&A
-- eval runs the same selection rule. An exact scan: six filings are a few thousand rows.
CREATE OR REPLACE FUNCTION match_company_chunks(
    p_cik TEXT, p_embedding VECTOR(768), p_per_filing INT, p_filings INT)
RETURNS TABLE (accession_number TEXT, chunk_index INT, content TEXT, similarity FLOAT)
LANGUAGE sql STABLE AS $$
  -- Alias-qualified throughout: the output names collide with filing_chunks' columns.
  SELECT r.accession_number, r.chunk_index, r.content, 1 - r.distance
  FROM (
    SELECT c.accession_number, c.chunk_index, c.content,
           c.embedding <=> p_embedding AS distance,
           ROW_NUMBER() OVER (
             PARTITION BY c.accession_number ORDER BY c.embedding <=> p_embedding
           ) AS rank_in_filing
    FROM filing_chunks c
    JOIN company_indexed_filings(p_cik, p_filings) f
      ON f.accession_number = c.accession_number
    WHERE c.embedding IS NOT NULL
  ) r
  WHERE r.rank_in_filing <= p_per_filing
  ORDER BY r.distance;
$$;

REVOKE EXECUTE ON FUNCTION match_company_chunks(TEXT, VECTOR(768), INT, INT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION match_company_chunks(TEXT, VECTOR(768), INT, INT) TO service_role;
-- No table grant: analyses and filing_chunks already grant SELECT to service_role.

-- Global daily LLM budget (roadmap 3.3). In-memory before this, so a Heroku dyno
-- cycle reset the counter and the real cap ran to roughly 2x DAILY_ANALYSIS_CAP.
CREATE TABLE daily_usage (day DATE PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0);
ALTER TABLE daily_usage ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only

-- Increments and checks in one statement, so concurrent requests cannot both
-- sneak under the cap the way two reads of an in-process counter could.
CREATE OR REPLACE FUNCTION increment_daily_usage(p_day DATE, p_cap INTEGER)
RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE new_count INTEGER;
BEGIN
  INSERT INTO daily_usage (day, count) VALUES (p_day, 1)
  ON CONFLICT (day) DO UPDATE SET count = daily_usage.count + 1
  -- Alias-qualified: bare `count` reads as the aggregate, not the column.
  RETURNING daily_usage.count INTO new_count;
  RETURN new_count <= p_cap;
END $$;

-- Same grant rules as match_chunks above: CREATE FUNCTION grants EXECUTE to
-- PUBLIC, and a SECURITY INVOKER function touches the table as its caller.
REVOKE EXECUTE ON FUNCTION increment_daily_usage(DATE, INTEGER) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION increment_daily_usage(DATE, INTEGER) TO service_role;
GRANT SELECT, INSERT, UPDATE ON TABLE public.daily_usage TO service_role;

-- Daily embedding-request budget. Gemini meters embeddings per *text*, not per HTTP call, so one
-- analysis spends 1 unit of daily_usage but 50-330 of this one — the analysis cap cannot protect it.
-- Reserved before each batch, so a filing that cannot finish is deferred rather than half-indexed.
CREATE TABLE embedding_usage (day DATE PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0);
ALTER TABLE embedding_usage ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only

-- Reserves p_amount and reports whether it fit, in one statement (see increment_daily_usage).
-- A refused reservation still counts: the day's budget is spent either way, and the overcount
-- is discarded at midnight.
CREATE OR REPLACE FUNCTION increment_embedding_usage(p_day DATE, p_cap INTEGER, p_amount INTEGER)
RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE new_count INTEGER;
BEGIN
  INSERT INTO embedding_usage (day, count) VALUES (p_day, p_amount)
  ON CONFLICT (day) DO UPDATE SET count = embedding_usage.count + p_amount
  RETURNING embedding_usage.count INTO new_count;
  RETURN new_count <= p_cap;
END $$;

REVOKE EXECUTE ON FUNCTION increment_embedding_usage(DATE, INTEGER, INTEGER) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION increment_embedding_usage(DATE, INTEGER, INTEGER) TO service_role;
GRANT SELECT, INSERT, UPDATE ON TABLE public.embedding_usage TO service_role;

-- Earnings-release summaries (roadmap 15.3): one per 8-K item 2.02 release, generated on request
-- and kept forever, like analyses. accession_number is dashless and cik unpadded, as there.
-- figures holds only those whose quote was found in the release text.
CREATE TABLE earnings_summaries (
    accession_number TEXT PRIMARY KEY,
    cik              TEXT NOT NULL,
    document         TEXT NOT NULL,
    summary          TEXT NOT NULL,
    figures          JSONB NOT NULL DEFAULT '[]',
    model            TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_earnings_cik ON earnings_summaries(cik);
ALTER TABLE earnings_summaries ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only
GRANT SELECT, INSERT ON TABLE public.earnings_summaries TO service_role;

-- Net-loss base rates (roadmap 17.3): one row per company, written once a year by the offline
-- `ml.score` and only read by the dyno, which never loads a model. cik is unpadded.
-- probability is the chance of a net loss in calendar_year + 1; model_run dates the
-- ml/results run whose backtest describes the model. DELETE is for `ml.score`, which drops
-- rows scored from an earlier calendar year.
CREATE TABLE loss_base_rates (
    cik            TEXT PRIMARY KEY,
    calendar_year  INTEGER NOT NULL,
    probability    DOUBLE PRECISION NOT NULL CHECK (probability >= 0 AND probability <= 1),
    model_run      DATE NOT NULL,
    scored_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE loss_base_rates ENABLE ROW LEVEL SECURITY;  -- deny-all, backend only
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.loss_base_rates TO service_role;

-- --- Migration for databases created before the two features above ---------
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS chunks_expected INTEGER;
-- Backfill it from stored chunk counts where the index is known complete:
--   UPDATE analyses a SET chunks_expected = c.n FROM (
--     SELECT accession_number, COUNT(*) AS n FROM filing_chunks GROUP BY accession_number
--   ) c WHERE c.accession_number = a.accession_number AND a.chunks_expected IS NULL;
-- Rows left NULL report as "complete" while any chunk exists, matching the old behaviour;
-- scripts/backfill_chunks.py recomputes the true total from the filing text.

-- --- Migration for databases created before industry classification (roadmap 8.1) ----
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS sic             TEXT;
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS sic_description TEXT;
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS owner_org       TEXT;
-- CREATE INDEX IF NOT EXISTS idx_analyses_sic ON analyses(sic);
-- There is nothing already in the database to derive these from — the classification
-- lives only in EDGAR's submissions feed. Populate stored rows with:
--   cd backend && .venv/bin/python -m scripts.backfill_sic --dry-run
--   cd backend && .venv/bin/python -m scripts.backfill_sic
-- Rows left NULL simply render without an industry badge.

-- --- Migration for databases created before language peers (roadmap 9.1) -------------
-- Run the `filing_vectors` block above in the SQL Editor: the CREATE TABLE, both
-- CREATE OR REPLACE FUNCTIONs, and all six REVOKE/GRANT statements. Then check
-- pgvector is new enough to average a vector (0.5.0+; Supabase is well past it):
--   select vector_dims(avg(embedding)) from (select embedding from filing_chunks limit 10) s;
-- expects 768. Then sanity-check both functions against an accession that does not exist:
--   select upsert_filing_vector('nosuch');        -- 0, no error
--   select * from match_companies('nosuch', 5);   -- zero rows, no error
-- Populate centroids for stored analyses (pure database work, no EDGAR or Gemini quota):
--   cd backend && .venv/bin/python -m scripts.backfill_vectors --dry-run
--   cd backend && .venv/bin/python -m scripts.backfill_vectors
-- A filing whose index is incomplete is skipped, so it never contributes a centroid built
-- from part of its language; scripts/backfill_chunks.py completes it first.
-- Filings without a centroid simply render the card's empty state.

-- --- Migration for databases created before language drift (roadmap 12.1) ------------
-- Run the `filing_drift` block above in the SQL Editor: the CREATE OR REPLACE FUNCTION and
-- its REVOKE/GRANT pair. Then sanity-check it against accessions that do not exist:
--   select * from filing_drift('nosuch', 'nosuch');   -- zero rows, no error
-- Nothing to backfill: it reads chunks already stored for Q&A.

-- --- Migration for databases created before red flags (roadmap 12.4) -------------------
-- Run BEFORE deploying the code: the pipeline writes `flags`, and an unknown column makes
-- POST /api/analysis fail with 500 (docs/deployment.md).
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS flags JSONB NOT NULL DEFAULT '[]';
-- NOTIFY pgrst, 'reload schema';
-- Stored rows start at '[]', which reads as "nothing detected". Scan them from EDGAR (no
-- Gemini quota, one throttled fetch per analysis):
--   cd backend && .venv/bin/python -m scripts.backfill_flags --dry-run
--   cd backend && .venv/bin/python -m scripts.backfill_flags

-- --- Migration for databases created before revenue breakdowns (roadmap 12.8) -----------
-- Run BEFORE deploying the code: the pipeline writes `segments`, and an unknown column makes
-- POST /api/analysis fail with 500 (docs/deployment.md).
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS segments JSONB;
-- NOTIFY pgrst, 'reload schema';
-- Stored rows start NULL, which reads as "not computed" and renders nothing. Read them from
-- EDGAR (no Gemini quota, one throttled fetch per analysis, NULL rows only):
--   cd backend && .venv/bin/python -m scripts.backfill_segments --dry-run
--   cd backend && .venv/bin/python -m scripts.backfill_segments

-- --- Migration for databases created before ask across filings (roadmap 13.2) ----------
-- Run BEFORE deploying the code: POST /api/companies/{cik}/ask and GET .../ask-scope call
-- both functions, and a missing one makes every request fail with 502.
-- Run the block after filing_drift above in the SQL Editor: the index, both CREATE OR
-- REPLACE FUNCTIONs and their REVOKE/GRANT pairs. Then:
--   NOTIFY pgrst, 'reload schema';
--   select * from company_indexed_filings('nosuch', 6);   -- zero rows, no error
--   select * from match_company_chunks('nosuch', array_fill(0, array[768])::vector, 3, 6);
--                                                         -- zero rows, no error
-- Nothing to backfill: it reads analyses and chunks already stored.

-- --- Migration for databases created before earnings summaries (roadmap 15.3) ----------
-- Run BEFORE deploying the code: GET /api/companies/{cik}/earnings reads the table on every
-- company page load and 502s without it, and POST .../earnings/{accession} fails to store.
-- Run the earnings_summaries block above in the SQL Editor: the table, its index, RLS and the
-- grant. Then:
--   NOTIFY pgrst, 'reload schema';
-- and verify through PostgREST, which must answer [] rather than PGRST205:
--   curl -s "$SUPABASE_URL/rest/v1/earnings_summaries?select=accession_number&limit=1" \
--     -H "apikey: $SUPABASE_KEY" -H "Authorization: Bearer $SUPABASE_KEY"
-- Nothing to backfill: summaries are generated on request.

-- --- Migration for databases created before net-loss base rates (roadmap 17.3) ----------
-- Nothing reads the table until LOSS_BASE_RATE_ENABLED is true, so it can ship before or after
-- the code. Run the loss_base_rates block above in the SQL Editor: the table, RLS and the grant.
-- Then:
--   NOTIFY pgrst, 'reload schema';
-- and verify through PostgREST, which must answer [] rather than PGRST205:
--   curl -s "$SUPABASE_URL/rest/v1/loss_base_rates?select=cik&limit=1" \
--     -H "apikey: $SUPABASE_KEY" -H "Authorization: Bearer $SUPABASE_KEY"
-- Fill it from backend/ (needs ml/.venv; no Gemini quota, EDGAR only for missing frames):
--   ml/.venv/bin/python -m ml.score --dry-run
--   ml/.venv/bin/python -m ml.score

-- --- Migration for databases created before analyses recorded their model (roadmap 19.10) ---
-- Run BEFORE deploying the code: an insert naming a missing column fails, after the LLM call.
-- ALTER TABLE analyses ADD COLUMN IF NOT EXISTS model TEXT;  -- NULL: analyzed before 2026-12, model unknown
-- NOTIFY pgrst, 'reload schema';
-- Nothing to backfill: no older row says which model answered.
