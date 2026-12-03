# Failure-classifier qualification — the evidence flywheel

Qualifies StarGate's production LLM failure classifier (the judge that
proposes failure classes from scan evidence) against the frozen case set in
`classifier_cases.json` and against the deterministic taxonomy pattern
baseline, then emits a `fabric.evaluation-card/v1` card for notarization on
the eval-cards chain.

The same directory also holds the **investigation** harness
(`qualify_investigation.py`), which qualifies the tool-using agent rather than
the classifier. See [Investigation qualification](#investigation-qualification)
below — it is the larger spend and the one with no independent check at all.

## Why

StarGate runs an LLM judge in production every day, and until now that judge
has never been validated. This is the survey's unvalidated-LLM-judge gap
living in our own stack. The card answers the operational question directly:
**does the LLM beat the regex baseline it is meant to improve on, and how
consistently?**

## The case design is the test

- Cases `fc-01`–`fc-08` use failure language the taxonomy regex patterns
  match literally — the deterministic baseline should solve these.
- Cases `fc-09`–`fc-12` paraphrase the same failure modes so literal
  matching fails — the LLM's value is measured as the delta on these.
- References are authored from the taxonomy (honest limitation: not
  independent human ground truth), and grading is a deterministic
  proposed-class comparison — no LLM grades this run.

## Usage

```sh
# tests (offline, no cluster, no key)
.venv/bin/python -m pytest tests/test_qualify_classifier.py -q

# the qualification (runtime-only key; ~13 minutes)
export STARGATE_LITELLM_API_KEY=<runtime key>
.venv/bin/python qualify/qualify_classifier.py run \
  --models llama-scout-17b,granite-3-2-8b-instruct-cpu \
  --trials 3 --output-dir runs/classifier-qual-1

# emit the card (validates against the pinned schema)
.venv/bin/python qualify/qualify_classifier.py emit-card \
  --run-dir runs/classifier-qual-1 \
  --output runs/classifier-qual-1/evaluation-card.json
```

The harness mirrors the production call exactly: the `classify` prompt,
temperature 0.1, max_tokens 500, the racmaas gateway. `llama-scout-17b` is
the deployed production model; `granite-3-2-8b-instruct-cpu` is included
because it is the one racmaas model with a server-attested
`system_fingerprint` (see the fabric's racmaas GPU identity gap record —
models without fingerprints carry configuration-level identity only, stated
on the card).

## Limits

Authored cases measure agreement with taxonomy expectations, not
classification quality on novel operational failures. No remediation
authority, no authorization, and a passing card does not exempt the judge
from periodic re-qualification as the taxonomy and models change.

# Investigation qualification

`qualify_investigation.py` qualifies the *agent* — the loop in
`engine/investigation_agent.py` that calls `claude-sonnet-4-6` up to 12 times
with 15 read-only tools and costs roughly $60/week, the largest line in the
LLM bill. It reuses that loop verbatim and replaces only `_dispatch_tool`, so a
candidate model is measured on tool *selection* and reasoning over frozen
evidence, with no cluster access and no database writes.

```sh
# tests (offline, no cluster, no key)
.venv/bin/python -m pytest tests/test_qualify_investigation.py -q

# qualify the incumbent, then a candidate, on the same frozen cases
export STARGATE_LITELLM_API_KEY=<runtime key>
.venv/bin/python qualify/qualify_investigation.py run \
  --models claude-sonnet-4-6,qwen3-14b --trials 2 --output-dir runs/investigation-qual-1

.venv/bin/python qualify/qualify_investigation.py emit-card \
  --run-dir runs/investigation-qual-1 \
  --output runs/investigation-qual-1/evaluation-card.json
```

## The case design is the test

- Each case pins the initial scan evidence, a replay transcript of the tool
  results the agent would have received, and the verdict the namespace
  lifecycle implies.
- The expected verdict is `TRANSIENT`, `ACTIONABLE` or `UNKNOWN`, and it comes
  from recorded lifecycle facts — a namespace reclaimed with a clean
  `destroy-complete`, a ResourceQuota that arithmetic says can never fit —
  **not** from the incumbent model's own report. A reference cannot drift
  toward whatever the model already says.
- Grading is deterministic and composite: the verdict word must match **and**
  the report must quote the evidence that decides the case. A model that
  guesses the majority verdict scores zero on the composite.
- Evidence is required two ways, because they fail differently.
  `required_terms` are tokens any correct report must contain, chosen so they
  are unavoidable (`gp3-csi` for a claim on a StorageClass the cluster lacks).
  `required_any_terms` is a set of which at least one must appear, for evidence
  a correct analysis may phrase several ways: the first live run scored a
  *correct* report RED for missing the literal string "not found", which
  encoded the author's investigation path rather than a property of the
  diagnosis.
- Fabricated provenance is checked and reported: naming a cluster or sandbox
  the case never showed is the failure mode a verdict-only metric cannot see.
- No LLM grades this run. Tool-call count, iterations, wall time, cost and
  fallbacks are reported as operational metrics, not adjudicated.

## Two constructs

`--mode replay` (default) drives the real loop against the frozen transcript.
`--mode single-shot` prices the fallback path the loop drops to when a model
cannot emit well-formed tool calls — the accommodation a weaker or cheaper
candidate would lean on. Both are described on the card, with their gaming
analyses.

## Limits

The transcript is recorded, so the card's evidence label is `REHEARSAL`: it
measures verdict agreement, evidence citation and cost on eight authored
cases, not root-cause quality on novel failures, and not the live-cluster
tool path. A model that asks for evidence the case does not hold gets an
explicit `REPLAY MISS`, which is counted rather than silently ignored. Two
replay relaxations are also counted and reported on the card, so a reader can
see how much of a run rested on them: a tool the case records exactly once
answers any phrasing of that tool (free-text arguments cannot match by value),
and `search_knowledge` / `query_recent_changes` — which the system prompt
orders the agent to call — answer "no records" when the case holds none. No
authorization, no remediation authority, and a passing card does not exempt
the agent from re-qualification as prompts, tools or models change.

