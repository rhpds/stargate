/**
 * Cluster RAG for the Overview page.
 *
 * The backend already grades every cluster (`status` + `issues` in
 * `cli/scheduler.py:cluster_snapshot_status`). The page used to ignore that
 * verdict and colour from `health_rate` alone, which produced a fleet that
 * looked calmer than the backend said it was: on 2026-12-10 the API reported
 * 5 warnings / 3 healthy while the page drew 7 green / 1 amber.
 *
 * Two rules, both from that discrepancy:
 *
 * 1. `status` is a *floor*, not a hint. `error`/`critical` force red,
 *    `warning` forces at least amber. A cluster the backend calls warning can
 *    never render green.
 * 2. A missing `health_rate` is amber, never 100. The old `?? 100` turned
 *    "we have no measurement" into "perfectly healthy", which is the same
 *    inversion the backend fix removed.
 *
 * Thresholds are those the page already used (>= 90% green, >= 70% amber) and
 * are unchanged here — this module only stops the two signals disagreeing.
 */

export type Rag = 'green' | 'amber' | 'red';

export interface ClusterRag {
  name: string;
  rag: Rag;
  detail?: string;
}

/** The subset of a cluster scan this function reads. */
export interface ClusterInput {
  name?: string;
  cluster?: string;
  health_rate?: number | null;
  avg_cpu_pct?: number | null;
  status?: string | null;
}

const SEVERITY: Record<Rag, number> = { green: 0, amber: 1, red: 2 };

/** The lowest RAG the backend's `status` allows, or null if it says nothing. */
function statusFloor(status?: string | null): Rag | null {
  switch ((status ?? '').toLowerCase()) {
    case 'error':
    case 'critical':
      return 'red';
    case 'warning':
      return 'amber';
    default:
      return null;
  }
}

function worse(a: Rag, b: Rag): Rag {
  return SEVERITY[b] > SEVERITY[a] ? b : a;
}

export function clusterRag(cluster: ClusterInput): ClusterRag {
  const name = cluster.name || cluster.cluster || '?';
  const rate = cluster.health_rate;
  const measured = typeof rate === 'number' && Number.isFinite(rate);
  const status = (cluster.status ?? '').toLowerCase();
  const floor = statusFloor(cluster.status);

  let rag: Rag;
  let detail: string;

  if (!measured) {
    // No measurement is not a good measurement.
    rag = 'amber';
    detail = floor === 'red' ? status || 'no health data' : 'no health data';
  } else if (rate >= 90 && (cluster.avg_cpu_pct ?? 0) < 80) {
    rag = 'green';
    detail = `${Math.round(rate)}% healthy`;
  } else if (rate >= 90) {
    // A healthy rate under capacity pressure: the rate is not the reason, so
    // say what is rather than "100% healthy" beside an amber dot.
    rag = 'amber';
    detail = status || `${Math.round(rate)}% healthy`;
  } else if (rate >= 70) {
    rag = 'amber';
    detail = `${Math.round(rate)}% healthy`;
  } else {
    rag = 'red';
    detail = status || `${Math.round(rate)}% healthy`;
  }

  if (floor) {
    const floored = worse(rag, floor);
    // Say why a cluster is amber/red even though its rate looked fine.
    if (floored !== rag && status) detail = status;
    rag = floored;
  }

  return { name, rag, detail };
}
