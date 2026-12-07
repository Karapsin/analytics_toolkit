"""Prepare and use an exact-candidate waiver without producing review approval."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from agent_tools import (
    bootstrap_process,
    local_review,
    review_chunks,
    review_iterations,
    review_waves,
    sessions,
    task_context,
)

MARKER = "atk-source-waiver:v1"


def protocol(root: Path) -> Any:
    return local_review.protocol(root, "source_waiver")


def _record_path(root: Path, head: str) -> Path:
    path = local_review.directory(root) / ("owner-waiver-" + head + ".json")
    if path.is_symlink():
        msg = "Unsafe private owner waiver file"
        raise ValueError(msg)
    return path


def _write(path: Path, value: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as target:
        temporary = Path(target.name)
        try:
            json.dump(value, target, ensure_ascii=False)
            target.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _changed_paths(root: Path, subject: dict[str, str]) -> list[str]:
    return sessions.run(
        root, "git", "diff", "--name-only", "-z", "--no-renames", subject["base"], subject["head"]
    ).split("\0")


def _subject(root: Path, *, require_current_base: bool = True) -> dict[str, str]:
    sessions.clean(root)
    head = sessions.run(root, "git", "rev-parse", "HEAD")
    sessions.verify_signature(root, head)
    subject = local_review.binding(root, head)
    if require_current_base:
        dev = sessions.run(root, "git", "ls-remote", "--exit-code", "origin", "refs/heads/dev")
        if dev.split()[0] != subject["base"]:
            msg = "An owner waiver requires the current dev base"
            raise RuntimeError(msg)
    paths = _changed_paths(root, subject)
    control = local_review.protocol(root, "controller")
    if sessions.load(root).get("release_preparation") or any(map(control.policy_path, paths)):
        msg = "Protected policy and release preparation require independent review"
        raise RuntimeError(msg)
    if any(path.startswith("agent_tools/changelog/") and (root / path).exists() for path in paths):
        msg = "Fold this feature's changelog fragment before requesting an owner waiver"
        raise RuntimeError(msg)
    return subject


def fold(root: Path) -> dict[str, Any]:
    """Prepare the usual serialized changelog update before freezing a waived commit."""
    state = sessions.writable(root)
    sessions.clean(root)
    own = root / sessions.fragment_path(state)
    fragments = set((root / "agent_tools/changelog").glob("*.md"))
    if fragments != {own} or own.is_symlink():
        msg = "Folding requires exactly this feature's own committed changelog fragment"
        raise ValueError(msg)
    local_review.protocol(root, "controller").fold(root)
    return {"status": "folded", "paths": ["docs/CHANGELOG.md", str(own.relative_to(root))]}


def _journal_stamp(root: Path) -> list[str | None]:
    paths = (
        review_waves._path(root),  # noqa: SLF001 - bind the same authenticated evidence used below.
        review_iterations._path(root),  # noqa: SLF001 - bind the same authenticated evidence used below.
    )
    if any(path.is_symlink() for path in paths):
        msg = "Unsafe private review journal"
        raise ValueError(msg)
    return [
        hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None for path in paths
    ]


def request(root: Path) -> dict[str, Any]:
    sessions.writable(root)
    sessions.advance_base(root)
    task_context.preflight(root)
    local_review.validation(root)
    subject = _subject(root)
    proto = protocol(root)
    lock = bootstrap_process.lock(local_review.directory(root) / "iterations.lock", wait=False)
    with lock, tempfile.TemporaryDirectory(prefix="atk-owner-waiver-") as directory:
        work = Path(directory)
        source, _ = local_review.trusted_runtime(root, work, subject["base"])
        plan = review_chunks.load(root, subject, review_chunks.load_provider(source))
        findings, unfinished = review_waves.waiver_inventory(root, subject, plan)
        payload = {
            "version": 1,
            "subject": subject,
            "plan_sha256": review_chunks.plan_digest(plan),
            "findings": sorted(item["id"] for item in findings),
            "unfinished": unfinished,
        }
        proto.validate_request(payload, subject)
        data = work / "waiver.json"
        data.write_bytes(proto.canonical(payload))
        subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                sessions.load(root)["signing_key"],
                "-n",
                proto.NAMESPACE,
                str(data),
            ],
            capture_output=True,
            check=True,
        )
        record = {
            "request": payload,
            "signature": data.with_suffix(".json.sig").read_text(encoding="utf-8"),
            "journal": _journal_stamp(root),
        }
        record_path = _record_path(root, subject["head"])
        _write(record_path, record)
        preview = record_path.with_suffix(".owner-preview.json")
        _write(
            preview,
            {
                "request": payload,
                "owner_command": proto.command(payload),
                "findings": [{"id": item["id"], "finding": item["finding"]} for item in findings],
                "unfinished_scopes": [
                    {**chunk, "state": unfinished[chunk["id"]]}
                    for chunk in plan["chunks"]
                    if chunk["id"] in unfinished
                ],
            },
        )
    return {
        "status": "owner_decision_required",
        "owner_command": proto.command(payload),
        "head": subject["head"],
        "request_id": proto.digest(payload),
        "findings": len(findings),
        "unfinished_scopes": len(unfinished),
        "private_owner_preview": str(preview),
    }


def _fresh(root: Path, *, require_current_base: bool = True) -> tuple[Any, dict[str, Any], Path]:
    subject = _subject(root, require_current_base=require_current_base)
    proto = protocol(root)
    path = _record_path(root, subject["head"])
    if not path.is_file():
        msg = "Prepare an owner waiver request for this exact head first"
        raise RuntimeError(msg)
    record = json.loads(path.read_text(encoding="utf-8"))
    payload = record["request"]
    proto.validate_request(payload, subject)
    if payload["plan_sha256"] != review_chunks.installed_digest(root, subject) or record[
        "journal"
    ] != _journal_stamp(root):
        msg = "Review evidence changed since the owner waiver request"
        raise RuntimeError(msg)
    with tempfile.TemporaryDirectory(prefix="atk-waiver-enrollment-") as directory:
        allowed = Path(directory) / "allowed-signers"
        key = Path(sessions.load(root)["signing_key"]).with_suffix(".pub")
        allowed.write_text(
            "atk-local " + key.read_text(encoding="utf-8").strip() + "\n", encoding="utf-8"
        )
        proto.verify_signature(payload, record["signature"], allowed)
    return proto, record, path


def _approval(root: Path, proto: Any, record: dict[str, Any], comment_id: int) -> dict[str, Any]:
    payload = record["request"]
    receipt = {"request": payload, "signature": record["signature"], "comment_id": comment_id}
    proto.validate_receipt(receipt, payload["subject"])
    repo = payload["subject"]["repository"]
    comment = json.loads(
        sessions.run(root, "gh", "api", f"repos/{repo}/issues/comments/{comment_id}")
    )
    proto.verify_decision(receipt, comment)
    return receipt


def bind(root: Path, comment_id: int) -> dict[str, Any]:
    sessions.writable(root)
    local_review.validation(root)
    proto, record, path = _fresh(root)
    _approval(root, proto, record, comment_id)
    _write(path, {**record, "comment_id": comment_id})
    return {
        "status": "waiver_authorized",
        "head": record["request"]["subject"]["head"],
        "waiver_id": proto.digest(record["request"]),
    }


def verified(root: Path, *, require_current_base: bool = True) -> dict[str, Any]:
    proto, record, _ = _fresh(root, require_current_base=require_current_base)
    if "comment_id" not in record:
        msg = "An authenticated owner decision is required for this waiver"
        raise RuntimeError(msg)
    return _approval(root, proto, record, record["comment_id"])


def active(root: Path, head: str) -> bool:
    """Select a bound decision for visual sequencing; verification still locks the subject."""
    path = _record_path(root, head)
    return path.is_file() and "comment_id" in json.loads(path.read_text(encoding="utf-8"))
