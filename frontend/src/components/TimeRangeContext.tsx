import { createContext, useContext, useState, type ReactNode } from 'react';

export type TimeRangeKey = '5m' | '15m' | '1h' | '6h' | '24h' | '7d' | '30d' | '90d';

export interface TimeRange {
  key: TimeRangeKey;
  label: string;
  ms: number;
}

export const TIME_RANGES: TimeRange[] = [
  { key: '5m',  label: '5m',  ms: 5 * 60 * 1000 },
  { key: '15m', label: '15m', ms: 15 * 60 * 1000 },
  { key: '1h',  label: '1h',  ms: 60 * 60 * 1000 },
  { key: '6h',  label: '6h',  ms: 6 * 60 * 60 * 1000 },
  { key: '24h', label: '24h', ms: 24 * 60 * 60 * 1000 },
  { key: '7d',  label: '7d',  ms: 7 * 24 * 60 * 60 * 1000 },
  { key: '30d', label: '30d', ms: 30 * 24 * 60 * 60 * 1000 },
  { key: '90d', label: '90d', ms: 90 * 24 * 60 * 60 * 1000 },
];

interface TimeRangeContextValue {
  range: TimeRange;
  setRange: (r: TimeRange) => void;
  since: () => number;
  sinceISO: () => string;
  cluster: string;
  setCluster: (c: string) => void;
  clusters: string[];
  setClusters: (c: string[]) => void;
}

const DEFAULT: TimeRange = { key: '1h', label: '1h', ms: 60 * 60 * 1000 };

const Ctx = createContext<TimeRangeContextValue>({
  range: DEFAULT,
  setRange: () => {},
  since: () => Date.now() - DEFAULT.ms,
  sinceISO: () => new Date(Date.now() - DEFAULT.ms).toISOString(),
  cluster: '',
  setCluster: () => {},
  clusters: [],
  setClusters: () => {},
});

export function TimeRangeProvider({ children }: { children: ReactNode }) {
  const [range, setRange] = useState<TimeRange>(DEFAULT);
  const [cluster, setCluster] = useState('');
  const [clusters, setClusters] = useState<string[]>([]);
  const since = () => Date.now() - range.ms;
  const sinceISO = () => new Date(since()).toISOString();
  return (
    <Ctx.Provider value={{ range, setRange, since, sinceISO, cluster, setCluster, clusters, setClusters }}>
      {children}
    </Ctx.Provider>
  );
}

export function useTimeRange() {
  return useContext(Ctx);
}

export function TimeRangePicker() {
  const { range, setRange } = useTimeRange();
  return (
    <div className="flex gap-0.5 bg-[#1a1a1a] rounded-lg p-0.5">
      {TIME_RANGES.map(r => (
        <button
          key={r.key}
          onClick={() => setRange(r)}
          className={`px-2.5 py-1 rounded text-xs font-medium transition ${
            range.key === r.key
              ? 'bg-white/15 text-white'
              : 'text-[#6A6E73] hover:text-white'
          }`}
        >
          {r.label}
        </button>
      ))}
    </div>
  );
}

export function ClusterPicker() {
  const { cluster, setCluster, clusters } = useTimeRange();
  if (clusters.length === 0) return null;
  return (
    <div className="flex gap-0.5 bg-[#1a1a1a] rounded-lg p-0.5">
      <button
        onClick={() => setCluster('')}
        className={`px-2.5 py-1 rounded text-xs font-medium transition ${
          !cluster ? 'bg-[#EE0000] text-white' : 'text-[#6A6E73] hover:text-white'
        }`}
      >
        All
      </button>
      {clusters.map(c => (
        <button
          key={c}
          onClick={() => setCluster(cluster === c ? '' : c)}
          className={`px-2.5 py-1 rounded text-xs font-medium transition ${
            cluster === c ? 'bg-[#EE0000] text-white' : 'text-[#6A6E73] hover:text-white'
          }`}
        >
          {c}
        </button>
      ))}
    </div>
  );
}
