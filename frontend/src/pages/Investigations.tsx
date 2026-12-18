/**
 * Investigations — the workhorse triage page. (Frontend redesign Phase 3, third page.)
 *
 * ONE question: "Why did it fail — and is it one bug or many?" — the
 * known-issues rollup answers the second half ("ten investigations, one
 * chart bug"), the unreviewed queue is the review work, and every entry
 * drills to its causal chain. Reviewing is one click: the adoption loop,
 * surfaced where the work happens.
 */

import React from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { MetricCard, SectionHeader, StatusBadge, VerdictBanner, relativeTime, statusColor, splitAnalysisSections } from '../components/ui';
import FormattedAnalysis from '../components/FormattedAnalysis';
import { Drawer } from '../components/Drawer';
import { LabDrawerContent } from '../components/LabDrawer';
import { request, api } from '../api/client';

interface InvestigationRow {
  id: number;
  job_id?: string;
  namespace: string;
  lab_code: string | null;
  cluster: string | null;
  failure_class: string | null;
  status: string;
  review_state: string;
  created_at: string;
  root_cause?: string | null;
  analysis?: string | null;
  remediation_suggestion?: string | null;
}

interface InvestigationsResponse {
  investigations?: InvestigationRow[];
  total?: number;
}

/**
 * /dashboard/investigations/stats — names must match the handler's payload.
 * This page previously read `auto_investigate`, `investigations_today` and
 * `daily_limit`, none of which the API ever returned, so the header rendered
 * "ON · 0 of 200" through its `??` fallbacks no matter what the pipeline was
 * doing. tests/test_investigation_stats_contract.py fails if that drifts again.
 */
interface InvestigationStats {
  enabled?: boolean;
  today?: number;
  max_per_day?: number;
  anomalous_today?: number;
  anomalous_max?: number;
  unreviewed?: number;
  queue_depth?: number;
  learned_decay_days?: number;
  gate?: GateStats;
}

/**
 * The gate's own tally of the decisions it took in this api process, last 24h.
 * Budget counters cannot explain a zero: on 2026-12-18 they read 0 of 400 while
 * 2,700 of 2,728 decisions were learned suppression. Reporting the top skip is
 * the only honest answer to "why is nothing being investigated".
 */
interface GateStats {
  window_hours?: number;
  scope?: string;
  decisions?: number;
  queued?: number;
  skipped?: number;
  by_reason?: Record<string, number>;
  top_skip?: { reason: string; count: number } | null;
  oldest_decision_at?: string | null;
}

interface KnownIssue {
  signature: string;
  bucket: string;
  title: string;
  failure_class: string | null;
  cluster?: string | null;
  namespace_count: number;
  investigation_count: number;
  representative_investigation_id: number | null;
  top_root_cause_excerpt: string | null;
  representative_root_cause?: string | null;
  representative_remediation?: string | null;
  representative_lab_code?: string | null;
  namespaces?: { namespace: string; investigations: number }[];
  first_seen?: string | null;
  last_seen: string | null;
}

interface KnownIssuesResponse {
  issues?: KnownIssue[];
  summary?: {
    issues: number;
    platform: number;
    platform_self: number;
    lab_family: number;
    unknown: number;
  };
}

interface PendingActionParams {
  failure_class?: string | null;
  cluster?: string | null;
  severity?: string | null;
  rca_output?: string | Record<string, unknown> | null;
  evidence_chain?: unknown[] | null;
  description?: string | null;
  remediation_suggestion?: string | null;
  // Investigation-sourced actions (proposed_by=investigation) carry the
  // diagnosis directly in parameters — root_cause is a plain string, not
  // the rca_output wrapper the proof system uses. 523 of the 1,052 pending
  // rows in production had root_cause and no rca_output, so the compact
  // row used to show the remediation text where the cause belonged.
  root_cause?: string | null;
  catalog_actions?: string[] | null;
  investigation_id?: number | null;
  job_id?: string | null;
}

interface PendingAction {
  id: number;
  action_type: string;
  target: string;
  confidence: number | null;
  proposed_by?: string | null;
  proposed_at?: string | null;
  parameters?: PendingActionParams | null;
}

interface ApprovalQueueResponse {
  pending?: PendingAction[];
  resolved?: PendingAction[];
}

/** One live namespace row from /admin/lifecycle-matrix. */
interface LifecycleNamespace {
  namespace: string;
  attention?: string | null;
  investigation_skip_reason?: string | null;
}

/**
 * Decode a raw investigation_skip_reason (written by
 * engine.attention_classifier.should_auto_investigate, carried on the
 * lifecycle matrix) into the human chip the old Operations page showed —
 * same match order, hyphenated labels for the coverage line.
 */
function decodeSkipReason(reason: string | null | undefined): string {
  const s = reason || '';
  if (!s) return 'pending';
  if (s.includes('TRANSIENT')) return 'learned-transient';
  if (s.startsWith('attention=expected')) return 'expected';
  if (s.startsWith('attention=provisioning')) return 'provisioning';
  if (s.includes('already investigated')) return 'recent';
  if (s.includes('rate limit')) return 'rate-limited';
  if (s.includes('daily')) return 'daily-budget';
  if (s.includes('watch_and_wait')) return 'self-resolves';
  if (s.includes('pattern covered')) return 'pattern-covered';
  if (s.startsWith('attention=stuck') || s.startsWith('attention=anomalous')) return 'eligible';
  return 'skipped';
}

