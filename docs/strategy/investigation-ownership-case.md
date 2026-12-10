# Investigation: the case for StarGate owning it

Written for a review, not a pitch. Every number below is measured from the
production database over **2026-11-03 → 2026-12-03** and can be reproduced with
the queries in the appendix. The defects are in here on purpose — an argument
that only presents the wins is not reviewable.

## The ask

Let StarGate own investigation as a product surface, not as an experiment:
the loop, the review queue, the grading harness, and the cost budget.

## 1. What it does, mechanically

Investigation is not "ask an LLM why the lab is broken". It is a bounded
retrieval loop over five layers of evidence, and the order matters.

**Layer 0 — deterministic evidence, not a log scrape.** The investigation is
triggered *by* a rubric evaluation that already failed or warned. The rubric
engine emits tri-state evidence (`passed` / `failed` / `unobserved`) per
criterion; a criterion that was never observed is `None` and cannot be read as a
pass. So the agent starts with a structured claim ("`vm-runtime-ready` failed on
`vmi_not_running`, 3 of 4 DVMs bound") instead of a log tail.

**Layer 1 — identity.** `get_lab_identity` takes the guid out of the namespace
and returns the lab, the AgnosticV config path, the AgnosticD governor and the
repo URL. `fetch_github_file` then reads the *intent* — what the lab was
supposed to deploy — so a failure can be compared against a specification
rather than a guess.

**Layer 2 — cluster state.** `oc_read` against the target cluster, restricted to
an allowlist of read-only verbs (`get`, `describe`, `logs`, `adm top`), with the
command tokenised and refused outright if it contains shell metacharacters or a
blocked filter flag. This is 48.1% of all tool calls; it is the only layer that
touches a cluster and it cannot write.

**Layer 3 — memory.** `search_knowledge`, `get_resolution_history`,
`query_recent_changes` against 33,552 `resolution_records`, 151,018
`lab_mappings` and 58 `known_issues`. "This exact failure on this lab resolved
itself in 14 minutes the last three times" is answerable, and is answered.

**Layer 4 — fleet context.** `get_pool_status`, `query_cluster_saturation`,
`get_sandbox_placement`, `list_reclamation_artifacts`. This is the layer no
per-order component can have: whether nine labs or one lab are eating the
cluster.

Then the loop closes: two blind reviewers and a judge read the same evidence and
the same claims, and each claim must cite evidence ids. That is where verdict
disagreement is supposed to be caught before a human sees it.

Limits: **12 iterations, 270 s wall, no write tool at all.** The agent cannot
remediate. It produces a diagnosis and a queue entry.

## 2. What 30 days of it looks like

| | |
|---|---|
| Runs scanned | 569,970 |
| Namespaces | 14,736 |
| Clusters | 7 |
| Stage evaluations | 2,299,772 |
| — pass / warn / fail / indeterminate | 87.1% / 5.5% / 5.2% / 2.2% |
| Investigations completed | 1,059 |
| Triggered by anomaly / stuck / manual | 718 / 344 / 2 |
| Median time to diagnosis | **110 s** |
| Median iterations | 8.6 |
| Tool calls | 23,121 (21.8 per investigation) |
| Diagnoses with a remediation suggestion | 931 (87.9%) |
| **Total LLM spend** | **$117.33** |
| **All-in per investigation** | **$0.11** |

$117 a month is not a rounding error to be hand-waved, but it is 0.11 dollars
per investigation against a fleet of 14,736 namespaces. The honest comparison is
not "$0.11 versus an engineer's time" — see §4 — it is "$117 versus the thing
that actually happens today, which is nothing."

The two most common failures are also the cheapest to diagnose:
`showroom_not_ready` (358), `namespace_missing` (167), `vmi_not_running` (81),
`service_has_no_endpoints` (62), `health_check_failed` (47).

## 3. Is the diagnosis trustworthy?

This is the question a reviewer should ask first, so here it is with the
disappointing parts intact.

**Evidence grounding is strong.** Across 346 adjudicated diagnoses, the judge
found the diagnosis supported by its cited evidence in **331 cases (95.7%)**. At
claim level, of 1,038 claims: **964 supported, 69 unknown, 5 contradicted**
(92.9% supported). The agent is not making things up about what it saw.

**Verdict stability is not.** The two blind reviewers agreed with the judge's
verdict in only **183 of 346 cases (52.9%)**. Consistency flags fired:
`verdict_disagreement` 148, `invalid_reviewer` 74, `unsupported_original_claims`
62, `unsupported_reviewer_claims` 52, `judge_agreement_mismatch` 27.

That single number is the honest headline: **the narrative is grounded, the
classification is not yet stable.** A diagnosis that reads well and lands in the
wrong verdict bucket is worse than no verdict, because it drives the wrong next
action.

That is exactly what `qualify/` exists for. The harness replays the production
loop verbatim, replaces only the tool dispatcher, and grades against 8 authored
cases by **exact verdict match plus evidence-term grounding** — no LLM grades a
run. On the 2-model × 2-trial run in #213: `claude-sonnet-4-6` 14/16, pass-all-k
7/8, GREEN; `qwen3-14b` 11/16, pass-all-k 4/8, AMBER. Concrete, repeatable, and
cheap ($2.73 for the whole qualification run).

## 4. The adoption problem, in numbers

This is the part that is uncomfortable and that the review should focus on.

| | |
|---|---|
| Investigations in 30 days | 1,059 |
| Reviewed by a human | **4** |
| Adjudications awaiting human review | **254** |
| Adjudications confirmed by a human | **2** |
| Evaluation outcomes labelled by a human | **0** |
| Investigations linked to their triggering evidence | **0** |

The system asks for a human 66% of the time (`needs_human_review` 254 of 387)
and gets one 0.2% of the time. **The bottleneck is not the model. It is that
nobody owns the other end of the queue.**

Which is the argument for ownership, stated the other way round: 254 items
sitting in a queue with no owner is not a safety feature, it is decoration. If
StarGate owns investigation, that queue gets an owner, a triage order and an
SLO. If it does not, the honest description of the current state is "an
unreviewed sample of 1,059 diagnoses a month, of which we can vouch for 2".

Also measured, and all ours to fix:

- **31% of reports have no parseable verdict** (329 of 1,059). The report format
  drifted away from what the grader reads. A regex over `analysis` is not a
  contract.
- **`cost_estimate` is populated on ~15% of investigation rows**, so spend has
  to be read from `llm_metrics`, not from the investigation. Reporting the
  column instead of the source would understate spend 6×.
- **`investigation_source_events` is empty (0 rows).** The link from an
  investigation back to the evidence that triggered it is not being written;
  #214 is the first step of that repair.
- **`root_cause` holds prose headings**, not a value — 128 NULLs and the rest
  strings like "**Two compounding issues:**". Any dashboard keyed on it is
  reading garbage.
- **`aap-provisioning` evaluated 18,186 times in 30 days and passed 0.** A stage
  that cannot pass is not a signal.

## 5. Why the safety story is real, not a slogan

- The agent has **no write tool**. `oc_read` accepts 6 verbs and refuses shell
  metacharacters. 11,131 of 23,121 tool calls (48.1%) went through it and not one
  could mutate anything.
- Diagnoses **never authorize execution**. 976 proposed actions are `pending`,
  21 have been approved and 10,610 dismissed — approval is a separate human act.
- Tri-state is enforced in the rubric engine and in `contracts/outcome_contracts.py`:
  an unobserved criterion resolves `None` and cannot become a PASS. The one
  place this was violated by design — inv-05 in the harness — was kept authored
  as UNKNOWN precisely because a hypothesis from missing data is the failure the
  case exists to catch.
- The verdict gate is deterministic: exact `Verdict` match plus evidence-term
  matching. Tool calls, iterations, wall time and cost are operational metrics,
  never grade inputs.

## 6. What ownership concretely means

Four things, and only the first is technical:

1. **The loop and its cost.** Ship the extraction fixes already identified
   (`jobStatus` vs `status`, `job_vars.guid`, event-type filtering, `task_path`
   capture) so the agent stops re-deriving facts we already store.
2. **The review queue.** An owner, a triage order (ACTIONABLE first), and a
   response SLO. 254 items is a backlog, not a safety net.
3. **The grading harness as the acceptance gate.** No prompt change ships
   without an exact-verdict run against the 8 authored cases. This is the piece
   an outside investigation tool cannot cheaply reproduce, and the reason
   verdict stability can be improved on purpose instead of by vibe.
4. **The failure taxonomy.** `aap-provisioning` at 0% and `route-ready` at 63%
   with 25.8% indeterminate are taxonomy problems, not model problems.

## 7. What I would ask the reviewer to decide

Not "is this impressive" — the numbers above are mixed by construction. The
decision is narrower:

**Is "1,059 grounded diagnoses a month with no owner and 2 human confirmations"
better or worse than "StarGate owns it, publishes the verdict agreement rate,
and the queue has an SLO"?**

The second is a smaller claim that is actually defensible, and it is the only
version of this that survives a review. Owning it means publishing 52.9% verdict
agreement as a metric until it moves — not hiding it behind a demo where the
diagnosis read well.

---

## Appendix — reproduce

```sql
-- volume
select count(*), count(distinct namespace), count(distinct cluster_name)
from runs where started_at > now() - interval '30 days';

-- outcome mix
select outcome, count(*) from evaluations
where evaluated_at > now() - interval '30 days' group by 1 order by 2 desc;

-- investigations
select count(*), count(*) filter (where status='complete'),
       count(*) filter (where fallback),
       percentile_cont(0.5) within group (order by extract(epoch from (completed_at-started_at)))
from investigations where created_at > now() - interval '30 days';

-- verdicts (the reason this regex, not a column, is the defect)
select substring(analysis from '[Vv]erdict[[:space:]]*[*]*[[:space:]]*(TRANSIENT|ACTIONABLE|UNKNOWN)') v,
       count(*)
from investigations where created_at > now() - interval '30 days'
  and status='complete' group by 1 order by 2 desc;

-- adjudication quality
select count(*),
       count(*) filter (where (judge->>'verdict_agreement')::boolean) agreed,
       count(*) filter (where judge->>'decision'='supported') supported
from adjudications where created_at > now() - interval '30 days' and judge is not null;

-- spend (llm_metrics is the source; investigations.cost_estimate is 15% populated)
select endpoint, count(*), round(sum(cost_estimate)::numeric,2)
from llm_metrics where called_at > now() - interval '30 days' group by 1 order by 3 desc;

-- tool mix
select t->>'tool', count(*)
from investigations i, jsonb_array_elements(i.tool_calls::jsonb) t
where i.created_at > now() - interval '30 days' and i.tool_calls is not null
group by 1 order by 2 desc;
```
