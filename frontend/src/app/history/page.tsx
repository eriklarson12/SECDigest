"use client";

import {
  Suspense,
  useCallback,
  useEffect,
  useReducer,
  useRef,
  useState,
} from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Download } from "lucide-react";
import { track } from "@/lib/analytics";
import { getSectorCounts, listAnalyses } from "@/lib/api";
import { downloadCsv } from "@/lib/csv";
import {
  formatIndustry,
  formatSector,
  UNCLASSIFIED_SECTOR,
} from "@/lib/format";
import { historyReducer, INITIAL_HISTORY, PAGE_SIZE } from "@/lib/historyList";
import { withParam } from "@/lib/query";
import type { SectorCountsResponse } from "@/lib/types";
import AnalysisHistory from "@/components/AnalysisHistory";
import Button from "@/components/Button";
import ErrorState from "@/components/ErrorState";
import SectorPicker from "@/components/SectorPicker";
import { SkeletonTableRows } from "@/components/Skeleton";

const SIC_RE = /^\d{1,4}$/;
// Review offices are free text ("06 Technology", "International Corp Fin"), so the only
// thing to check is the backend's own bound. Nothing read from here is ever rendered.
const OWNER_ORG_MAX = 64;
// Mirrors `_Q_RE` and the 40-char bound on `q` in backend/app/routers/analysis.py. Input
// outside it filters nothing rather than drawing a 422.
const FILTER_RE = /^[A-Za-z0-9 .&-]+$/;
const FILTER_MAX = 40;

function parseFilter(raw: string): string | undefined {
  const text = raw.trim().replace(/\s+/g, " ");
  return text && text.length <= FILTER_MAX && FILTER_RE.test(text)
    ? text
    : undefined;
}

function HistoryContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  // Arrives from the industry line on an analysis or company page. A hand-edited
  // junk value degrades to the unfiltered page rather than a 422 from the backend.
  const rawSic = searchParams.get("sic");
  const sic = rawSic && SIC_RE.test(rawSic) ? rawSic : null;
  // From the sector line on the homepage (roadmap 8.5).
  const rawOwnerOrg = searchParams.get("owner_org");
  const ownerOrg =
    rawOwnerOrg && rawOwnerOrg.length <= OWNER_ORG_MAX ? rawOwnerOrg : null;

  const [list, dispatch] = useReducer(historyReducer, INITIAL_HISTORY);
  const {
    analyses,
    total,
    hasMore,
    loading,
    loadingMore,
    error,
    sectors,
    sicLabel,
    sectorLabel,
  } = list;
  // Issued once per mount and reused. The picker sits above the table, so resolving it
  // separately would push a painted table down; holding the promise lets every later
  // filter change await something already settled and still commit once.
  const sectorsRef = useRef<Promise<SectorCountsResponse | null> | null>(null);
  const [filterInput, setFilterInput] = useState("");
  // A ticker prefix or part of a company name, sent as `q`.
  const [filter, setFilter] = useState<string | undefined>(undefined);
  // The effect below fetches on a URL-filter change and must carry the text filter
  // with it; reading `filter` there would make the effect refire on every text change
  // too, which `commitFilter` already handles.
  const filterRef = useRef<string | undefined>(undefined);
  const debounceRef = useRef<ReturnType<typeof setTimeout>>(undefined);
  // Bumped by every page-one fetch. A response carrying an older value is dropped, so a slow
  // reply to a superseded filter, or a Load more issued before it, never lands on the new list.
  const generationRef = useRef(0);

  const fetchPage = useCallback(
    (
      textFilter: string | undefined,
      sicFilter: string | null,
      officeFilter: string | null,
    ) => {
      const generation = ++generationRef.current;
      // The sectors call is caught inside the `all`, so a failing aggregate costs the
      // picker and never the rows.
      sectorsRef.current ??= getSectorCounts().catch(() => null);
      Promise.all([
        listAnalyses({
          limit: PAGE_SIZE,
          sic: sicFilter ?? undefined,
          ownerOrg: officeFilter ?? undefined,
          q: textFilter,
        }),
        sectorsRef.current,
      ])
        .then(([page, counts]) => {
          if (generation !== generationRef.current) return;
          dispatch({
            type: "pageLoaded",
            page,
            sectors: counts?.sectors ?? null,
            sic: sicFilter,
            ownerOrg: officeFilter,
          });
        })
        .catch((e) => {
          if (generation !== generationRef.current) return;
          dispatch({
            type: "pageFailed",
            message: e instanceof Error ? e.message : "Failed to load history",
          });
        });
    },
    [],
  );

  // Owns every param-driven fetch, including the first load. Handlers that change a URL
  // filter navigate and leave the fetch to this; handlers that only change the text filter
  // fetch directly. Splitting it that way is what keeps a clear from fetching twice.
  useEffect(() => {
    fetchPage(filterRef.current, sic, ownerOrg);
  }, [fetchPage, sic, ownerOrg]);

  // Cleanup only — the filter fetch itself is always triggered from an event handler.
  useEffect(() => {
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, []);

  function retry() {
    dispatch({ type: "reload" });
    fetchPage(filter, sic, ownerOrg);
  }

  // Click-handler driven; errors never clear rows already on screen
  function loadMore() {
    const generation = generationRef.current;
    dispatch({ type: "moreStarted" });
    listAnalyses({
      limit: PAGE_SIZE,
      offset: analyses.length,
      sic: sic ?? undefined,
      ownerOrg: ownerOrg ?? undefined,
      q: filter,
    })
      // A dropped response still releases the spinner: the button stays hidden while it is
      // set, so no newer Load more can be in flight.
      .then((res) =>
        dispatch(
          generation === generationRef.current
            ? { type: "moreLoaded", analyses: res.analyses }
            : { type: "moreDropped" },
        ),
      )
      .catch((e) =>
        dispatch(
          generation === generationRef.current
            ? {
                type: "moreFailed",
                message: e instanceof Error ? e.message : "Failed to load more",
              }
            : { type: "moreDropped" },
        ),
      );
  }

  function commitFilter(raw: string) {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    const next = parseFilter(raw);
    setFilter(next);
    filterRef.current = next;
    dispatch({ type: "reload" });
    fetchPage(next, sic, ownerOrg);
  }

  function handleFilterChange(value: string) {
    setFilterInput(value);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => commitFilter(value), 300);
  }

  function handleFilterKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Enter") {
      e.preventDefault();
      commitFilter(filterInput);
    }
  }

  /** Drops one param and keeps the rest — with two URL filters, clearing either one by
   * navigating to a bare /history would silently clear the other as well. The picker
   * sets a param through the same helper, for the same reason. */
  function clearParam(key: string) {
    dispatch({ type: "reload" });
    // The param change is the fetch trigger — a reload must not restore the filter.
    router.replace(withParam("/history", searchParams, key, null), {
      scroll: false,
    });
  }

  function clearAllFilters() {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    setFilterInput("");
    setFilter(undefined);
    filterRef.current = undefined;
    dispatch({ type: "reload" });
    if (sic || ownerOrg) {
      router.replace("/history", { scroll: false });
    } else {
      fetchPage(undefined, null, null);
    }
  }

  // From the rows, never from the URL: the link carries only the code, and every stored
  // analysis of that code carries the same description.
  const industry = sic
    ? (formatIndustry(
        sic,
        sicLabel?.code === sic ? sicLabel.description : null,
      ) ?? undefined)
    : undefined;
  // The unclassified bucket has no row to read a name off — its rows are exactly the ones
  // with no office — so it renders the app's own constant rather than the URL's word.
  const sector = !ownerOrg
    ? undefined
    : ownerOrg === UNCLASSIFIED_SECTOR
      ? formatSector(null)
      : sectorLabel?.raw === ownerOrg
        ? sectorLabel.name
        : undefined;
  const filterLabel =
    [filter && `"${filter}"`, industry, sector].filter(Boolean).join(" · ") ||
    undefined;

  function exportCsv() {
    track("history_csv_export", { rows: analyses.length });
    downloadCsv(analyses);
  }

  const clearButtonClass =
    "ml-1 cursor-pointer underline transition-colors duration-150 hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary";

  return (
    <div>
      <div className="mb-6 flex items-center justify-between">
        <h1 className="text-2xl text-text">All analyses</h1>
        {!loading && analyses.length > 0 && (
          <Button icon={Download} onClick={exportCsv}>
            Export CSV
          </Button>
        )}
      </div>
      <div className="mb-4">
        <input
          type="text"
          value={filterInput}
          onChange={(e) => handleFilterChange(e.target.value)}
          onKeyDown={handleFilterKeyDown}
          placeholder="Filter by ticker or company"
          aria-label="Filter by ticker or company"
          className="h-11 w-full border-0 border-b border-text bg-transparent px-1 text-text placeholder:text-muted focus:outline-none focus-visible:ring-2 focus-visible:ring-primary sm:w-64"
        />
      </div>
      <SectorPicker sectors={sectors} active={ownerOrg} params={searchParams} />
      {(industry || sector || filter) && (
        <div className="mb-4 font-sans text-2xs text-muted">
          {industry && (
            <p data-testid="active-sic-filter">
              Filtered to {industry}{" "}
              <button
                onClick={() => clearParam("sic")}
                className={clearButtonClass}
              >
                Clear
              </button>
            </p>
          )}
          {sector && (
            <p data-testid="active-sector-filter">
              Filtered to {sector}{" "}
              <button
                onClick={() => clearParam("owner_org")}
                className={clearButtonClass}
              >
                Clear
              </button>
            </p>
          )}
          {!loading && (
            <p className="tabular-nums" data-testid="filter-count">
              {total} {total === 1 ? "analysis" : "analyses"}
            </p>
          )}
        </div>
      )}
      {loading ? (
        <SkeletonTableRows rows={6} />
      ) : error && analyses.length === 0 ? (
        <ErrorState message={error} onRetry={retry} inset="page" />
      ) : (
        <div>
          <AnalysisHistory
            analyses={analyses}
            filterLabel={filterLabel}
            onClearFilter={clearAllFilters}
          />
          {loadingMore && (
            <div className="mt-3">
              <SkeletonTableRows rows={3} />
            </div>
          )}
          {error && analyses.length > 0 && !loadingMore && (
            <ErrorState message={error} onRetry={loadMore} inset="inline" />
          )}
          {hasMore && !loadingMore && !error && (
            <div className="mt-6 text-center">
              <Button variant="secondary" onClick={loadMore}>
                Load more
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// useSearchParams requires a Suspense boundary in the App Router
export default function HistoryPage() {
  return (
    <Suspense fallback={<SkeletonTableRows rows={6} />}>
      <HistoryContent />
    </Suspense>
  );
}
