# Diagram sources

Graphviz DOT sources for every diagram in the docs, and the SVG rendered from
each one. **The `.dot` file is the source of truth.** The `.svg` is committed so
GitHub and Confluence render the picture without a build step.

## Regenerating

```sh
cd frontend && npm run diagrams
```

That runs `frontend/scripts/render-diagrams.mjs`, which renders every `*.dot` in
this directory to a sibling `*.svg`. It uses `@viz-js/viz` — Graphviz compiled
to WebAssembly — so only Node is required; there is no system `dot` dependency
and nothing to install beyond `npm install` in `frontend/`.

Adding a diagram: write `<name>.dot` here, run the command, then reference
`diagrams/<name>.svg` from the markdown:

```markdown
![what the diagram shows](diagrams/<name>.svg)
```

## Naming

| Pattern | Meaning |
|---|---|
| `architecture` | system at a glance — the version embedded in `architecture.md` |
| `fleet-architecture` | the coarser fleet view in `diagrams.md` §1 |
| `event-workflow`, `identity-joins`, `deployment` | `diagrams.md` §2–§4 |
| `workflows-main-loop` | the main loop in `workflows.md` §1 |
| `stage-NN-<name>` | one per stage of `workflow-architecture.md`, in pipeline order |
| `collectors`, `event-bus`, `outcome-contracts`, `mcp-request-path`, `tier3-freshness` | subsystems that are not stages of the failure pipeline |

## Writing a label

Line breaks in a node label are a **single** backslash-n inside the quoted
string:

```
N [label="first line\nsecond line"];
```

`\\n` (two backslashes) renders a literal `\n` in the image. If an SVG contains
a visible backslash-n, the source has one backslash too many.

## Style

Shared conventions, so the set reads as one system:

- `fontname="Helvetica"`, 10pt nodes, 11pt cluster labels.
- Colour carries meaning consistently: amber `#fff3cd` inputs and sources, blue
  `#e7f1fb` collection and ingestion, green `#eef7ee` reasoning and evaluation,
  purple `#f3e8ff` actions and surfaces, grey `#eceff1` terminal or skipped
  states, red `#fdecea` failures.
- A diamond is a decision, a cylinder is the database, a dashed cluster is an
  external or reference boundary.
- Labels state what the module does (`_tier2_pods()`, `should_auto_investigate()`)
  rather than restating the prose.

## What these are not

The diagrams describe current behaviour. Dated snapshots
(`top-failures-*`, `classification-roadmap-review-*`, `cascade-backtest-*`) keep
whatever numbers they had; they are not regenerated from these sources.
