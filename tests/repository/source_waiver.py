"""Owner authorization is separate from reviewer approval and bound to frozen source."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from tests.repository.github_agent import controller

PROTO = controller.trusted_module("source_waiver")
SUBJECT = {
    "repository": "owner/repo",
    "head": "1" * 40,
    "base": "2" * 40,
    "tree": "3" * 40,
    "task_digest": "4" * 64,
    "producer_id": "machine:producer",
}


@pytest.fixture
def receipt() -> dict[str, Any]:
    return {
        "request": {
            "version": 1,
            "subject": SUBJECT.copy(),
            "plan_sha256": "5" * 64,
            "findings": ["finding:" + "6" * 64],
            "unfinished": {"scope-a": "no-result", "scope-b": "findings"},
        },
        "signature": "enrolled signature",
        "comment_id": 23,
    }


@pytest.fixture
def comment(receipt) -> dict[str, Any]:
    return {
        "id": 23,
        "user": {"type": "User", "login": "Owner"},
        "author_association": "OWNER",
        "issue_url": "https://api.github.com/repos/owner/repo/issues/12",
        "html_url": "https://github.com/owner/repo/issues/12#issuecomment-23",
        "body": PROTO.command(receipt["request"]) + "\n\nI accept the listed risks.",
        "created_at": "2026-12-07T10:00:00Z",
        "updated_at": "2026-12-07T10:00:00Z",
    }


def test_waiver_round_trip_preserves_named_risks(receipt, comment):
    attached = PROTO.attachment(receipt)
    assert PROTO.extract(attached) == receipt
    assert PROTO.validate_receipt(receipt, SUBJECT) == receipt["request"]
    assert PROTO.verify_decision(receipt, comment) == "I accept the listed risks."
    with pytest.raises(ValueError, match="ambiguous"):
        PROTO.extract(attached + attached)


@pytest.mark.parametrize("field", list(SUBJECT))
def test_waiver_cannot_replay_on_a_changed_subject(receipt, field):
    with pytest.raises(ValueError, match="exact source"):
        PROTO.validate_receipt(receipt, {**SUBJECT, field: "different"})


@pytest.mark.parametrize(
    "change",
    [
        {"user": {"type": "Bot", "login": "Owner"}},
        {"user": {"type": "User", "login": "author"}},
        {"author_association": "MEMBER"},
        {"id": 24},
        {"issue_url": "https://api.github.com/repos/owner/another/issues/12"},
        {"updated_at": "2026-12-07T10:01:00Z"},
        {"body": "I accept the risks."},
    ],
)
def test_revoked_or_non_owner_decisions_fail(receipt, comment, change):
    with pytest.raises(ValueError, match="explicitly accept"):
        PROTO.verify_decision(receipt, {**comment, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"findings": [], "unfinished": {}},
        {"findings": ["all"]},
        {"unfinished": {"*": "no-result"}},
        {"unfinished": {"scope-a": "approved"}},
    ],
)
def test_blanket_or_invalid_scope_waivers_are_rejected(receipt, change):
    with pytest.raises(ValueError, match="explicit finding"):
        PROTO.validate_request({**receipt["request"], **change}, SUBJECT)


@pytest.mark.parametrize("field", ["unfinished", "findings", "plan_sha256"])
def test_owner_approval_does_not_cover_edited_inventory(receipt, comment, field):
    tampered = deepcopy(receipt)
    del tampered["request"][field]
    with pytest.raises(ValueError, match="explicitly accept"):
        PROTO.verify_decision(tampered, comment)


class Github:
    repository = SUBJECT["repository"]

    def __init__(self, comment):
        self.comment = comment
        self.paths = [{"filename": "analytics_toolkit/sql/read.py"}]

    def pages(self, endpoint):
        assert endpoint == "pulls/11/files?per_page=100"
        return self.paths

    def api(self, endpoint):
        assert endpoint == "issues/comments/23"
        return self.comment


def test_trusted_controller_admits_current_waiver_and_rechecks_before_merge(
    receipt,
    comment,
    tmp_path,
    monkeypatch,
):
    gh = Github(comment)
    pr = {
        "number": 11,
        "user": {"type": "User"},
        "body": PROTO.attachment(receipt),
        "head": {"sha": SUBJECT["head"], "ref": "codex/feature"},
    }
    monkeypatch.setenv("AGENT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_ALLOWED_SIGNERS", str(tmp_path / "signers"))
    monkeypatch.setattr(controller, "signed_head", lambda repository, head: True)
    monkeypatch.setattr(controller, "command", lambda *args, **kwargs: SUBJECT["tree"])
    verified = []
    monkeypatch.setattr(
        PROTO, "verify_signature", lambda request, signature, allowed: verified.append(request)
    )
    outcome = controller.admission(gh, pr, SUBJECT["base"], SUBJECT)
    assert outcome["state"] == "waived"
    assert verified == [receipt["request"]]
    check = {"output": {"title": controller.WAIVER_ADMITTED, "summary": outcome["summary"]}}
    assert controller.merge_waiver(gh, pr, SUBJECT["base"], SUBJECT, check) == outcome["waiver_id"]
    for invalid_pr in [
        {**pr, "body": ""},
        {**pr, "head": {**pr["head"], "ref": "codex/release-metadata"}},
    ]:
        with pytest.raises(ValueError, match="waiver"):
            controller.merge_waiver(gh, invalid_pr, SUBJECT["base"], SUBJECT, check)
    gh.paths = [{"filename": "docs/renamed.md", "previous_filename": ".github/agent/controller.py"}]
    with pytest.raises(ValueError, match="Protected policy"):
        controller.merge_waiver(gh, pr, SUBJECT["base"], SUBJECT, check)
    gh.paths = []
    gh.comment = {}
    with pytest.raises(ValueError, match="owner waiver comment"):
        controller.merge_waiver(gh, pr, SUBJECT["base"], SUBJECT, check)
