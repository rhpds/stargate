/**
 * Investigations — the known-issue count and the list must show the same set.
 *
 * 2026-12-10: the page read "Open issues 12" over a list that stopped at five,
 * with no way to see the rest. The card counted retired issues the endpoint
 * filters out, and the list was hard-capped at `slice(0, 5)`.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const useQuery = vi.fn();

vi.mock('@tanstack/react-query', () => ({
  useQuery: (opts: unknown) => useQuery(opts),
  useMutation: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock('../../api/client', () => ({
  request: vi.fn(),
  api: { getLifecycleMatrix: vi.fn(), getInvestigations: vi.fn() },
}));

import Investigations from '../../pages/Investigations';

function knownIssue(i: number) {
  return {
    signature: `sig-${i}`,
    title: `Known issue ${i}`,
    failure_class: 'datavolume_not_ready',
    bucket: 'lab_family',
    investigation_count: 3,
    namespace_count: 3,
    last_seen: '2026-12-10T00:00:00Z',
    persisted_status: 'open',
    top_root_cause_excerpt: 'root cause',
  };
}

function knownBody(n: number) {
  return {
    window_hours: 168,
    issues: Array.from({ length: n }, (_, i) => knownIssue(i + 1)),
    summary: { issues: n, platform: 0, platform_self: 0, lab_family: n, unknown: 0 },
  };
}

beforeEach(() => {
  useQuery.mockReset();
});

function renderPage(issues = 8) {
  useQuery.mockImplementation((opts: { queryKey?: unknown[] }) => {
    const key = String(opts.queryKey?.[0] ?? '');
    if (key === 'known-issues') {
      return { data: knownBody(issues), isLoading: false, error: null };
    }
    if (key === 'investigations-queue') {
      return { data: { investigations: [], total: 0 }, isLoading: false, error: null };
    }
    return { data: undefined, isLoading: false, error: null };
  });
  return render(
    <MemoryRouter>
      <Investigations />
    </MemoryRouter>,
  );
}

describe('Investigations — known-issue list', () => {
  it('shows five and says how many it is holding back', () => {
    renderPage(8);
    expect(screen.getByText('Known issue 1')).toBeInTheDocument();
    expect(screen.getByText('Known issue 5')).toBeInTheDocument();
    expect(screen.queryByText('Known issue 6')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /show all 8 open issues/i })).toBeInTheDocument();
    expect(screen.getByText(/3 more/i)).toBeInTheDocument();
  });

  it('reveals every issue on click', () => {
    renderPage(8);
    fireEvent.click(screen.getByRole('button', { name: /show all 8 open issues/i }));
    for (let i = 1; i <= 8; i += 1) {
      expect(screen.getByText(`Known issue ${i}`)).toBeInTheDocument();
    }
    expect(screen.queryByRole('button', { name: /show all/i })).not.toBeInTheDocument();
  });

  it('shows no expand affordance when nothing is hidden', () => {
    renderPage(3);
    expect(screen.getByText('Known issue 3')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /show all/i })).not.toBeInTheDocument();
  });

  it('renders the card from the same count as the list', () => {
    renderPage(8);
    // MetricCard "Open issues" — the number must match what the list can show.
    expect(screen.getByText('Open issues')).toBeInTheDocument();
    expect(screen.getAllByText('8').length).toBeGreaterThan(0);
  });
});

/**
 * 2026-12-11: pending-action rows were a dead end — a two-line clamp and
 * two decision buttons. An investigation-sourced action carries its
 * diagnosis in parameters.root_cause (not the rca_output wrapper), so the
 * compact row showed remediation text where the cause belonged, and there
 * was no way to read the rest or open the affected namespace.
 */
function pendingAction(overrides: Record<string, unknown> = {}) {
  return {
    id: 22878,
    action_type: 'create_namespace',
    target: 'sandbox-dflg6-ocp4-cluster',
    confidence: 0.8,
    proposed_by: 'investigation',
    proposed_at: '2026-12-11T14:19:46Z',
    parameters: {
      root_cause: 'Root cause from the diagnosis.',
      remediation_suggestion: 'Apply the remediation steps.',
      investigation_id: 3390,
      job_id: 'auto-77bdb458',
      failure_class: 'namespace_missing',
      cluster: 'ocpv01',
      catalog_actions: ['create_namespace'],
    },
    ...overrides,
  };
}

function renderPending(pending = [pendingAction()]) {
  useQuery.mockImplementation((opts: { queryKey?: unknown[] }) => {
    const key = String(opts.queryKey?.[0] ?? '');
    if (key === 'known-issues') {
      return { data: knownBody(0), isLoading: false, error: null };
    }
    if (key === 'investigations-queue') {
      return { data: { investigations: [], total: 0 }, isLoading: false, error: null };
    }
    if (key === 'approval-queue') {
      return { data: { pending, resolved: [] }, isLoading: false, error: null };
    }
    return { data: undefined, isLoading: false, error: null };
  });
  return render(
    <MemoryRouter>
      <Investigations />
    </MemoryRouter>,
  );
}

describe('Investigations — pending actions drill-in', () => {
  it('shows the investigation root cause, not the remediation, when collapsed', () => {
    renderPending();
    expect(screen.getByText('create_namespace')).toBeInTheDocument();
    expect(screen.getByText('Root cause from the diagnosis.')).toBeInTheDocument();
    expect(screen.queryByText('Apply the remediation steps.')).not.toBeInTheDocument();
  });

  it('expands to the full cause, remediation, and provenance', () => {
    renderPending();
    const toggle = screen.getByRole('button', { name: /expand create_namespace/i });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Apply the remediation steps.')).toBeInTheDocument();
    expect(screen.getByText(/investigation #3390/)).toBeInTheDocument();
    expect(screen.getByText(/job auto-77bdb458/)).toBeInTheDocument();
  });

  it('opens the affected namespace in the drawer without leaving the page', () => {
    renderPending();
    fireEvent.click(screen.getByRole('button', { name: /expand create_namespace/i }));
    fireEvent.click(screen.getByRole('button', { name: /open sandbox-dflg6-ocp4-cluster in drawer/i }));
    expect(screen.getByRole('dialog', { name: 'sandbox-dflg6-ocp4-cluster' })).toBeInTheDocument();
  });

  it('keeps the decision buttons on the row while it is collapsed', () => {
    renderPending();
    expect(screen.getByRole('button', { name: /acknowledge create_namespace/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /dismiss create_namespace/i })).toBeInTheDocument();
  });
});
