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
