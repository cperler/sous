"""``triage-followups`` finds a run's integration-gate issues by text in the issue body (#518).

The skill is prose and the gates render their bodies in ``engine.py``, so nothing else ties
the two together: reword a footer and triage silently skips the issue again. These tests file
real gate bodies and check that the markers the skill names are in them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject

REPO = Path(__file__).resolve().parent.parent
SKILLS = [
    REPO / ".claude" / "skills" / "triage-followups" / "SKILL.md",
    REPO / ".agents" / "skills" / "triage-followups" / "SKILL.md",
]
RUN = "batch-1"
RUN_MARKER = "gate for run `<RUN>`"
FOOTERS = {
    "pre-merge": "Filed automatically by the pre-merge batch gate",
    "post-merge": "Filed automatically by the post-merge trunk gate",
}
DISPOSITIONS = "keep / close / already-resolved / promote / fix-now / edit"
DISPOSITION_DOCS = [
    *SKILLS,
    *(
        REPO / root / "skills" / f"orchestrate-{kind}-interactive" / "SKILL.md"
        for root in (".claude", ".agents")
        for kind in ("batch", "task")
    ),
    REPO / "USING.md",
    REPO / "CHEATSHEET.md",
]


def _filed_body(tmp_path: Path, gate: str, run_id: str) -> str:
    project = FakeProject()
    eng = Engine(StatusStore(tmp_path), CostLedger(tmp_path / "stage-costs.jsonl"), project)
    commands = [
        {"name": "test_unit", "argv": ["false"], "rc": 1, "output_tail": "boom",
         "truncated": False}
    ]
    if gate == "pre-merge":
        eng._file_batch_integration_fix(run_id, commands, ["test_unit"], [])
    else:
        eng._file_trunk_gate_fix(run_id, commands, ["test_unit"])
    [filed] = project.task_source.followups
    return filed["body"]


@pytest.mark.parametrize("gate", sorted(FOOTERS))
def test_gate_issue_body_carries_the_markers_triage_matches(tmp_path: Path, gate: str) -> None:
    body = _filed_body(tmp_path, gate, RUN)
    assert FOOTERS[gate] in body
    assert RUN_MARKER.replace("<RUN>", RUN) in body


@pytest.mark.parametrize("gate", sorted(FOOTERS))
def test_run_marker_does_not_match_a_longer_run_id(tmp_path: Path, gate: str) -> None:
    body = _filed_body(tmp_path, gate, f"{RUN}0")
    assert RUN in body  # a bare run-id match would claim the other run's issue
    assert RUN_MARKER.replace("<RUN>", RUN) not in body


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.relative_to(REPO).parts[0])
def test_skill_names_the_gate_markers(skill: Path) -> None:
    # Whitespace-normalized: the prose wraps mid-marker.
    text = " ".join(skill.read_text(encoding="utf-8").split())
    branch = text[text.index("**(c) integration gate:**"):text.index("Union the three sets")]
    for marker in (*FOOTERS.values(), RUN_MARKER):
        assert marker in branch


@pytest.mark.parametrize("doc", DISPOSITION_DOCS, ids=lambda p: str(p.relative_to(REPO)))
def test_every_doc_lists_the_same_dispositions(doc: Path) -> None:
    text = " ".join(doc.read_text(encoding="utf-8").split()).lower()
    assert DISPOSITIONS in text