/** Human labels for engine.gate_stats.reason_key() values. */
const GATE_REASON_LABELS: Record<string, string> = {
  'learned-transient': 'learned TRANSIENT',
  'provisioning': 'still provisioning',
  'expected': 'expected churn',
  'recent': 'recently investigated',
  'known-diagnosis': 'known diagnosis',
  'pattern-covered': 'pattern covered',
  'catalog-hour-limit': 'catalog hourly cap',
  'daily-budget': 'daily budget',
  'anomalous-budget': 'anomalous budget',
  'self-resolves': 'self-resolves',
  'not-rhdp': 'not a lab namespace',
  'learned-overridden': 'learned override fired',
  'eligible': 'eligible',
  other: 'other',
};

/**
 * rca_output arrives either as JSON (root_cause + evidence_chain) or as
 * prose — the same two shapes the old Remediation RCADetail handled.
 */
function parseRcaOutput(
  rca: string | Record<string, unknown> | null | undefined,
): { root_cause?: string; evidence_chain?: unknown[] } | null {
  if (!rca) return null;
  if (typeof rca === 'object') return rca as { root_cause?: string; evidence_chain?: unknown[] };
  const cleaned = rca.trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```\s*$/, '').trim();
  try {
    const parsed = JSON.parse(cleaned);
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch {
    return null; // prose — the caller falls back to the raw string
  }
}

/** Evidence-chain entries are strings or signal objects; render either. */
function evidenceText(e: unknown): string {
  if (typeof e === 'string') return e;
  if (e && typeof e === 'object') {
    const rec = e as Record<string, unknown>;
    for (const k of ['description', 'message', 'summary', 'reason']) {
      const v = rec[k];
      if (typeof v === 'string') return v;
    }
  }
  return JSON.stringify(e);
}

function QueueRow({
  inv,
  onOpenLab,
  onApprove,
  onReject,
}: {
  inv: InvestigationRow;
  onOpenLab: (labCode: string) => void;
  onApprove: (id: number) => void;
  onReject: (id: number) => void;
}) {
  const [open, setOpen] = React.useState(false);
  // The list response already carries the diagnosis — no detail fetch
  // needed (the /dashboard/investigations/{id} endpoint doesn't exist;
  // fetching it returned the SPA's HTML). Found live Nov 16.
  const analysisText = inv.analysis || inv.root_cause || '';
  const parsed = analysisText
    ? splitAnalysisSections(analysisText)
    : null;

  return (
    <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg">
      <div className="p-3 flex items-center justify-between gap-4 cursor-pointer" onClick={() => setOpen(!open)}>
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="inline-block w-2 h-2 rounded-full" style={{ backgroundColor: statusColor(inv.status) }}
              aria-label={`status: ${inv.status}`} />
            <Link to={inv.lab_code ? `/lab/${encodeURIComponent(inv.lab_code)}` : '#'}
              className="text-sm text-white font-medium truncate hover:text-[#73BCF7]"
              onClick={(e) => {
                // click-in, not navigate: the lab opens in the drawer,
                // keeping the review queue's context behind it
                e.preventDefault();
                e.stopPropagation();
                onOpenLab(inv.lab_code ?? inv.namespace);
              }}>
              {inv.lab_code ?? inv.namespace}
            </Link>
            <span className="text-xs text-[#6A6E73] truncate">{inv.failure_class ?? '(unclassified)'}</span>
            {parsed?.verdict && (
              <StatusBadge status={parsed.verdict === 'ACTIONABLE' ? 'fail' : 'ok'}
                label={parsed.verdict} />
            )}
          </div>
          <div className="text-xs text-[#6A6E73] mt-0.5">
            {inv.namespace} · {inv.cluster} · {relativeTime(inv.created_at)}
            {open ? ' · ▲' : ' · ▼'}
          </div>
        </div>
        <div className="flex gap-2 shrink-0" onClick={(e) => e.stopPropagation()}>
          <button className="text-xs px-3 py-1.5 rounded bg-[#3E8635]/20 text-[#3E8635] border border-[#3E8635]/40 hover:bg-[#3E8635]/30 transition"
            onClick={() => onApprove(inv.id)} aria-label={`Approve diagnosis for ${inv.lab_code ?? inv.namespace}`}>
            ✓ Approve
          </button>
          <button className="text-xs px-3 py-1.5 rounded bg-[#EE0000]/10 text-[#EE0000] border border-[#EE0000]/30 hover:bg-[#EE0000]/20 transition"
            onClick={() => onReject(inv.id)} aria-label={`Reject diagnosis for ${inv.lab_code ?? inv.namespace}`}>
            ✕ Reject
          </button>
        </div>
      </div>
      {open && (
        <div className="border-t border-[#2e2e2e] p-4 space-y-3">
          {!parsed && !analysisText && <div className="text-xs text-[#6A6E73]">No diagnosis recorded.</div>}
          {parsed && (
            <>
              {parsed.diagnosis && (
                <div>
                  <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Diagnosis</div>
                  <div className="text-sm text-white"><FormattedAnalysis text={parsed.diagnosis} /></div>
                </div>
              )}
              {parsed.rootCause && (
                <div>
                  <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Root Cause</div>
                  <div className="text-sm text-white"><FormattedAnalysis text={parsed.rootCause} /></div>
                </div>
              )}
              {(parsed.shadowRemediation || parsed.remaining) && (
                <div>
                  <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Remediation</div>
                  <div className="text-sm text-white">
                    <FormattedAnalysis text={parsed.shadowRemediation || parsed.remaining || ''} />
                  </div>
                </div>
              )}
              {!parsed.diagnosis && !parsed.rootCause && analysisText && (
                <div className="text-sm text-white"><FormattedAnalysis text={analysisText} /></div>
              )}
              {parsed?.verdict === 'ACTIONABLE' && (
                <GatePreview namespace={inv.namespace} failureClass={inv.failure_class ?? ''} cluster={inv.cluster ?? ''} />
              )}
            </>
          )}
          <DiagnosticsRunner namespace={inv.lab_code ?? inv.namespace} cluster={inv.cluster ?? ''} lab={inv.lab_code ?? inv.namespace} />
        </div>
      )}
    </div>
  );
}

/** One row from /dashboard/investigations?lab_code=… — the causal-chain source. */
/**
 * The lab drill-down for the Drawer (the click-in pattern): the status
 * card, recent evaluations, and the latest investigation's causal chain,
 * rendered inline — the review queue stays put behind the drawer.
 */
function KnownIssueDrawerContent({ issue, onOpenNamespace }: {
  issue: KnownIssue;
  onOpenNamespace: (ns: string) => void;
}) {
  const analysisText = issue.representative_root_cause || issue.top_root_cause_excerpt || '';
  const parsed = analysisText ? splitAnalysisSections(analysisText) : null;
  const remediation = issue.representative_remediation || '';

  return (
    <div className="space-y-4">
      <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg p-4 space-y-2">
        <div className="flex items-center gap-2 flex-wrap">
          <StatusBadge status={issue.bucket} />
          {issue.failure_class && (
            <span className="text-xs px-2 py-0.5 rounded-full bg-[#1a1a1a] border border-[#2e2e2e] text-[#c7c7c7]">
              {issue.failure_class}
            </span>
          )}
          {issue.cluster && (
            <span className="text-xs text-[#6A6E73]">{issue.cluster}</span>
          )}
        </div>
        <div className="text-xs text-[#6A6E73]">
          {issue.namespace_count} namespaces · {issue.investigation_count} investigations
          {issue.first_seen ? ` · first seen ${relativeTime(issue.first_seen)}` : ''}
          {issue.last_seen ? ` · last seen ${relativeTime(issue.last_seen)}` : ''}
        </div>
        <p className="text-xs text-[#9a9a9a]">
          Representative diagnosis{issue.representative_lab_code ? ` from ${issue.representative_lab_code}` : ''} —
          one investigation of the {issue.investigation_count}, chosen as the group&rsquo;s best-explained member.
        </p>
      </div>

      {parsed && (
        <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg p-4 space-y-3">
          {parsed.verdict && (
            <StatusBadge status={parsed.verdict === 'ACTIONABLE' ? 'fail' : 'ok'} label={parsed.verdict} />
          )}
          {parsed.diagnosis && (
            <div>
              <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Diagnosis</div>
              <div className="text-sm text-white"><FormattedAnalysis text={parsed.diagnosis} /></div>
            </div>
          )}
          {parsed.rootCause && (
            <div>
              <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Root Cause</div>
              <div className="text-sm text-white"><FormattedAnalysis text={parsed.rootCause} /></div>
            </div>
          )}
          {!parsed.diagnosis && !parsed.rootCause && analysisText && (
            <div className="text-sm text-white"><FormattedAnalysis text={analysisText} /></div>
          )}
        </div>
      )}

      {remediation && (
        <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg p-4">
          <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Remediation</div>
          <div className="text-sm text-white"><FormattedAnalysis text={remediation} /></div>
        </div>
      )}

      {issue.namespaces && issue.namespaces.length > 0 && (
        <div>
          <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-2">
            Affected namespaces — click for the lab&rsquo;s detail
          </div>
          <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg divide-y divide-[#2e2e2e]">
            {issue.namespaces.map((n) => (
              <button key={n.namespace} type="button"
                onClick={() => onOpenNamespace(n.namespace)}
                className="w-full flex items-center justify-between gap-3 px-3 py-2 text-xs text-left hover:bg-[#252525] transition">
                <span className="text-white truncate">{n.namespace}</span>
                <span className="text-[#6A6E73] shrink-0">{n.investigations} investigation{n.investigations === 1 ? '' : 's'}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function GatePreview({ namespace, failureClass, cluster }: { namespace: string; failureClass: string; cluster: string }) {
  const [open, setOpen] = React.useState(false);
  const preview = useQuery({
    queryKey: ['gate-preview', namespace, failureClass],
    queryFn: () =>
      request<{
        gates?: { gate: string; status: string; description?: string }[];
        blocked_by?: string | null;
        commands_to_run?: string[];
        execution_target?: string;
        verdict?: string;
      }>('/admin/remediation/preview', {
        method: 'POST',
        body: JSON.stringify({ namespace, failure_class: failureClass, cluster }),
      }),
    enabled: open,
  });

  return (
    <div className="border border-[#2e2e2e] rounded-lg overflow-hidden">
      <button
        className="w-full text-left px-3 py-2 text-xs font-semibold text-[#c7c7c7] hover:bg-white/5 transition flex items-center justify-between"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
      >
        <span>Preview fix — what would the five gates do?</span>
        <span aria-hidden="true">{open ? '▲' : '▼'}</span>
      </button>
      {open && (
        <div className="p-3 space-y-2 border-t border-[#2e2e2e]">
          {preview.isLoading && <div className="text-xs text-[#6A6E73]">Checking gates…</div>}
          {preview.error && <div className="text-xs text-[#EE0000]">Preview failed: {String(preview.error)}</div>}
          {preview.data && (
            <>
              <div className={`text-sm font-bold ${preview.data.blocked_by ? 'text-[#F0AB00]' : 'text-[#3E8635]'}`}>
                {preview.data.blocked_by
                  ? `Blocked at: ${preview.data.blocked_by}`
                  : 'All gates passed — ready to execute (requires approval)'}
              </div>
              {(preview.data.gates ?? []).map((g) => (
                <div key={g.gate} className="flex items-center gap-2 text-xs">
                  <span
                    className={`inline-block w-4 h-4 rounded flex items-center justify-center font-bold ${
                      g.status === 'PASS' ? 'bg-[#3E8635]/20 text-[#3E8635]'
                        : g.status === 'BLOCKED' ? 'bg-[#EE0000]/20 text-[#EE0000]'
                          : 'bg-[#6A6E73]/20 text-[#6A6E73]'
                    }`}
                    aria-label={g.status}>
                    {g.status === 'PASS' ? '✓' : g.status === 'BLOCKED' ? '✖' : '…'}
                  </span>
                  <span className="text-white font-medium">{g.gate}</span>
                  {g.description && <span className="text-[#8a8a8a] truncate">{g.description}</span>}
                </div>
              ))}
              {(preview.data.commands_to_run ?? []).length > 0 && (
                <div className="mt-2">
                  <div className="text-xs text-[#8a8a8a] mb-1">Commands that would run:</div>
                  <pre className="text-xs text-[#c7c7c7] bg-[#1a1a1a] rounded p-2 overflow-x-auto">
                    {(preview.data.commands_to_run ?? []).join('\n')}
                  </pre>
                </div>
              )}
              {preview.data.execution_target && (
                <div className="text-xs text-[#6A6E73]">target: {preview.data.execution_target}</div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Diagnostics runner (salvage item 9): the same read-only evidence
 * commands the backend gathers for an investigation (its
 * _BASELINE_DIAGNOSTICS set), runnable by the human reviewing the
 * diagnosis — trust, but verify. Behind a collapsed <details> so the
 * causal chain stays uncluttered; output colored by exit code.
 */
const EVIDENCE_COMMANDS = [
  'oc get pods -n {namespace} -o wide',
  'oc get events -n {namespace} --sort-by=.lastTimestamp',
  'oc get svc -n {namespace}',
  'oc get pvc -n {namespace}',
];

function DiagnosticsRunner({ namespace, cluster, lab }: { namespace: string; cluster: string; lab: string }) {
  const [results, setResults] = React.useState<Record<string, { output: string; exit_code: number; loading?: boolean }>>({});

  const run = (cmd: string) => {
    setResults((prev) => ({ ...prev, [cmd]: { output: '', exit_code: 0, loading: true } }));
    api.runDiagnostic({ command: cmd, namespace, cluster })
      .then((data) => setResults((prev) => ({ ...prev, [cmd]: { output: data.output, exit_code: data.exit_code } })))
      .catch((err: { message?: string }) =>
        setResults((prev) => ({ ...prev, [cmd]: { output: `Error: ${err?.message || 'request failed'}`, exit_code: -1 } })));
  };

  return (
    <details className="border border-[#2e2e2e] rounded-lg overflow-hidden">
      <summary className="px-3 py-2 text-xs font-semibold text-[#c7c7c7] cursor-pointer hover:bg-white/5 transition select-none">
        Run the evidence commands yourself
      </summary>
      <div className="p-3 space-y-2 border-t border-[#2e2e2e]">
        <div className="text-xs text-[#6A6E73]">
          Read-only oc commands against {lab}{cluster ? ` on ${cluster}` : ''} — the same evidence the diagnosis rests on.
        </div>
        {EVIDENCE_COMMANDS.map((template) => {
          const cmd = template.replace('{namespace}', namespace).replace('{cluster}', cluster);
          const result = results[cmd];
          return (
            <div key={template}>
              <div className="flex items-center gap-2">
                <pre className="flex-1 text-xs text-[#4EC9B0] bg-[#1a1a1a] border border-[#2e2e2e] rounded px-2 py-1 font-mono overflow-x-auto">{cmd}</pre>
                <button
                  className="text-xs px-3 py-1.5 rounded bg-[#73BCF7]/10 text-[#73BCF7] border border-[#73BCF7]/30 hover:bg-[#73BCF7]/20 transition disabled:opacity-50 shrink-0"
                  disabled={result?.loading}
                  onClick={() => run(cmd)}
                  aria-label={`Run ${cmd}`}>
                  {result?.loading ? '…' : result ? 'Re-run' : 'Run'}
                </button>
              </div>
              {result && !result.loading && (
                <pre className={`mt-1 text-xs rounded px-2 py-1 font-mono overflow-x-auto max-h-40 overflow-y-auto ${
                  result.exit_code === 0
                    ? 'bg-[#0d1f0d] text-[#4ade80] border border-[#1a3a1a]'
                    : 'bg-[#1f0d0d] text-[#f87171] border border-[#3a1a1a]'
                }`}>{result.output || '(no output)'}</pre>
              )}
            </div>
          );
        })}
      </div>
    </details>
  );
}

/**
 * One pending action: chips for severity/confidence, the RCA's root
 * cause + evidence chain when present (else the action description),
 * and the two decisions a human can make — Acknowledge (reviewed,
 * nothing executes) or Dismiss (false positive).
 *
 * Click-in: the row expands (the QueueRow pattern) instead of asking the
 * reviewer to decide from a two-line clamp. The full cause, the
 * remediation, the evidence chain, the provenance (investigation id,
 * job id) and a drawer link to the affected namespace are all one click
 * away — and Acknowledge/Dismiss stay one click too.
 */
function ApprovalRow({
  item,
  busy,
  onAcknowledge,
  onDismiss,
  onOpenLab,
}: {
  item: PendingAction;
  busy?: boolean;
  onAcknowledge: (id: number) => void;
  onDismiss: (id: number) => void;
  onOpenLab?: (labCode: string) => void;
}) {
  const [open, setOpen] = React.useState(false);
  const params = item.parameters ?? {};
  const rca = parseRcaOutput(params.rca_output);
  const proseRca = typeof params.rca_output === 'string' && params.rca_output.trim()
    ? params.rca_output.trim() : null;
  const rootCause = rca?.root_cause || proseRca || params.root_cause || null;
  const remediation = params.remediation_suggestion || null;
  const description = rootCause || params.description || remediation;
  const chain = (rca?.evidence_chain ?? params.evidence_chain ?? []) as unknown[];
  const evidence = chain.slice(0, 2);
  const confidence = typeof item.confidence === 'number' ? item.confidence : null;
  const bodyId = `pending-action-body-${item.id}`;

  return (
    <div className="bg-[#212121] border border-[#2e2e2e] rounded-lg">
      <div className="p-3 flex items-start justify-between gap-4">
        <button type="button"
          className="min-w-0 flex-1 text-left cursor-pointer"
          onClick={() => setOpen(!open)}
          aria-expanded={open}
          aria-controls={bodyId}
          aria-label={`${open ? 'Collapse' : 'Expand'} ${item.action_type} for ${item.target}`}>
          <span className="flex items-center gap-2 flex-wrap">
            <span className="text-sm text-white font-medium truncate">{item.action_type}</span>
            {params.severity && (
              <StatusBadge status={params.severity}
                colors={{ critical: '#EE0000', high: '#F0AB00', medium: '#6A6E73', low: '#6A6E73' }} />
            )}
            {confidence !== null && (
              <span className="text-xs font-semibold px-2 py-0.5 rounded-full"
                style={{
                  backgroundColor: confidence >= 0.8 ? '#3E8635' : confidence >= 0.5 ? '#F0AB00' : '#EE0000',
                  color: confidence >= 0.5 && confidence < 0.8 ? '#151515' : '#fff',
                }}>
                {Math.round(confidence * 100)}% confidence
              </span>
            )}
            {params.failure_class && (
              <span className="text-xs text-[#6A6E73] truncate">{params.failure_class}</span>
            )}
          </span>
          <span className="block text-xs text-[#6A6E73] mt-0.5">
            {item.target}
            {params.cluster ? ` · ${params.cluster}` : ''}
            {item.proposed_at ? ` · ${relativeTime(item.proposed_at)}` : ''}
            {item.proposed_by && item.proposed_by !== 'stargate' ? ` · via ${item.proposed_by}` : ''}
            {open ? ' · ▲' : ' · ▼'}
          </span>
          {description && (
            <span className={`block text-xs text-[#9a9a9a] mt-1 ${open ? '' : 'line-clamp-2'}`}>{description}</span>
          )}
          {!open && evidence.length > 0 && (
            <span className="block text-xs text-[#8a8a8a] mt-1 space-y-0.5">
              {evidence.map((e, i) => (
                <span key={i} className="flex gap-1.5 min-w-0">
                  <span className="text-[#6A6E73] shrink-0">{i + 1}.</span>
                  <span className="truncate">{evidenceText(e)}</span>
                </span>
              ))}
              {chain.length > evidence.length && (
                <span className="text-[#6A6E73]">+{chain.length - evidence.length} more evidence</span>
              )}
            </span>
          )}
        </button>
        <div className="flex gap-2 shrink-0">
          <button className="text-xs px-3 py-1.5 rounded bg-[#3E8635]/20 text-[#3E8635] border border-[#3E8635]/40 hover:bg-[#3E8635]/30 transition disabled:opacity-50"
            disabled={busy}
            onClick={() => onAcknowledge(item.id)}
            aria-label={`Acknowledge ${item.action_type} for ${item.target}`}
            title="Mark as acknowledged — no action will be executed">
            ✓ Acknowledge
          </button>
          <button className="text-xs px-3 py-1.5 rounded bg-[#EE0000]/10 text-[#EE0000] border border-[#EE0000]/30 hover:bg-[#EE0000]/20 transition disabled:opacity-50"
            disabled={busy}
            onClick={() => onDismiss(item.id)}
            aria-label={`Dismiss ${item.action_type} for ${item.target}`}
            title="Dismiss this finding">
            ✕ Dismiss
          </button>
        </div>
      </div>
      {open && (
        <div id={bodyId} className="border-t border-[#2e2e2e] p-4 space-y-3">
          {rootCause ? (
            <div>
              <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Root cause</div>
              <div className="text-sm text-white"><FormattedAnalysis text={rootCause} /></div>
            </div>
          ) : (
            <div className="text-xs text-[#6A6E73]">No root cause recorded for this action.</div>
          )}
          {remediation && (
            <div>
              <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Proposed remediation</div>
              <div className="text-sm text-white"><FormattedAnalysis text={remediation} /></div>
            </div>
          )}
          {chain.length > 0 && (
            <div>
              <div className="text-xs font-semibold text-[#8a8a8a] uppercase tracking-wide mb-1">Evidence chain</div>
              <div className="text-xs text-[#c7c7c7] space-y-1">
                {chain.map((e, i) => (
                  <div key={i} className="flex gap-1.5 min-w-0">
                    <span className="text-[#6A6E73] shrink-0">{i + 1}.</span>
                    <span>{evidenceText(e)}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
          <div className="flex items-center gap-2 flex-wrap text-xs text-[#6A6E73]">
            <span>action #{item.id}</span>
            {params.investigation_id != null && <span>· investigation #{params.investigation_id}</span>}
            {params.job_id && <span>· job {params.job_id}</span>}
            {params.cluster && <span>· {params.cluster}</span>}
            {params.catalog_actions && params.catalog_actions.length > 0 && (
              <span>· would run {params.catalog_actions.join(', ')}</span>
            )}
          </div>
          {onOpenLab && (
            <button type="button"
              onClick={() => onOpenLab(item.target)}
              className="text-xs px-3 py-1.5 rounded bg-[#73BCF7]/10 text-[#73BCF7] border border-[#73BCF7]/30 hover:bg-[#73BCF7]/20 transition">
              Open {item.target} in drawer
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Pending actions (salvage item 6): the approval queue the old
 * Remediation page owned, surfaced below the review queue where the
 * review work already happens. Acknowledge/Dismiss hit the same
 * /admin/approval-queue endpoints (api.approveAction / api.rejectAction).
 */
function PendingActionsSection({ onOpenLab }: { onOpenLab: (labCode: string) => void }) {
  const qc = useQueryClient();
  const queue = useQuery({
    queryKey: ['approval-queue'],
    queryFn: () => request<ApprovalQueueResponse>('/admin/approval-queue'),
    refetchInterval: 60_000,
  });
  const acknowledge = useMutation({
    mutationFn: (id: number) => api.approveAction(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['approval-queue'] }),
  });
  const dismiss = useMutation({
    mutationFn: (id: number) => api.rejectAction(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['approval-queue'] }),
  });

  const pending = queue.data?.pending ?? [];
  const rowBusy = (id: number) =>
    (acknowledge.isPending && acknowledge.variables === id)
    || (dismiss.isPending && dismiss.variables === id);

  return (
    <section aria-label="Pending actions">
      <SectionHeader right="click a row for the full diagnosis · acknowledge = reviewed · dismiss = false positive">
        Pending actions
      </SectionHeader>
      {queue.error && (
        <div className="text-xs text-[#EE0000]">Approval queue unavailable: {String(queue.error)}</div>
      )}
      {queue.isLoading && (
        <div className="text-sm text-[#6A6E73]">Loading pending actions…</div>
      )}
      {!queue.isLoading && !queue.error && pending.length === 0 && (
        <div className="text-sm text-[#6A6E73]">Nothing pending — no findings waiting on a human decision.</div>
      )}
      {(acknowledge.error || dismiss.error) && (
        <div className="text-xs text-[#EE0000] mb-2">
          Decision failed: {String(acknowledge.error ?? dismiss.error)}
        </div>
      )}
      <div className="space-y-2">
        {pending.map((item) => (
          <ApprovalRow key={item.id} item={item} busy={rowBusy(item.id)}
            onAcknowledge={(id) => acknowledge.mutate(id)}
            onDismiss={(id) => dismiss.mutate(id)}
            onOpenLab={onOpenLab} />
        ))}
      </div>
    </section>
  );
}

function Investigations() {
  const qc = useQueryClient();
  // The review queue's visible window: starts at 15, Load more adds 25.
  const [visibleCount, setVisibleCount] = React.useState(15);
  // The known-issue list window. The metric above it counts every open issue
  // (`s.issues`), so the list under it has to be able to show every one too.
  // It used to stop at five with no affordance — "12 open issues" over a list
  // of five, and the other seven unreachable.
  const [issuesVisible, setIssuesVisible] = React.useState(5);
  // The lab drawer (click-in pattern): null = closed.
  const [drawerLab, setDrawerLab] = React.useState<string | null>(null);
  const [drawerIssue, setDrawerIssue] = React.useState<KnownIssue | null>(null);
  // Grow the fetch with the visible window so Load more has rows to reveal.
  const fetchLimit = Math.max(25, visibleCount);
  const queue = useQuery({
    queryKey: ['investigations-queue', fetchLimit],
    queryFn: () =>
      request<InvestigationsResponse | InvestigationRow[]>(
        // review_state filters server-side and total is a real count of the
        // same filter — it used to be len(page), so the page said
        // "Showing 25 of 25" against a 3,218-row backlog.
        `/dashboard/investigations?limit=${fetchLimit}&include_total=true&review_state=unreviewed`),
    refetchInterval: 60_000,
    // keep the current rows on screen while the larger page loads
    placeholderData: (prev) => prev,
  });
  const known = useQuery({
    queryKey: ['known-issues'],
    queryFn: () =>
      request<KnownIssuesResponse>('/dashboard/known-issues?window_hours=168'),
    refetchInterval: 300_000,
  });

  const stats = useQuery({
    queryKey: ['investigation-stats'],
    queryFn: () => request<InvestigationStats>('/dashboard/investigations/stats'),
    refetchInterval: 120_000,
  });

  const review = useMutation({
    mutationFn: (v: { id: number; approved: boolean }) =>
      request<{ ok?: boolean }>(`/dashboard/investigations/${v.id}/review`, {
        method: 'POST',
        body: JSON.stringify({ approved: v.approved }),
      }).catch(() =>
        // fall back to the MCP review path if the dashboard route is absent
        request<Record<string, unknown>>('/integration/review-diagnosis', {
          method: 'POST',
          body: JSON.stringify({ investigation_id: v.id, approved: v.approved, notes: 'via UI' }),
        })),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['investigations-queue'] }),
  });

  // Salvage item 7 — skip-reason coverage: which stuck namespaces did
  // NOT get investigated, and why. The honest "what we didn't look at"
  // line. Merge ported from the old Operations investigations tab:
  // lifecycle-matrix by_namespace joined against recent investigations
  // (a namespace is covered when an investigation exists for its
  // lab_code *inside the window* — one from three weeks ago does not
  // cover a failure now, and treating it as coverage hid the line
  // entirely: every namespace had been investigated at some point).
  const lifecycle = useQuery({
    queryKey: ['lifecycle-matrix'],
    queryFn: async (): Promise<{ by_namespace?: LifecycleNamespace[] }> => api.getLifecycleMatrix(),
    refetchInterval: 120_000,
  });
  const coverageInvs = useQuery({
    queryKey: ['investigations-coverage'],
    queryFn: async (): Promise<unknown> => api.getInvestigations({ limit: 100 }),
    refetchInterval: 60_000,
  });

  const skipCoverage = React.useMemo(() => {
    if (!lifecycle.data || !coverageInvs.data) return null;
    const raw = coverageInvs.data;
    const invList: Array<{ lab_code?: string | null; created_at?: string }> = Array.isArray(raw)
      ? raw
      : ((raw as { investigations?: Array<{ lab_code?: string | null; created_at?: string }> }).investigations ?? []);
    const coverageCutoff = Date.now() - 24 * 3600 * 1000;
    const investigated = new Set(
      invList
        .filter((i) => !i.created_at || Date.parse(i.created_at) >= coverageCutoff)
        .map((i) => i.lab_code)
        .filter((c): c is string => !!c),
    );
    const counts = new Map<string, number>();
    let total = 0;
    for (const ns of lifecycle.data.by_namespace ?? []) {
      if (ns.attention !== 'stuck' || investigated.has(ns.namespace)) continue;
      total += 1;
      const label = decodeSkipReason(ns.investigation_skip_reason);
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
    if (total === 0) return null;
    const reasons = [...counts.entries()].sort((a, b) => b[1] - a[1]);
    return { total, reasons };
  }, [lifecycle.data, coverageInvs.data]);

  const s = known.data?.summary;
  const gate = stats.data?.gate;
  const topSkip = gate?.top_skip
    ? { ...gate.top_skip, label: GATE_REASON_LABELS[gate.top_skip.reason] ?? gate.top_skip.reason }
    : null;
  const issues = known.data?.issues ?? [];
  // The queue endpoint returns {investigations, total} (the declared
  // contract) or a bare array (the legacy shape) — normalize both, the
  // same tolerance the coverage query above already applies.
  const queueRows: InvestigationRow[] = Array.isArray(queue.data)
    ? queue.data
    : (queue.data?.investigations ?? []);
  const queueTotal = Array.isArray(queue.data) ? undefined : queue.data?.total;
  const unreviewed = queueRows.filter((i) => i.review_state === 'unreviewed');
  const totalUnreviewed = queueTotal ?? unreviewed.length;
  const queueOldestFirst = [...unreviewed].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const visible = queueOldestFirst.slice(0, visibleCount);
  // more to reveal: either the total says so, or the fetched page is full
  // (an unfiltered endpoint returning exactly `limit` rows may have more)
  const mayHaveMore = visible.length < totalUnreviewed || unreviewed.length >= fetchLimit;

  return (
    <div className="max-w-6xl mx-auto p-6 space-y-6">
      <header>
        <h1 className="text-2xl font-bold text-white">
          Why did it fail — and is it one bug or many?
        </h1>
        <p className="text-sm text-[#6A6E73] mt-1">
          Known issues group shared root causes (last 7 days); the queue is the
          review work. Approvals publish knowledge entries and resolve model
          disputes.
        </p>
        {stats.data && (
          <p className="text-xs text-[#8a8a8a] mt-1">
            auto-investigate {stats.data.enabled ? 'ON' : 'OFF'} ·{' '}
            {stats.data.today ?? 0} of {stats.data.max_per_day ?? 200} today ·{' '}
            anomalous {stats.data.anomalous_today ?? 0}
            {stats.data.anomalous_max
              ? ` of ${stats.data.anomalous_max}`
              : ' (no sub-cap)'} ·{' '}
            unreviewed {stats.data.unreviewed ?? 0}
            {topSkip && gate && (
              <span
                className="text-[#c7c7c7]"
                title={`${gate.skipped ?? 0} of ${gate.decisions ?? 0} gate decisions skipped in the last ${gate.window_hours ?? 24}h (${
                  gate.scope ?? 'this api process'
                }); learned verdicts ${
                  stats.data.learned_decay_days
                    ? `expire after ${stats.data.learned_decay_days}d`
                    : 'never expire'
                }`}
              >
                {' '}· gate: {topSkip.label} {topSkip.count} of{' '}
                {gate.decisions ?? 0} decisions
              </span>
            )}
            {stats.data.enabled === false && (
              <span className="text-[#F0AB00] ml-2">⚠ auto-investigate is OFF</span>
            )}
          </p>
        )}
      </header>

      {queue.error && (
        <div className="bg-[#2e2e2e] border border-[#EE0000]/40 rounded-lg p-4 text-sm text-white">
          Failed to load: {String(queue.error)}
        </div>
      )}
      {queue.isLoading && !queue.data && (
        <div className="text-sm text-[#6A6E73]">Loading the queue…</div>
      )}

      {s && (() => {
        const totalInv = issues.reduce((a, ki) => a + ki.investigation_count, 0);
        // most recently seen first (descending recency); count breaks ties
        const sorted = [...issues].sort((a, b) =>
          String(b.last_seen ?? '').localeCompare(String(a.last_seen ?? ''))
          || b.investigation_count - a.investigation_count);
        const top = sorted[0];
        const topShare = totalInv > 0 && top
          ? Math.round((top.investigation_count / totalInv) * 100) : 0;
        const bucketColors: Record<string, string> = {
          platform: '#EE0000', platform_self: '#F0AB00', lab_family: '#73BCF7', unknown: '#6A6E73',
        };
        return (
        <section aria-label="Known issues summary">
          <SectionHeader right={`unreviewed queue: ${totalUnreviewed.toLocaleString()} · review = knowledge`}>
            Known issues (last 7 days)
          </SectionHeader>
          <VerdictBanner
            state={sorted.length === 0 ? 'unknown' : topShare >= 50 ? 'amber' : 'green'}
            headline={sorted.length === 0
              ? 'No known issues in the window — no failure class spans 3+ namespaces'
              : topShare >= 50
                ? `One bug — issue #1 covers ${topShare}% of ${totalInv} failed investigations`
                : `${sorted.length} issues, none dominant (${totalInv} investigations total)`}
            chips={[
              `${s.platform} platform · ${s.platform_self} platform-self · ${s.lab_family} lab-family`,
              `oldest waiting ${unreviewed.length > 0 ? relativeTime(unreviewed[unreviewed.length - 1]?.created_at) : '—'}`,
            ]}
          />
          {skipCoverage && (
            <div className="mt-2 text-xs text-[#8a8a8a] flex items-center gap-2 flex-wrap"
              role="status"
              aria-label={`${skipCoverage.total} stuck namespaces not investigated`}>
              <span>{skipCoverage.total} stuck namespaces not investigated —</span>
              {skipCoverage.reasons.map(([label, count]) => (
                <span key={label}
                  className="px-2 py-0.5 rounded-full bg-[#1a1a1a] border border-[#2e2e2e] text-[#c7c7c7]">
                  {count} {label}
                </span>
              ))}
            </div>
          )}
          {sorted.length > 0 && totalInv > 0 && (
            <div className="mt-3" role="img"
              aria-label={`Concentration: top issue covers ${topShare}% of ${totalInv} investigations`}>
              <div className="flex h-6 rounded-lg overflow-hidden gap-px">
                {sorted.slice(0, 8).map((ki) => (
                  <div key={ki.signature}
                    title={`${ki.title || ki.failure_class}: ${ki.investigation_count} investigations (${Math.round(100 * ki.investigation_count / totalInv)}%)`}
                    className="transition-opacity hover:opacity-80"
                    style={{
                      width: `${(ki.investigation_count / totalInv) * 100}%`,
                      backgroundColor: bucketColors[ki.bucket] ?? '#6A6E73',
                    }} />
                ))}
              </div>
              <div className="text-xs text-[#8a8a8a] mt-1">
                top issue: {top?.title || top?.failure_class} — {top?.namespace_count} namespaces × {top?.investigation_count} investigations
              </div>
            </div>
          )}
          <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mt-4">
            <MetricCard label="Open issues" value={s.issues} />
            <MetricCard label="Platform" value={s.platform} sub="infra-side fixes" />
            <MetricCard label="Platform-self" value={s.platform_self} sub="StarGate's own bugs" />
            <MetricCard label="Lab family" value={s.lab_family} sub="shared chart/config bugs" />
          </div>
          {issues.length === 0 && (
            <div className="text-sm text-[#6A6E73] mt-3">
              No known issues in the window — no failure class spans 3+
              namespaces with a shared root cause.
            </div>
          )}
          <div className="mt-3 space-y-2">
            {issues.slice(0, issuesVisible).map((ki) => (
              <button key={ki.signature} type="button"
                onClick={() => setDrawerIssue(ki)}
                className="w-full text-left bg-[#212121] border border-[#2e2e2e] rounded-lg p-3 hover:border-[#73BCF7]/50 hover:bg-[#252525] transition cursor-pointer">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-semibold text-white truncate">
                    {ki.title || ki.failure_class || ki.signature}
                  </span>
                  <StatusBadge status={ki.bucket} />
                </div>
                <div className="text-xs text-[#6A6E73] mt-1 flex gap-4">
                  <span>
                    {ki.namespace_count} namespaces · {ki.investigation_count} investigations
                  </span>
                  {ki.last_seen && <span>last seen {relativeTime(ki.last_seen)}</span>}
                </div>
                {ki.top_root_cause_excerpt && (
                  <p className="text-xs text-[#9a9a9a] mt-1 line-clamp-2">
                    {ki.top_root_cause_excerpt}
                  </p>
                )}
              </button>
            ))}
            {issues.length > issuesVisible && (
              <button
                type="button"
                onClick={() => setIssuesVisible(issues.length)}
                className="w-full text-xs px-3 py-2 rounded-lg bg-[#73BCF7]/10 text-[#73BCF7] border border-[#73BCF7]/30 hover:bg-[#73BCF7]/20 transition">
                Show all {issues.length} open issues ({issues.length - issuesVisible} more)
              </button>
            )}
          </div>
        </section>
        );
      })()}

      <section aria-label="Unreviewed investigations">
        <SectionHeader right="approve publishes knowledge; reject marks re-examination">
          Review queue{queue.data ? ` (${totalUnreviewed.toLocaleString()})` : ''}
        </SectionHeader>
        {unreviewed.length === 0 && (
          <div className="text-sm text-[#6A6E73]">Queue clear — every investigation reviewed.</div>
        )}
        <div className="space-y-2">
          {visible.map((inv) => (
            <QueueRow key={inv.id ?? inv.job_id} inv={inv} onOpenLab={setDrawerLab}
              onApprove={(id) => review.mutate({ id, approved: true })}
              onReject={(id) => review.mutate({ id, approved: false })} />
          ))}
        </div>
        {visible.length > 0 && (
          <div className="flex items-center justify-between mt-3">
            <span className="text-xs text-[#6A6E73]">
              Showing {visible.length} of {totalUnreviewed.toLocaleString()}
            </span>
            {mayHaveMore && (
              <button
                className="text-xs px-3 py-1.5 rounded bg-[#73BCF7]/10 text-[#73BCF7] border border-[#73BCF7]/30 hover:bg-[#73BCF7]/20 transition"
                onClick={() => setVisibleCount((c) => c + 25)}>
                Load more
              </button>
            )}
          </div>
        )}
      </section>

      <PendingActionsSection onOpenLab={setDrawerLab} />

      <Drawer open={drawerLab !== null} onClose={() => setDrawerLab(null)} title={drawerLab ?? 'Lab detail'}>
        {drawerLab && <LabDrawerContent labCode={drawerLab} />}
      </Drawer>
      <Drawer open={drawerIssue !== null} onClose={() => setDrawerIssue(null)}
        title={drawerIssue?.title || drawerIssue?.failure_class || 'Known issue'}>
        {drawerIssue && (
          <KnownIssueDrawerContent issue={drawerIssue}
            onOpenNamespace={(ns) => { setDrawerIssue(null); setDrawerLab(ns); }} />
        )}
      </Drawer>
    </div>
  );
}

export default Investigations;
