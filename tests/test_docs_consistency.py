"""Documentation must not drift from the code.

Each case here is a drift that actually happened: tool counts went stale, and
the API image shipped without docs/, so `ask` retrieved taxonomy only.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _tool_count() -> int:
    return (ROOT / "api" / "mcp_server.py").read_text().count("@mcp.tool()")


# Gitignored by design: the pitch kit holds internal positioning and pricing,
# so it is not in a fresh clone and must not be required by the index checks.
UNPUBLISHED = {"strategy/pitch-kit.md"}


class TestToolCounts:
    def test_readme_states_the_real_number(self):
        readme = (ROOT / "README.md").read_text()
        count = _tool_count()
        assert f"{count} tools (" in readme
        assert f"({count} tools at /mcp)" in readme

    def test_agent_guide_lists_every_tool(self):
        guide = (ROOT / "docs" / "agents" / "stargate-mcp-agent-guide.md").read_text()
        rows = [line for line in guide.splitlines() if line.startswith("| **")]
        assert len(rows) == _tool_count()

    def test_guide_heading_matches(self):
        guide = (ROOT / "docs" / "agents" / "stargate-mcp-agent-guide.md").read_text()
        assert f"## The tools ({_tool_count()} total" in guide


class TestCorpus:
    def test_containerfile_ships_the_docs(self):
        containerfile = (ROOT / "Containerfile").read_text()
        assert "COPY docs/ docs/" in containerfile, (
            "ask retrieves from docs/; without this COPY the corpus is taxonomy only"
        )

    def test_listed_docs_exist(self):
        from engine.stargate_qa import _DOC_FILES

        missing = [
            name for name in _DOC_FILES
            if not name.startswith("confluence/")
            and not (ROOT / "docs" / name).exists()
        ]
        assert missing == [], f"listed in the corpus but missing: {missing}"

    def test_internal_review_is_not_retrievable(self):
        """The review enumerates unpatched weaknesses. `ask` answers from the
        corpus, so indexing it would hand an external caller the attack list."""
        from engine.stargate_qa import _DOC_FILES

        assert not any(
            Path(name).name == "review-2026-11-23.md" for name in _DOC_FILES
        )

    def test_docs_index_covers_every_doc(self):
        """docs/README.md is the map. A doc that exists but is not on it is
        effectively undiscoverable, which is how the config log went missing.
        Docs live in role subdirectories, so this walks the tree rather than
        the top level."""
        docs_dir = ROOT / "docs"
        index = (docs_dir / "README.md").read_text()
        unlisted = []
        for path in docs_dir.rglob("*"):
            if not path.is_file() or path.suffix not in {".md", ".html", ".yaml"}:
                continue
            if path.name == "README.md":  # indexes, not documents
                continue
            rel = path.relative_to(docs_dir).as_posix()
            if rel in UNPUBLISHED:  # not in a fresh clone
                continue
            if f"({rel})" not in index:
                unlisted.append(rel)
        assert sorted(unlisted) == [], f"docs not linked from docs/README.md: {sorted(unlisted)}"


class TestLinks:
    """A moved document must not leave a dead pointer behind."""

    SKIP = {".git", "node_modules", ".venv", "dist", "build", "__pycache__"}
    EXTERNAL = ("http://", "https://", "mailto:", "data:")

    def _iter(self):
        for path in (ROOT / "docs").rglob("*"):
            if path.suffix in {".md", ".html"} and not any(
                part in self.SKIP for part in path.parts
            ):
                yield path
        for name in ("README.md", "CONTRIBUTING.md"):
            path = ROOT / name
            if path.exists():
                yield path

    def _targets(self, path):
        text = path.read_text()
        if path.suffix == ".html":
            yield from re.findall(r'(?:href|src)="([^"]+)"', text)
        else:
            yield from re.findall(r"\]\(([^)\s]+)\)", text)

    def test_every_relative_link_resolves(self):
        broken = []
        for path in self._iter():
            for target in self._targets(path):
                if target.startswith(self.EXTERNAL) or target.startswith("#"):
                    continue
                # placeholders ("diagrams/<name>.svg") are not links
                if any(ch in target for ch in "<>{}$"):
                    continue
                rel = target.split("#")[0]
                if not rel or rel.startswith("/"):
                    continue
                if not (path.parent / rel).exists():
                    broken.append(f"{path.relative_to(ROOT)}: {target}")
        assert broken == [], "dead links:\n" + "\n".join(broken)


class TestConfluenceMirror:
    def test_every_mirrored_doc_exists(self):
        """confluence_sync.py resolves each entry against docs/ and silently
        prints SKIP when the file is missing, so moving a doc would quietly
        stop mirroring its Confluence page on the next release."""
        import ast

        source = (ROOT / "scripts" / "confluence_sync.py").read_text()
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "DOCS":
                entries = ast.literal_eval(node.value)
                break
        else:  # pragma: no cover - the constant disappearing is the failure
            raise AssertionError("DOCS not found in scripts/confluence_sync.py")
        missing = [name for name, _ in entries if not (ROOT / "docs" / name).exists()]
        assert missing == [], f"mirrored in Confluence but missing: {missing}"



def test_dockerignore_does_not_exclude_docs():
    """.dockerignore excluded docs/, so the COPY would fail and the corpus
    would ship empty even after adding it to the Containerfile."""
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    assert "docs/" not in ignored
