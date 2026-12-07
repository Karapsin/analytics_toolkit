"""Local waiver preparation, publication guards and source-first visual ordering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_tools import local_review, review_waves, sessions, source_waiver, sql_explorer_visual
from tests._support.paths import REPO_ROOT
from tests.agent_tools.local_review_evidence import candidate as candidate  # noqa: PLC0414
from tests.agent_tools.local_review_evidence import commit
from tests.agent_tools.review_order import ordered_candidate
from tests.agent_tools.sessions import source as source  # noqa: PLC0414
from tests.repository.source_waiver import PROTO, controller


def test_waiver_inventory_uses_latest_results_even_before_another_wave(tmp_path, monkeypatch):
    subject = {"head": "current"}
    plan = {"chunks": [{"id": scope} for scope in ("clean", "finding", "failed", "missing")]}
    known = [{"id": "known"}]
    payloads = [
        {"chunk_id": "clean", "result": {"payload": {"verdict": {"findings": []}}}},
        {"chunk_id": "finding", "result": {"payload": {"verdict": {"findings": ["[P1] bug"]}}}},
        {"chunk_id": "failed", "error": "worker stopped"},
    ]
    wave = {
        "subject": subject,
        "plan_sha256": review_waves.review_chunks.plan_digest(plan),
        "retired_chunk_ids": [],
        "iteration": {"recorded_findings": known},
        "outcomes": payloads,
    }
    monkeypatch.setattr(review_waves, "_read", lambda root: {"waves": [wave]})
    monkeypatch.setattr(review_waves, "_known", lambda root, current, state: known)
    monkeypatch.setattr(
        review_waves, "_complete_chunk", lambda payload, findings: findings == known
    )
    findings, unfinished = review_waves.waiver_inventory(tmp_path, subject, plan)
    assert findings == known
    assert unfinished == {"finding": "findings", "failed": "incomplete", "missing": "no-result"}


def test_named_owner_approval_is_verified_and_source_visuals_still_gate_push(
    candidate,
    monkeypatch,
):
    ordered_candidate(candidate)
    original_protocol = local_review.protocol

    def protocol(root, name="local_review"):
        if name == "controller":
            return controller
        if name == "source_waiver":
            return PROTO
        return original_protocol(root)

    monkeypatch.setattr(local_review, "protocol", protocol)
    monkeypatch.setattr(
        local_review,
        "trusted_runtime",
        lambda root, work, base: (
            REPO_ROOT / "agent_tools/local_review_files.py",
            work / "unused-schema.json",
        ),
    )
    result = source_waiver.request(candidate)
    owner_preview = json.loads(Path(result["private_owner_preview"]).read_text())
    assert owner_preview["unfinished_scopes"]
    assert all(scope["state"] == "no-result" for scope in owner_preview["unfinished_scopes"])
    assert owner_preview["findings"] == []
    assert owner_preview["request"]["subject"]["head"] == result["head"]

    with pytest.raises(sql_explorer_visual.VisualReviewError, match="Final source approval"):
        sql_explorer_visual._source_approval(candidate)

    repository = owner_preview["request"]["subject"]["repository"]
    owner = repository.split("/")[0]
    comment = {
        "id": 9,
        "user": {"type": "User", "login": owner},
        "author_association": "OWNER",
        "issue_url": f"https://api.github.com/repos/{repository}/issues/5",
        "body": result["owner_command"] + "\n\nI accept this evidence.",
        "created_at": "2026-12-07T10:00:00Z",
        "updated_at": "2026-12-07T10:00:00Z",
    }
    run = sessions.run

    def with_comment(root, *args):
        if args == ("gh", "api", f"repos/{repository}/issues/comments/9"):
            return json.dumps(comment)
        return run(root, *args)

    monkeypatch.setattr(sessions, "run", with_comment)
    assert source_waiver.bind(candidate, 9)["waiver_id"] == result["request_id"]
    waiver = source_waiver.verified(candidate)
    assert sql_explorer_visual._source_approval(candidate)["receipt_sha256"] == PROTO.digest(waiver)
    with pytest.raises(RuntimeError, match="Completed visual review"):
        sessions.push(candidate, waiver=True)
    with pytest.raises(RuntimeError, match="Fresh independent local review"):
        local_review.verified(candidate, result["head"])

    comment["body"] = "I revoke this waiver."
    with pytest.raises(ValueError, match="accept this exact request"):
        source_waiver.verified(candidate)
    commit(candidate, {"changed.txt": "changed\n"})
    with pytest.raises(RuntimeError, match="this exact head"):
        source_waiver.verified(candidate)
