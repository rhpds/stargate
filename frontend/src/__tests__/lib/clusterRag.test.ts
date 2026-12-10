/**
 * Cluster RAG — the Overview page must not paint a cluster healthier than the
 * backend says it is.
 *
 * Live evidence, 2026-12-10 21:13Z: the API graded the fleet 5 warning /
 * 3 healthy, the page drew 7 green / 1 amber. Two causes, one per rule here:
 * `status` was ignored (ocpv04/06/07/08 warned on capacity but rendered green
 * off `health_rate`), and `health_rate ?? 100` turned a missing measurement
 * into a perfect score.
 */

import { describe, it, expect } from 'vitest';
import { clusterRag } from '../../lib/clusterRag';

describe('clusterRag', () => {
  it('is green only when the backend has no objection', () => {
    expect(clusterRag({ cluster: 'ocpv01', health_rate: 100, avg_cpu_pct: 40, status: 'healthy' }))
      .toEqual({ name: 'ocpv01', rag: 'green', detail: '100% healthy' });
  });

  it('a warning is never green, even at 100% healthy', () => {
    // ocpv04 live: health_rate 100, avg_cpu 96.9, status warning.
    const r = clusterRag({ cluster: 'ocpv04', health_rate: 100, avg_cpu_pct: 96.9, status: 'warning' });
    expect(r.rag).toBe('amber');
    expect(r.detail).toBe('warning');
  });

  it('a crashloop downgrades a 99% cluster', () => {
    // ocpv09 live: crashloop 1, health_rate 99.3, status warning — drew green.
    expect(clusterRag({ cluster: 'ocpv09', health_rate: 99.3, status: 'warning' }).rag).toBe('amber');
  });

  it('low capacity usage cannot rescue a warning', () => {
    expect(clusterRag({ cluster: 'ocpv06', health_rate: 99, avg_cpu_pct: 10, status: 'warning' }).rag)
      .toBe('amber');
  });

  it('error and critical force red', () => {
    expect(clusterRag({ cluster: 'x', health_rate: 100, status: 'error' }).rag).toBe('red');
    expect(clusterRag({ cluster: 'x', health_rate: 100, status: 'critical' }).rag).toBe('red');
  });

  it('a missing health_rate is amber, not 100', () => {
    // `?? 100` used to make an unmeasured cluster perfectly green.
    const r = clusterRag({ cluster: 'ocpv05', status: 'healthy' });
    expect(r.rag).toBe('amber');
    expect(r.detail).toBe('no health data');

    expect(clusterRag({ cluster: 'x', health_rate: null, status: 'warning' }).rag).toBe('amber');
  });

  it('a missing health_rate on a failed scan is red', () => {
    const r = clusterRag({ cluster: 'ocpv05', status: 'error' });
    expect(r.rag).toBe('red');
    expect(r.detail).toBe('error');
  });

  it('keeps the existing rate thresholds', () => {
    expect(clusterRag({ cluster: 'x', health_rate: 90 }).rag).toBe('green');
    expect(clusterRag({ cluster: 'x', health_rate: 70 }).rag).toBe('amber');
    expect(clusterRag({ cluster: 'x', health_rate: 69 }).rag).toBe('red');
    expect(clusterRag({ cluster: 'x', health_rate: 88.4 }).rag).toBe('amber');
  });

  it('high CPU alone is amber, as before', () => {
    expect(clusterRag({ cluster: 'x', health_rate: 100, avg_cpu_pct: 85 }).rag).toBe('amber');
  });

  it('falls back to cluster for the name', () => {
    expect(clusterRag({ name: 'a', cluster: 'b' }).name).toBe('a');
    expect(clusterRag({ cluster: 'b' }).name).toBe('b');
    expect(clusterRag({}).name).toBe('?');
  });
});
