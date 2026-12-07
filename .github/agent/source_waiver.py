"""Transport and exact-candidate validation for an owner source-review waiver."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

MARKER = "atk-source-waiver:v1"
NAMESPACE = "atk-source-waiver-v1"
LIMIT = 32 * 1024
SUBJECT_KEYS = frozenset({"repository", "head", "base", "tree", "task_digest", "producer_id"})
SCOPE_STATES = frozenset({"no-result", "incomplete", "findings"})
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
FINDING = re.compile(r"finding:[0-9a-f]{64}")
SCOPE = re.compile(r"[a-zA-Z0-9_.-]{1,180}")
ATTACHMENT = re.compile(r"<!-- " + re.escape(MARKER) + r"\n([^\n]+)\n-->")


def canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(request: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(request)).hexdigest()


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_request(request: Any, subject: dict[str, str]) -> None:
    if (not isinstance(request, dict)
            or set(request) != {"version", "subject", "plan_sha256", "findings", "unfinished"}
            or type(request["version"]) is not int or request["version"] != 1
            or request["subject"] != subject or set(subject) != SUBJECT_KEYS
            or not all(_matches(SHA, subject[key]) for key in ("head", "base", "tree"))
            or not _matches(DIGEST, subject["task_digest"])
            or not _matches(DIGEST, request["plan_sha256"])):
        raise ValueError("Owner waiver request does not match the exact source and review plan")
    findings, unfinished = request["findings"], request["unfinished"]
    if (not isinstance(findings, list) or not isinstance(unfinished, dict)
            or not (findings or unfinished) or len(canonical(request)) > LIMIT
            or not all(_matches(FINDING, item) for item in findings)
            or findings != sorted(set(findings))
            or not all(_matches(SCOPE, key) and isinstance(state, str) and state in SCOPE_STATES
                       for key, state in unfinished.items())):
        raise ValueError("Owner waiver requires explicit finding IDs and unfinished scope states")


def attachment(receipt: dict[str, Any]) -> str:
    data = canonical(receipt)
    if len(data) > LIMIT:
        raise ValueError("Owner waiver attachment exceeds its transport limit")
    return "<!-- " + MARKER + "\n" + base64.b64encode(data).decode() + "\n-->"


def extract(body: str) -> dict[str, Any] | None:
    matches = ATTACHMENT.findall(body)
    if not matches and MARKER not in body:
        return None
    if len(matches) != 1 or body.count(MARKER) != 1 or len(matches[0]) > LIMIT * 2:
        raise ValueError("Malformed or ambiguous owner waiver attachment")
    data = base64.b64decode(matches[0], validate=True)
    receipt = json.loads(data)
    if len(data) > LIMIT or not isinstance(receipt, dict) or canonical(receipt) != data:
        raise ValueError("Owner waiver attachment is not canonical")
    return receipt


def validate_receipt(receipt: dict[str, Any], subject: dict[str, str]) -> dict[str, Any]:
    if (set(receipt) != {"request", "signature", "comment_id"}
            or not isinstance(receipt["signature"], str)
            or type(receipt["comment_id"]) is not int or receipt["comment_id"] <= 0):
        raise ValueError("Invalid owner waiver attachment")
    request = receipt["request"]
    validate_request(request, subject)
    return request


def verify_signature(request: dict[str, Any], signature: str, allowed_signers: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="atk-waiver-signature-") as directory:
        path = Path(directory) / "request.sig"
        path.write_text(signature, encoding="utf-8")
        result = subprocess.run(
            ["ssh-keygen", "-Y", "find-principals", "-f", str(allowed_signers), "-s", str(path)],
            capture_output=True, check=False,
        )
        if result.returncode == 0:
            for principal in result.stdout.decode().splitlines():
                verified = subprocess.run(
                    ["ssh-keygen", "-Y", "verify", "-f", str(allowed_signers), "-I", principal,
                     "-n", NAMESPACE, "-s", str(path)], input=canonical(request),
                    capture_output=True, check=False,
                )
                if verified.returncode == 0:
                    return
    raise ValueError("Owner waiver request has no enrolled machine signature")


def command(request: dict[str, Any]) -> str:
    return "/agent waive-source-review " + digest(request)


def verify_decision(receipt: dict[str, Any], comment: Any) -> str:
    """Use current GitHub owner authorization, never a comment on behalf of the owner."""
    request = receipt["request"]
    repository = request["subject"]["repository"]
    owner = repository.split("/", 1)[0].casefold()
    if not isinstance(comment, dict) or not isinstance(comment.get("user"), dict):
        raise ValueError("Authentic repository owner waiver comment is required")
    user = comment["user"]
    issue_pattern = r"https://api\.github\.com/repos/" + re.escape(repository) + r"/issues/[1-9][0-9]*"
    body = comment.get("body")
    heading, separator, reason = body.partition("\n\n") if isinstance(body, str) else ("", "", "")
    if (comment.get("id") != receipt["comment_id"]
            or user.get("type") != "User"
            or str(user.get("login", "")).casefold() != owner
            or comment.get("author_association") != "OWNER"
            or not isinstance(comment.get("created_at"), str)
            or comment["created_at"] != comment.get("updated_at")
            or not isinstance(comment.get("issue_url"), str)
            or not re.fullmatch(issue_pattern, comment["issue_url"], flags=re.IGNORECASE)
            or heading != command(request) or not separator or not reason.strip()
            or len(reason.encode()) > 2000):
        raise ValueError("Owner waiver comment must explicitly accept this exact request and state a reason")
    return reason.strip()
