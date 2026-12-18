"""The classification prompt must offer the corpus, not a hardcoded 8.

Regression test for a silent defect: `get_all_classes()` returns a list of
dicts, the prompt builder iterated it as a mapping, and a bare `except
Exception:` replaced 118 classes with 8 on every production classification.
Nothing logged, nothing failed, and the precision it cost was invisible until
the proposals were graded by hand.
"""

from __future__ import annotations

import logging

import pytest

from api.routers.dashboard import classification


def test_prompt_offers_every_class_in_the_corpus():
    block = classification.known_failure_classes_block()

    assert "## Known Failure Classes" in block
    # The corpus defines 120 entries collapsing to 118 unique names.
    assert "118 total" in block, block.splitlines()[0]
    # A class that is not one of the eight hardcoded fallbacks must be present.
    assert "vm_provisioning_timeout" in block
    # ...and the fallback wording must not be what got rendered.
    assert "cluster_overloaded: cluster CPU/memory exceeds thresholds" not in block


def test_fallback_classes_are_offered_when_the_corpus_is_unreadable(monkeypatch, caplog):
    def explode():
        raise RuntimeError("corpus unreadable")

    monkeypatch.setattr(
        "engine.failure_class_loader.get_all_classes", explode, raising=True
    )

    with caplog.at_level(logging.WARNING):
        block = classification.known_failure_classes_block()

    assert block == classification.FALLBACK_CLASSES_BLOCK
    assert "pods_not_ready" in block
    # Using the fallback is a degraded state and must be visible in the logs.
    assert any("corpus unavailable" in record.message.lower() for record in caplog.records)


def test_empty_corpus_is_treated_as_unreadable(monkeypatch, caplog):
    monkeypatch.setattr(
        "engine.failure_class_loader.get_all_classes", lambda: [], raising=True
    )

    with caplog.at_level(logging.WARNING):
        block = classification.known_failure_classes_block()

    assert block == classification.FALLBACK_CLASSES_BLOCK
    assert any("yielded no classes" in record.message for record in caplog.records)


def test_classes_without_a_description_still_render():
    block = classification.known_failure_classes_block()
    body = block.split("\n", 1)[1]
    assert not any(line.endswith(": ") for line in body.splitlines())
