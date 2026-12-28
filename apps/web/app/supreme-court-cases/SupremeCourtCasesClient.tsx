'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import CourtCaseCard from '../../components/CourtCaseCard';
import { Cluster, Judge } from '../../types/types';
import { useInfiniteScroll } from '../../hooks/useInfiniteScroll';
import LoadingIndicator from '../../components/ui/LoadingIndicator';
import { Select, SelectTrigger, SelectValue, SelectContent, SelectItem } from "@/components/ui/select";
import { DatePicker } from '@/components/ui/date-picker';
import {
  FilterToolbar,
  type FilterChip,
} from "@/components/listing/FilterToolbar";
import { FilterPopover } from "@/components/listing/FilterPopover";
import { getSupremeCourtCasesPage } from '@/services/judiciary';
import { parseCalendarDate, toCalendarDateString } from '@/utils/calendarDate';

type SupremeCourtCasesClientProps = {
  initialClusters: Cluster[];
  judges: Judge[];
};

export default function SupremeCourtCasesClient({ initialClusters, judges }: SupremeCourtCasesClientProps) {
  const router = useRouter();
  const searchParams = useSearchParams();

  // Get query parameters
  const currentSearchQuery = searchParams.get('search') || '';
  const currentJudgeId = searchParams.get('judge_id') || '';
  const currentStartDate = searchParams.get('start_date') || '';
  const currentEndDate = searchParams.get('end_date') || '';
  const currentSortOrder = searchParams.get('sort_order') || 'desc';

  // State variables
  const [clusters, setClusters] = useState<Cluster[]>(initialClusters);
  const [loading, setLoading] = useState(false);
  const [searchQuery, setSearchQuery] = useState(currentSearchQuery);
  const [judgeId, setJudgeId] = useState(currentJudgeId);
  const [selectedJudge, setSelectedJudge] = useState<Judge | null>(
    judges.find((judge) => String(judge.id) === currentJudgeId) ?? null,
  );
  const [startDate, setStartDate] = useState<Date | undefined>(
    parseCalendarDate(currentStartDate),
  );
  const [endDate, setEndDate] = useState<Date | undefined>(
    parseCalendarDate(currentEndDate),
  );
  const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>(currentSortOrder === 'asc' ? 'asc' : 'desc');
  const [initialLoadComplete, setInitialLoadComplete] = useState(true);
  const isFirstFilterEffect = useRef(true);

  const fetchClusters = useCallback(async (page: number) => {
    if (page === 1) {
      setClusters([]);
    }

    try {
      const data = await getSupremeCourtCasesPage({
        search: searchQuery || undefined,
        judgeId: judgeId || undefined,
        startDate: startDate && toCalendarDateString(startDate),
        endDate: endDate && toCalendarDateString(endDate),
        sortOrder,
      }, page);

      // Update clusters state
      if (page === 1) {
        setClusters(data || []);
      } else {
        setClusters(prevClusters => [...prevClusters, ...(data || [])]);
      }

      // Return whether there are more items to load
      return data.length === 50;
    } catch (error) {
      console.error('Error fetching clusters:', error);
      return false;
    } finally {
      setLoading(false);
      setInitialLoadComplete(true);
    }
  }, [judgeId, searchQuery, startDate, endDate, sortOrder]);

  // Set up infinite scrolling
  const { loading: loadingMore, sentinelRef, reset: resetScroll } = useInfiniteScroll(
    fetchClusters,
    { enabled: initialLoadComplete }
  );

  // Reset scroll and fetch initial data when filters change
  useEffect(() => {
    if (isFirstFilterEffect.current) {
      isFirstFilterEffect.current = false;
      return;
    }
    setLoading(true);
    resetScroll(true);

    // Update URL query params
    const params = new URLSearchParams();
    if (searchQuery) params.set('search', searchQuery);
    if (judgeId) params.set('judge_id', judgeId);
    if (startDate) params.set('start_date', toCalendarDateString(startDate));
    if (endDate) params.set('end_date', toCalendarDateString(endDate));
    if (sortOrder !== 'desc') params.set('sort_order', sortOrder);

    const queryString = params.toString();
    router.push(`/supreme-court-cases${queryString ? `?${queryString}` : ''}`, { scroll: false });
    // resetScroll is intentionally omitted: the hook recreates it as pagination advances.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchQuery, judgeId, startDate, endDate, sortOrder, router]);

  const handleSearchChange = (value: string) => {
    setSearchQuery(value);
  };

  const handleStartDateChange = (date: Date | undefined) => {
    setStartDate(date);
  };

  const handleEndDateChange = (date: Date | undefined) => {
    setEndDate(date);
  };

  const handleSortOrderChange = (value: string) => {
    setSortOrder(value as 'asc' | 'desc');
  };

  const handleJudgeChange = (value: string) => {
    setJudgeId(value);
    const selectedJudgeId = value;
    setSelectedJudge(judges.find(j => j.id.toString() === selectedJudgeId) || null);
  };

  const clearFilters = () => {
    setSearchQuery('');
    setStartDate(undefined);
    setEndDate(undefined);
    setSortOrder('desc');
    setJudgeId('');
    setSelectedJudge(null);
  };

  // Individual clear handlers
  const clearSearchQueryFilter = () => setSearchQuery('');
  const clearJudgeFilter = () => {
    setJudgeId('');
    setSelectedJudge(null);
  };
  const clearStartDateFilter = () => setStartDate(undefined);
  const clearEndDateFilter = () => setEndDate(undefined);
  const clearSortOrderFilter = () => setSortOrder('desc');

  const appliedFilterCount =
    (judgeId ? 1 : 0) + (startDate ? 1 : 0) + (endDate ? 1 : 0);

  const activeFilters: FilterChip[] = [];

  if (searchQuery) {
    activeFilters.push({
      id: 'search',
      label: `Search: ${searchQuery}`,
      onRemove: clearSearchQueryFilter,
    });
  }

  if (judgeId) {
    activeFilters.push({
      id: 'judge',
      label: `Justice: ${
        selectedJudge?.full_name ||
        judges.find((judge) => judge.id.toString() === judgeId)?.full_name ||
        'Selected judge'
      }`,
      onRemove: clearJudgeFilter,
    });
  }

  if (startDate) {
    activeFilters.push({
      id: 'start',
      label: `From: ${startDate.toLocaleDateString()}`,
      onRemove: clearStartDateFilter,
    });
  }

  if (endDate) {
    activeFilters.push({
      id: 'end',
      label: `To: ${endDate.toLocaleDateString()}`,
      onRemove: clearEndDateFilter,
    });
  }

  if (sortOrder !== 'desc') {
    activeFilters.push({
      id: 'sort',
      label: `Sort: ${sortOrder === 'asc' ? 'Oldest first' : 'Newest first'}`,
      onRemove: clearSortOrderFilter,
    });
  }

  const toolbarActions = (
    <>
      <FilterPopover count={appliedFilterCount}>
        <div className="space-y-4">
          <div className="space-y-2">
            <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Justice
            </p>
            <Select value={judgeId} onValueChange={handleJudgeChange}>
              <SelectTrigger>
                <SelectValue placeholder="All justices" />
              </SelectTrigger>
              <SelectContent>
                {judges.map((judge) => (
                  <SelectItem key={judge.id} value={judge.id.toString()}>
                    {judge.full_name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-2">
            <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Date decided
            </p>
            <div className="grid grid-cols-2 gap-2">
              <DatePicker
                date={startDate}
                setDate={handleStartDateChange}
                placeholder="Start date"
              />
              <DatePicker
                date={endDate}
                setDate={handleEndDateChange}
                placeholder="End date"
              />
            </div>
          </div>
        </div>
      </FilterPopover>
      <Select value={sortOrder} onValueChange={handleSortOrderChange}>
        <SelectTrigger className="h-10 w-[240px] text-sm">
          <SelectValue placeholder="Sort by date..." />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="desc">Newest first</SelectItem>
          <SelectItem value="asc">Oldest first</SelectItem>
        </SelectContent>
      </Select>
    </>
  );

  return (
    <div className="container mx-auto px-4 py-8">
      <h1 className="text-3xl font-bold mb-2">Supreme Court cases</h1>
      <p className="text-muted-foreground text-sm mb-6">Explore cases, authored opinions, and participating justices.</p>

      <FilterToolbar
        searchValue={searchQuery}
        onSearchChange={handleSearchChange}
        searchLabel="Search cases"
        searchPlaceholder="Search by name or citation..."
        helperText="Use a keyword, then refine by judge, time period, or sort order."
        actions={toolbarActions}
        activeFilters={activeFilters}
        clearAll={clearFilters}
        className="mb-8"
      />

      {loading && clusters.length === 0 ? (
        <div className="flex justify-center items-center h-64">
          <LoadingIndicator size="large" />
        </div>
      ) : (
        <>
          <p className="mb-4">Showing {clusters.length} cases</p>
          {clusters.length > 0 ? (
            <>
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
                {clusters.map((cluster) => (
                  <CourtCaseCard key={cluster.id} cluster={cluster} />
                ))}
              </div>

              {/* Sentinel element for infinite scrolling */}
              <div ref={sentinelRef} className="h-4 mt-4"></div>

              {/* Loading indicator for more items */}
              {loadingMore && <LoadingIndicator size="medium" />}
            </>
          ) : (
            <div className="rounded-xl border border-dashed border-border bg-muted/20 px-6 py-12 text-center text-sm text-muted-foreground">
              No cases match these filters. Try broadening your search.
            </div>
          )}
        </>
      )}
    </div>
  );
}
