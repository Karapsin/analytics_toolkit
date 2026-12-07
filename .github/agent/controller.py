"""Trusted, metadata-only GitHub controller. Never execute code from a PR here."""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, overload
from urllib.parse import quote

REVIEW = "agent-review"
SOURCE_WAIVER_MARKER = "atk-source-waiver:v1"
WAIVER_ADMITTED = "Admitted by owner source waiver"
WRITER = "agent:writing"
STATE_TITLE = "GitHub agent integration monitor"
REPAIR_BRANCH = "codex/integration-repair-"
SHA = re.compile(r"[0-9a-f]{40}")
IDENTITIES: dict[tuple[str, str, str], bool] = {}
PI_FINGERPRINTS: dict[str, str] = {}
MODULES: dict[str, Any] = {}


def orchestrator_context(identity: str) -> dict[str, Any]:
    """Opt in to the owner-requested worker roles from approved trusted main."""
    return trusted_module("orchestrator_policy").context(identity)


def activate_automation(gh: Any, app_id: int, checkout: Path) -> dict[str, Any]:
    """Trusted idle supervisor entrypoint; never a source-agent tool."""
    return trusted_module("automation_promotion").run(
        SimpleNamespace(**{name: globals()[name] for name in (
            "command", "policy_path", "authorization_error", "task_metadata", "signing_options"
        )}), gh, app_id, checkout
    )


def trusted_module(name: str) -> Any:
    if name not in MODULES:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
        if spec is None or spec.loader is None:
            raise RuntimeError("Trusted controller module is unavailable.")
        value = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(value)
        MODULES[name] = value
    return MODULES[name]


def task_metadata(gh: GitHub, pr: dict[str, Any]) -> dict[str, Any]:
    proto = trusted_module("task_context")
    body = pr.get("body") or ""
    head = pr["head"]["sha"]
    message = ""
    if (proto.MARKER not in body and proto.ARCHIVE_MARKER not in body
            and pr["user"].get("type") == "Bot"):
        # Older App repairs inherit the already-authorized standing repair task.
        # The immutable signed head is part of this legacy task identity.
        value = proto.repair_context(head, "legacy-repair:" + head)
        actor = value["producer_id"]
    else:
        value = proto.parse(body, api=gh.api)
        if value["source"] in {"standing-integration-repair", "standing-validation-repair"} and pr["user"].get("type") != "Bot":
            raise ValueError("Only the trusted App can inherit the standing repair authority.")
        directory = os.environ.get("AGENT_CONTROL_DIR")
        if not directory:
            raise RuntimeError("Trusted signature checkout is unavailable.")
        message = command("git", "log", "-1", "--format=%B", head, cwd=Path(directory))
        actor = proto.verify_commit(value, message)
        verify_task_images(value, Path(directory), head)
    branch = pr["head"].get("ref", "")
    if branch.startswith(("codex/telegram-feature-", "codex/orchestrator-")) and not trusted_module("review_control").enrolled_feature(
            gh.repository, branch, proto.digest(value)):
        raise ValueError("Feature context does not match the host-owned request.")
    return {"user_task": value, "task_digest": proto.digest(value), "producer_id": actor,
            **({"local_review_required": True} if "\nAgent-Review-Policy: local-v1" in message else {})}


ADMITTED = "Admitted: local review receipt verified"
FRAUD_ACCEPTED = "Pi fix accepted by fraud check"
FRAUD_PENDING = "Pi fix awaiting fraud check"
FRAUD_REJECTED = "Pi fix rejected by fraud check"
RECEIPT_REQUIRED = "Local review receipt required"
PI_MESSAGE = re.compile(r"GitHub agent: (?:conflict|correction|repair|metadata|feature)(?:\n|$)")
MAX_CHAIN = 200


def app_login() -> str:
    return os.environ.get("AGENT_APP_SLUG", "analytics-toolkit-agent-717959") + "[bot]"


def pi_identity_env() -> dict[str, str]:
    """Pi fix commits name the App as author and committer; admission relies on it."""
    login = app_login()
    email = login + "@users.noreply.github.com"
    return {"GIT_AUTHOR_NAME": login, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": login, "GIT_COMMITTER_EMAIL": email}


def pi_signer_fingerprint() -> str | None:
    """SHA256 fingerprint of the Pi controller's own signing key; None fails closed."""
    key = os.environ.get("AGENT_SIGNING_KEY")
    if not key:
        return None
    if key not in PI_FINGERPRINTS:
        try:
            public = Path(key + ".pub")
            text = public.read_text() if public.is_file() else command("ssh-keygen", "-y", "-f", key)
            with tempfile.TemporaryDirectory(prefix="atk-pi-key-") as directory:
                path = Path(directory) / "pi.pub"
                path.write_text(text.strip() + "\n")
                fields = command("ssh-keygen", "-lf", str(path)).split()
        except (OSError, RuntimeError):
            return None
        if len(fields) < 2 or not fields[1].startswith("SHA256:"):
            return None
        PI_FINGERPRINTS[key] = fields[1]
    return PI_FINGERPRINTS[key]


def pi_commit(gh: GitHub, sha: str, user_task: dict[str, Any]) -> bool:
    """A Pi commit is signed by the Pi controller key, App-committed, kind-tagged and task-bound.

    Any other enrolled signer (developer machines, other host roles) is not a Pi
    commit even with an App committer name and a Pi-style message.
    """
    directory, allowed = os.environ.get("AGENT_CONTROL_DIR"), os.environ.get("AGENT_ALLOWED_SIGNERS")
    expected = pi_signer_fingerprint()
    if (not directory or not allowed or expected is None or SHA.fullmatch(sha) is None
            or not signed_head(gh.repository, sha)):
        return False
    work = Path(directory)
    try:
        signer = command("git", "-c", "gpg.ssh.program=/usr/bin/ssh-keygen", "-c",
                         "gpg.ssh.allowedSignersFile=" + allowed, "log", "-1", "--format=%GF", sha, cwd=work)
    except RuntimeError:
        return False
    if signer != expected:
        return False
    if command("git", "log", "-1", "--format=%cn", sha, cwd=work) != app_login():
        return False
    message = command("git", "log", "-1", "--format=%B", sha, cwd=work)
    if PI_MESSAGE.match(message) is None:
        return False
    try:
        trusted_module("task_context").verify_commit(user_task, message)
    except ValueError:
        return False
    return True


def first_parent_chain(head: str, base: str) -> list[str]:
    """Newest-first first-parent commits of head that dev does not contain."""
    directory = os.environ.get("AGENT_CONTROL_DIR")
    if not directory or SHA.fullmatch(head) is None or SHA.fullmatch(base) is None:
        raise ValueError("Trusted history checkout or immutable identities are unavailable")
    work = Path(directory)
    command("git", "fetch", "origin", head, base, cwd=work)
    commits = command("git", "rev-list", "--first-parent", "--max-count=" + str(MAX_CHAIN + 1),
                      head, "--not", base, cwd=work).split()
    if len(commits) > MAX_CHAIN or any(SHA.fullmatch(sha) is None for sha in commits):
        raise ValueError("PR first-parent history is malformed or exceeds its admission bound")
    return commits


def _ancestor(older: str, newer: str) -> bool:
    try:
        command("git", "merge-base", "--is-ancestor", older, newer,
                cwd=Path(os.environ["AGENT_CONTROL_DIR"]))
    except RuntimeError:
        return False
    return True


def _required(summary: str) -> dict[str, Any]:
    return {"state": "required", "summary": summary}


def source_waiver_admission(gh: GitHub, pr: dict[str, Any], base: str,
                            metadata: dict[str, Any]) -> dict[str, Any] | None:
    if SOURCE_WAIVER_MARKER not in (pr.get("body") or ""):
        return None
    proto = trusted_module("source_waiver")
    receipt = proto.extract(pr.get("body") or "")
    if receipt is None:
        return None
    if (pr["user"].get("type") != "User"
            or pr["head"]["ref"].startswith("codex/release-")
            or trusted_module("local_review").extract(pr.get("body") or "") is not None):
        raise ValueError("Owner waiver requires an ordinary feature with no other source approval")
    paths = gh.pages(f"pulls/{pr['number']}/files?per_page=100")
    if any(policy_path(path) for item in paths
           for path in (item["filename"], item.get("previous_filename", ""))):
        raise ValueError("Protected policy changes require independent source review")
    directory, allowed = os.environ.get("AGENT_CONTROL_DIR"), os.environ.get("AGENT_ALLOWED_SIGNERS")
    if not directory or not allowed:
        raise ValueError("Host-owned waiver enrollment is unavailable")
    head = pr["head"]["sha"]
    if not signed_head(gh.repository, head):
        raise ValueError("Owner waiver requires an enrolled feature commit")
    tree = command("git", "rev-parse", head + "^{tree}", cwd=Path(directory))
    subject = dict(repository=gh.repository, head=head, base=base, tree=tree,
                   task_digest=metadata["task_digest"], producer_id=metadata["producer_id"])
    request = proto.validate_receipt(receipt, subject)
    proto.verify_signature(request, receipt["signature"], Path(allowed))
    comment = gh.api(f"issues/comments/{receipt['comment_id']}")
    reason = proto.verify_decision(receipt, comment)
    identity = proto.digest(request)
    summary = (f"Owner accepted {len(request['findings'])} named findings and "
               f"{len(request['unfinished'])} unfinished scopes for this exact head and dev base.\n\n"
               f"Waiver: {identity}\nOwner decision: {comment['html_url']}\nReason: {reason}")
    return {"state": "waived", "summary": summary, "waiver_id": identity}


def admission(gh: GitHub, pr: dict[str, Any], base: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Classify a head: receipted, Pi fix on a receipted head, or not admissible.

    Returns {"state": "admitted"|"fraud"|"required", ...}. Malformed or forged
    provenance raises; a merely uncovered head is "required" (never a failure).
    """
    head = pr["head"]["sha"]
    waiver = source_waiver_admission(gh, pr, base, metadata)
    if waiver is not None:
        return waiver
    if pr["user"].get("type") == "Bot":
        chain = first_parent_chain(head, base)
        if not chain or not all(pi_commit(gh, sha, metadata["user_task"]) for sha in chain):
            return _required("App-authored PRs are admitted only when every first-parent commit "
                             "since dev is a host-signed Pi fix commit.")
        anchor = command("git", "rev-parse", chain[-1] + "^", cwd=Path(os.environ["AGENT_CONTROL_DIR"]))
        return {"state": "fraud", "anchor": anchor, "fix_commits": chain[::-1],
                "summary": pr.get("title", "Pi-authored PR"), "reviewer": "none (App-authored)"}
    proto = trusted_module("local_review")
    receipt = proto.extract(pr.get("body") or "")
    if receipt is None:
        if metadata.get("local_review_required"):
            raise ValueError("Signed local-review policy requires a matching receipt")
        return _required("No signed local review receipt is attached. Publish through the local "
                         "git_workflow so a fresh local reviewer signs this exact head.")
    payload = receipt.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Malformed local review payload")
    directory, allowed = os.environ.get("AGENT_CONTROL_DIR"), os.environ.get("AGENT_ALLOWED_SIGNERS")
    if not directory or not allowed:
        raise ValueError("Host-owned reviewer enrollment is unavailable")
    reviewed_head = payload.get("head")
    if not isinstance(reviewed_head, str) or not reviewed_head:
        raise ValueError("Malformed local review head")
    fixes: list[str] = []
    if reviewed_head != head:
        chain = first_parent_chain(head, base)
        if reviewed_head not in chain:
            return _required("The local review receipt does not cover this head or any first-parent "
                             "ancestor of it; a new local review is required.")
        fixes = chain[:chain.index(reviewed_head)]
        if not all(pi_commit(gh, sha, metadata["user_task"]) for sha in fixes):
            # Anti-laundering: only host-signed Pi fixes may follow the receipted head.
            return _required("Commits after the locally reviewed head are not all host-signed Pi "
                             "fix commits; a new local review receipt is required.")
    tree = command("git", "rev-parse", reviewed_head + "^{tree}", cwd=Path(directory))
    reviewed_base = payload.get("base")
    producer, task_digest = metadata["producer_id"], metadata["task_digest"]
    if reviewed_head != head:
        if not signed_head(gh.repository, reviewed_head):
            raise ValueError("The locally reviewed head must have an enrolled signature")
        context = trusted_module("task_context")
        message = command("git", "log", "-1", "--format=%B", reviewed_head, cwd=Path(directory))
        actors = re.findall(r"^" + context.PRODUCER + r": ([A-Za-z0-9:-]{1,160})$", message, re.M)
        hashes = re.findall(r"^" + context.TRAILER + r": ([0-9a-f]{64})$", message, re.M)
        evidence = re.findall(r"^" + context.EVIDENCE_TRAILER + r": ([0-9a-f]{64})$", message, re.M)
        if len(actors) != 1 or len(hashes) != 1 or len(evidence) > 1:
            raise ValueError("Original local review commit has invalid task provenance")
        producer, task_digest = actors[0], (evidence or hashes)[0]
    payload = proto.validate_binding(receipt, repository=gh.repository, head=reviewed_head, base=reviewed_base,
        tree=tree, task_digest=task_digest, producer_id=producer)
    proto.verify_signature(receipt, Path(allowed))
    reviewer = payload["reviewer_id"] + " (" + payload.get("reviewer_runtime", "codex") + ")"
    if fixes:
        return {"state": "fraud", "anchor": reviewed_head, "fix_commits": fixes[::-1],
                "summary": payload["summary"], "reviewer": reviewer, "receipt": proto.digest(receipt)}
    if reviewed_base != base and not _ancestor(str(reviewed_base), base):
        return _required("The local review base is not part of current dev; a new local review is required.")
    return {"state": "admitted", "summary": payload["summary"], "reviewer": reviewer,
            "receipt": proto.digest(receipt)}


def _post_review(gh: GitHub, pr: dict[str, Any], base: str, existing: dict[str, Any] | None,
                 conclusion: str | None, title: str, summary: str) -> None:
    output = existing.get("output", {}) if existing else {}
    status = "in_progress" if conclusion is None else "completed"
    if (existing and existing.get("status") == status and existing.get("conclusion") == conclusion
            and output.get("title") == title and output.get("summary") == summary[:60000]):
        return  # Idempotent: never repost an identical decision.
    gh.api("check-runs", "POST", {"name": REVIEW, "head_sha": pr["head"]["sha"], "external_id": base,
        "status": status, **({"conclusion": conclusion} if conclusion else {}),
        "output": {"title": title, "summary": summary[:60000]}})


def admit_local_review(gh: GitHub, pr: dict[str, Any], base: str, metadata: dict[str, Any],
                       existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Post the admission decision; never ask a GitHub model to repeat local review.

    Uncovered heads get ``action_required`` (never ``failure``), so no correction
    loop starts. Pi-fix heads wait for the narrow fraud check.
    """
    result = admission(gh, pr, base, metadata)
    head, number = pr["head"]["sha"], pr["number"]
    controls = trusted_module("review_control")
    role = trusted_module("fraud_review")
    if result["state"] == "fraud":
        stored = role.current(gh.repository, number, head, metadata["task_digest"])
        if stored is not None and stored["decision"] == "accept":
            result = dict(result, state="accepted", verdict=stored["reason"])
        elif stored is not None:
            # Recover an interrupted rejection: the correction scope owns the next step.
            controls.require_correction(gh.repository, number, head, metadata["task_digest"],
                "Fraud check rejected this Pi fix:\n" + stored["reason"], pr.get("title", "PR changes"),
                expected=controls.correction_snapshot(gh.repository, number))
            result = dict(result, state="rejected", verdict=stored["reason"])
    if not _current_discovery_target(gh, pr, base):
        raise ValueError("PR changed during local review verification")
    if result["state"] == "waived":
        controls.assess(gh.repository, number, head, metadata["task_digest"], result["summary"])
        _post_review(gh, pr, base, existing, "success", WAIVER_ADMITTED, result["summary"])
    elif result["state"] == "admitted":
        controls.assess(gh.repository, number, head, metadata["task_digest"], result["summary"])
        _post_review(gh, pr, base, existing, "success", ADMITTED, result["summary"]
                     + "\n\nReviewer: " + result["reviewer"] + "; receipt: " + result["receipt"])
    elif result["state"] == "accepted":
        _accept_fraud_review(gh, pr, base, metadata["task_digest"], result, existing)
    elif result["state"] == "rejected":
        _post_review(gh, pr, base, existing, "action_required", FRAUD_REJECTED, result["verdict"])
    elif result["state"] == "fraud":
        _post_review(gh, pr, base, existing, None, FRAUD_PENDING,
                     "Pi fix commits since the admitted source await the read-only fraud check: "
                     + ", ".join(result["fix_commits"]))
    else:
        _post_review(gh, pr, base, existing, "action_required", RECEIPT_REQUIRED, result["summary"])
    return result


def _accept_fraud_review(gh: GitHub, pr: dict[str, Any], base: str, digest: str,
                         result: dict[str, Any], existing: dict[str, Any] | None) -> None:
    changes = result["summary"] + "\n\nPi fix commits: " + ", ".join(result["fix_commits"])
    trusted_module("review_control").assess(gh.repository, pr["number"], pr["head"]["sha"], digest, changes)
    _post_review(gh, pr, base, existing, "success", FRAUD_ACCEPTED, changes
                 + "\n\nFraud check: " + result["verdict"] + "\nLocal reviewer: " + result["reviewer"])


def record_fraud_verdict(gh: GitHub, task: dict[str, Any], verdict: Any) -> dict[str, str]:
    """Worker entrypoint: bind a read-only fraud verdict to the discovered Pi-fix head.

    accept -> assessment + agent-review success; reject -> CAS-queued correction
    carrying the reason (a Pi correction fixes it) + agent-review action_required.
    """
    role = trusted_module("fraud_review")
    number = task.get("number")
    if task.get("kind") != role.KIND or type(number) is not int or number <= 0:
        raise ValueError("Not a fraud-review task")
    verdict = role.validate(verdict)
    controls = trusted_module("review_control")
    snapshot = controls.correction_snapshot(gh.repository, number)
    pr = publication_authority(gh, task)
    metadata = task_metadata(gh, pr)
    result = admission(gh, pr, task["base"], metadata)
    if (result["state"] != "fraud" or result["fix_commits"] != task.get("fix_commits")
            or result["anchor"] != task.get("anchor")):
        raise RuntimeError("Fraud-review target changed; discard the stale verdict.")
    reason, digest, head = role.explanation(verdict), metadata["task_digest"], task["head"]
    # Record first: a stale reject can never queue a correction on an accepted head.
    if not role.record(gh.repository, number, head, task["base"], digest, verdict["decision"], reason):
        raise RuntimeError("A different fraud-review verdict is already recorded for this head.")
    if verdict["decision"] == "reject" and not controls.require_correction(
            gh.repository, number, head, digest, "Fraud check rejected this Pi fix:\n" + reason,
            pr.get("title", "PR changes"), expected=snapshot):
        # The stored reject is recovered by discovery against the then-current scope.
        raise RuntimeError("Correction findings changed during the fraud check; preserve the newer request.")
    existing = review_check(gh.checks(head), task["base"], int(os.environ.get("AGENT_APP_ID", "0") or 0))
    if not _current_discovery_target(gh, pr, task["base"]):
        return {"fraud_review": "recorded"}  # Discovery re-derives the check from the stored verdict.
    if verdict["decision"] == "accept":
        _accept_fraud_review(gh, pr, task["base"], digest, dict(result, verdict=reason), existing)
        return {"fraud_review": "accepted"}
    _post_review(gh, pr, task["base"], existing, "action_required", FRAUD_REJECTED, reason)
    marker = f"<!-- agent-fraud-review-{head}-{digest} -->"
    if not any(marker in item["body"] for item in gh.pages(f"issues/{number}/comments?per_page=100")):
        gh.comment(number, marker + "\nThe fraud check rejected this Pi fix (test/CI weakening):\n\n"
                   + reason + "\n\nA Pi correction agent is queued to restore the checks.")
    return {"fraud_review": "rejected"}


def rejection_check(gh: GitHub, pr: dict[str, Any], base: str, reason: str,
                    changes: str) -> None:
    if not _current_discovery_target(gh, pr, base):
        return
    gh.api("check-runs", "POST", {"name": REVIEW, "head_sha": pr["head"]["sha"],
        "external_id": base, "status": "completed", "conclusion": "failure",
        "output": {"title": "Provenance rejected; awaiting user", "summary": reason[:60000]}})
    if _current_discovery_target(gh, pr, base):
        trusted_module("review_control").pause(gh, pr, reason, changes)


def verify_correction_plan(task: dict[str, Any], artifact: Path) -> None:
    """Plan review is retired; a legacy receipt, when supplied, must still bind."""
    if not (artifact / "plan-review.json").exists():
        return
    receipt = json.loads((artifact / "plan-review.json").read_text())
    plan = (artifact / "approved-plan.md").read_text()
    expected_hash = hashlib.sha256((task["task_digest"] + task["base"] + plan + task["head"]).encode()).hexdigest()
    if (any(receipt.get(key) != task.get(key) for key in
            ("head", "base", "task_digest", "producer_id", "plan_hash"))
            or task.get("plan_hash") != expected_hash or receipt.get("approved") is not True
            or receipt.get("mode") != "read-only"
            or not str(receipt.get("reviewer_id", "")).startswith("plan-reviewer:")
            or receipt["reviewer_id"] == task["producer_id"]):
        raise RuntimeError("A supplied legacy correction plan receipt does not bind this exact task and head.")


@overload
def command(*args: str, cwd: Path | None = None, data: str | None = None,
            raw_stdout: Literal[False] = False, env: dict[str, str] | None = None) -> str: ...


@overload
def command(*args: str, cwd: Path | None = None, data: str | None = None,
            raw_stdout: Literal[True], env: dict[str, str] | None = None) -> bytes: ...


@overload
def command(*args: str, cwd: Path | None = None, data: str | None = None,
            raw_stdout: bool, env: dict[str, str] | None = None) -> str | bytes: ...


def command(*args: str, cwd: Path | None = None, data: str | None = None,
            raw_stdout: bool = False, env: dict[str, str] | None = None) -> str | bytes:
    result = subprocess.run(
        args,
        cwd=cwd,
        input=data.encode("utf-8") if raw_stdout and data is not None else data,
        text=not raw_stdout,
        capture_output=True,
        timeout=180,
        env=dict(os.environ, **(env or {}), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null"),
    )
    if result.returncode:
        stderr = (result.stderr[:7200].decode("utf-8", errors="replace")[:1800]
                  if raw_stdout else result.stderr[:1800])
        raise RuntimeError(f"{args[0]} {args[1]} failed: {stderr}")
    return result.stdout if raw_stdout else result.stdout.strip()


class GitHub:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def api(self, path: str, method: str = "GET", data: Any = None) -> Any:
        args = ["gh", "api", f"repos/{self.repository}/{path}", "--method", method]
        if data is not None:
            args.extend(["--input", "-"])
        text = command(*args, data=json.dumps(data) if data is not None else None)
        return json.loads(text) if text else None

    def pages(self, path: str, key: str | None = None) -> list[dict[str, Any]]:
        pages = json.loads(command("gh", "api", f"repos/{self.repository}/{path}",
                                   "--paginate", "--slurp"))
        return [item for page in pages for item in (page[key] if key else page)]

    def pulls(self) -> list[dict[str, Any]]:
        return self.pages("pulls?state=open&base=dev&per_page=100")

    def pull(self, number: int) -> dict[str, Any]:
        return self.api(f"pulls/{number}")

    def base(self) -> str:
        return self.api("git/ref/heads/dev")["object"]["sha"]

    def checks(self, head: str) -> list[dict[str, Any]]:
        return self.pages(f"commits/{head}/check-runs?filter=latest&per_page=100", "check_runs")

    def comment(self, number: int, body: str) -> None:
        self.api(f"issues/{number}/comments", "POST", {"body": body[:60000]})

    def label(self, number: int, *, acquire: bool) -> None:
        controls = trusted_module("review_control")
        pr = self.pull(number)
        if pr["state"] == "open":
            controls.status_transition(self, number, pr["head"]["sha"],
                (lambda fresh: WRITER) if acquire else (lambda fresh: None),
                remove=frozenset() if acquire else frozenset({WRITER}))


def trusted(pr: dict[str, Any], repository: str) -> bool:
    author = pr.get("user", {})
    owner = repository.split("/")[0]
    app = app_login()
    own = author.get("type") == "User" and author.get("login", "").casefold() == owner.casefold()
    repair = (author.get("type") == "Bot" and author.get("login") == app
              and pr["head"].get("ref", "").startswith(REPAIR_BRANCH))
    return (not pr["draft"] and pr["base"]["ref"] == "dev" and
            pr["head"].get("repo") is not None and
            pr["head"]["repo"]["full_name"] == repository and pr["state"] == "open"
            and (own or repair or (author.get("type") == "Bot" and author.get("login") == app
                 and trusted_module("review_control").enrolled_feature(repository, pr["head"].get("ref", "")))))


def signed_head(repository: str, head: str) -> bool:
    """Verify the immutable tree using host-owned keys, never a PR's key registry."""
    allowed = os.environ.get("AGENT_ALLOWED_SIGNERS")
    directory = os.environ.get("AGENT_CONTROL_DIR")
    if not allowed or not directory or SHA.fullmatch(head) is None:
        return False
    try:
        registry = Path(allowed).read_bytes()
        identity = (repository, head, hashlib.sha256(registry).hexdigest())
        if identity not in IDENTITIES:
            work = Path(directory)
            command("git", "fetch", "origin", head, cwd=work)
            raw = command("git", "cat-file", "commit", head, cwd=work)
            if "\ngpgsig -----BEGIN SSH SIGNATURE-----\n" not in raw.split("\n\n", 1)[0] + "\n":
                return False
            command("git", "-c", "gpg.ssh.program=/usr/bin/ssh-keygen", "-c",
                    "gpg.ssh.allowedSignersFile=" + allowed, "verify-commit", head, cwd=work)
            IDENTITIES[identity] = True
        return True
    except (OSError, RuntimeError):
        return False


def policy_path(path: str) -> bool:
    # Claude/Codex runtime parity: reviewer/runtime configuration is protected.
    return (path.startswith((".github/agent/", ".codex/", ".claude/")) or path in {
        ".github/workflows/github-agent.yml", ".github/workflows/agent-dispatch.yml",
        ".github/workflows/agent-visual.yml", ".github/workflows/publish.yml",
        ".github/workflows/agent-visual-profile.yml",
        ".github/required-workflows.json", "agent_tools/machine_signing.py",
        "agent_tools/sql_explorer_visual_render.py",
        ".mcp.json", "agent_tools/agent_runtimes.py", "CLAUDE.md"})


def authorization_error(gh: GitHub, pr: dict[str, Any], require_policy: bool = True, *,
                        recover: bool = True) -> str | None:
    head = pr["head"]["sha"]
    if not trusted(pr, gh.repository) or not signed_head(gh.repository, head):
        return "Only the repository owner's PRs signed by an enrolled machine are automated."
    if not require_policy:
        return None  # Proposals can be inspected/repaired; protected activation still needs approval.
    files = gh.pages(f"pulls/{pr['number']}/files?per_page=100")
    if not any(policy_path(path) for item in files
               for path in (item["filename"], item.get("previous_filename", ""))):
        return None
    owner = gh.repository.split("/")[0].casefold()
    approval = "/agent approve-policy " + head
    controls = trusted_module("review_control")
    snapshot = controls.authority_snapshot(gh.repository, pr["number"], head)
    comments = gh.pages(f"issues/{pr['number']}/comments?per_page=100")
    approvals = [
        datetime.fromisoformat(comment.get("created_at", "1970-01-01T00:00:00Z")
                               .replace("Z", "+00:00")).timestamp()
        for comment in comments if comment["user"].get("type") == "User"
        and comment["user"]["login"].casefold() == owner
        and comment["body"].strip() == approval]
    if approvals:
        if not recover:
            # UI observation never processes comments into private authority.
            # A changed/newer record or a non-owner hold keeps the denial.
            current = controls.authority_snapshot(gh.repository, pr["number"], head)
            if (current == snapshot
                    and (current[0] is None or current[0]["reason"].startswith("Owner disapproved"))
                    and all(max(approvals) > item["created"] for item in current if item is not None)):
                return None
            return "Policy approval recovery blocked by newer authority or an active hold."
        if controls.recover_policy_comment(
                gh.repository, pr["number"], head, max(approvals), expected=snapshot):
            return None
        return "Policy approval recovery blocked by newer authority or an active hold."
    if (os.environ.get("AGENT_STATE_DIR")
            and controls.approved(gh.repository, pr["number"], head)):
        return None
    return "Policy changes require the owner's exact-head approval comment: `" + approval + "`."


def approval_attention(gh: GitHub, pr: dict[str, Any], app_id: int) -> bool:
    """Pure display projection; normal authorization owns decision recovery."""
    controls = trusted_module("review_control")
    if controls.display_work_pending(gh, pr):
        return False  # Current holds are classified separately, never approval readiness.
    return bool(authorization_error(gh, pr, recover=False)) and approval_ready(
        pr, gh.checks(pr["head"]["sha"]), gh.base(), app_id)


def signing_options() -> list[str]:
    key = os.environ.get("AGENT_SIGNING_KEY")
    if not key:
        raise RuntimeError("Private controller signing key is not configured.")
    return ["-c", "gpg.format=ssh", "-c", "gpg.ssh.program=/usr/bin/ssh-keygen",
            "-c", "user.signingkey=" + key, "-c", "commit.gpgsign=true"]


def review_check(checks: list[dict[str, Any]], base: str, app_id: int) -> dict[str, Any] | None:
    return next((check for check in checks if check["name"] == REVIEW
                 and check.get("app", {}).get("id") == app_id
                 and check.get("external_id") == base), None)


def fast_check(checks: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((check for check in checks if check["name"] == "fast-checks"
                 and check.get("app", {}).get("slug") == "github-actions"), None)


def ready(pr: dict[str, Any], checks: list[dict[str, Any]], base: str, app_id: int) -> bool:
    review, fast = review_check(checks, base, app_id), fast_check(checks)
    return (pr.get("mergeable") is True and not any(label["name"] in {WRITER, "agent:needs-user"} for label in pr["labels"])
            and review is not None and review.get("conclusion") == "success"
            and fast is not None and fast.get("conclusion") == "success")


def approval_ready(pr: dict[str, Any], checks: list[dict[str, Any]], base: str, app_id: int) -> bool:
    """Policy approval is actionable only after other current-head gates pass."""
    candidate = dict(pr, labels=[label for label in pr.get("labels", [])
                                if label["name"] != "agent:needs-user"])
    return ready(candidate, checks, base, app_id)


def merge_waiver(gh: GitHub, pr: dict[str, Any], base: str, metadata: dict[str, Any],
                 check: dict[str, Any]) -> str | None:
    """Return the current owner decision for a waived merge, or fail closed."""
    title = (check.get("output") or {}).get("title")
    if title != WAIVER_ADMITTED and SOURCE_WAIVER_MARKER not in (pr.get("body") or ""):
        return None
    waiver = source_waiver_admission(gh, pr, base, metadata)
    if (title != WAIVER_ADMITTED or waiver is None
            or check["output"].get("summary") != waiver["summary"]):
        raise ValueError("Owner waiver changed after GitHub admission")
    return waiver["waiver_id"]


def monitor(gh: GitHub) -> tuple[int, dict[str, Any]]:
    cached = _stored_state()
    if cached is not None:
        return cached["issue"], cached
    issues = gh.pages("issues?state=open&labels=agent:state&per_page=100")
    issue = next((item for item in issues if item["title"] == STATE_TITLE), None)
    if issue is None:
        state: dict[str, Any] = {
            "started": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(), "runs": {}
        }
        issue = gh.api("issues", "POST", {"title": STATE_TITLE, "labels": ["agent:state"],
                                          "body": json.dumps(state, indent=2)})
    state = json.loads(issue["body"])
    state.setdefault("runs", {})
    state["issue"] = issue["number"]
    save_monitor(gh, state)
    return issue["number"], state


def dispatch(gh: GitHub, operation: str, value: Any) -> None:
    issue, _ = monitor(gh)
    gh.comment(issue, "<!-- github-agent-dispatch\n"
               + json.dumps({"operation": operation, "value": value}) + "\n-->")


def _stored_state() -> dict[str, Any] | None:
    directory = os.environ.get("AGENT_STATE_DIR")
    if not directory:
        return None
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path / "monitor.sqlite3") as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, body TEXT)")
        row = connection.execute("SELECT body FROM state WHERE id=1").fetchone()
    return json.loads(row[0]) if row else None


def save_monitor(gh: GitHub, state: dict[str, Any]) -> None:
    # Persist full history privately, publish only bounded unresolved status.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    state["runs"] = {key: run for key, run in state["runs"].items()
                     if run.get("needs") or run["status"] != "completed"
                     or run.get("updated", cutoff) >= cutoff}
    unresolved = {key: value for key, value in state["runs"].items() if value.get("needs")}
    body = json.dumps({"started": state["started"], "tracked_runs": len(state["runs"]),
                       "outstanding_failures": len(unresolved),
                       "runs": dict(list(unresolved.items())[-15:])}, indent=2)
    if body != state.get("published"):
        gh.api(f"issues/{state['issue']}", "PATCH", {"body": body[:60000]})
        state["published"] = body
    directory = os.environ.get("AGENT_STATE_DIR")
    if directory:
        _stored_state()
        with sqlite3.connect(Path(directory) / "monitor.sqlite3") as connection:
            connection.execute("INSERT OR REPLACE INTO state VALUES (1, ?)", (json.dumps(state),))


def _record_run(gh: GitHub, state: dict[str, Any], run: dict[str, Any]) -> None:
    previous = state["runs"].setdefault(str(run["id"]), {})
    unchanged = (previous.get("status"), previous.get("conclusion"), previous.get("attempt")) == (
        run["status"], run["conclusion"], run["run_attempt"])
    candidate = re.fullmatch(r"agent integration ([0-9a-f]{40}) PR (\d+)", run.get("display_title", ""))
    tested_sha = candidate.group(1) if candidate else run["head_sha"]
    if candidate:
        previous["candidate"] = tested_sha
        previous["pull_number"] = int(candidate.group(2))
        pr = gh.pull(previous["pull_number"])
        previous["merged"] = bool(pr.get("merged"))
        previous["closed_unmerged"] = pr.get("state") == "closed" and not previous["merged"]
        if previous["merged"]:
            tested_sha = pr["merge_commit_sha"]
    previous.update(sha=tested_sha, status=run["status"], conclusion=run["conclusion"],
                    url=run["html_url"], event=run["event"], attempt=run["run_attempt"],
                    updated=run["updated_at"])
    previous["workflow"] = run.get("path", previous.get("workflow", ".github/workflows/sql-integration.yml"))
    if previous.get("closed_unmerged"):
        previous["needs"] = []
    if run["status"] == "completed" and not unchanged and not previous.get("closed_unmerged"):
        jobs = gh.pages(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100", "jobs")
        grouped: dict[str, list[Any]] = {}
        for job in jobs:
            grouped.setdefault(job["name"], []).append(job["conclusion"])
        previous["green"] = sorted(name for name, results in grouped.items()
                                   if all(result == "success" for result in results))
        previous["needs"] = sorted(name for name, results in grouped.items()
                                   if any(result not in {"success", "skipped"} for result in results)
                                   or "success" in results and "skipped" in results)
        if run["conclusion"] != "success" and not previous["needs"]:
            previous["needs"] = ["workflow completion"]


def _resolve_runs(gh: GitHub, state: dict[str, Any]) -> None:
    ancestry: dict[tuple[str, str], bool] = {}
    for failure in state["runs"].values():
        for green in state["runs"].values():
            if failure.get("workflow", ".github/workflows/sql-integration.yml") != green.get("workflow", ".github/workflows/sql-integration.yml"):
                continue
            if green["status"] != "completed" or not green.get("merged", True):
                continue
            common = set(failure.get("needs", [])) & set(green.get("green", []))
            if not common or green.get("updated", "") < failure.get("updated", ""):
                continue
            pair = (failure["sha"], green["sha"])
            if pair not in ancestry:
                ancestry[pair] = pair[0] == pair[1] or gh.api(
                    f"compare/{pair[0]}...{pair[1]}")["status"] in {"ahead", "identical"}
            if ancestry[pair]:
                failure["needs"] = sorted(set(failure["needs"]) - common)
                failure["verified_by"] = green["url"]


def _integration_tasks(gh: GitHub, state: dict[str, Any], base: str,
                       pulls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    failures = [int(key) for key, run in state["runs"].items()
                if run.get("needs") and run.get("merged", True)]
    if not failures or any(pr["head"]["ref"].startswith(REPAIR_BRANCH) for pr in pulls):
        return []
    for key, run in state["runs"].items():
        if int(key) not in failures:
            continue
        if "workflow completion" in run.get("needs", []) and time.time() >= run.get("retry_after", 0):
            dispatch(gh, "rerun", int(key))
            run["retry_after"] = time.time() + 1800
            return []
    current = [r for r in state["runs"].values() if r["sha"] == base]
    if any(r["status"] != "completed" for r in current):
        return []
    # Historical failures are evidence for a repair PR, not a reason to run
    # another matrix on every new dev SHA. The final repair candidate is tested
    # before its merge by the same path as ordinary PRs.
    proto = trusted_module("task_context")
    producer = "standing-repair:" + base
    validation = any(state["runs"][str(run)].get("workflow", "").endswith(("tests.yml", "compatibility.yml"))
                     for run in failures)
    context = proto.repair_context(base, producer, validation=validation)
    task = {"kind": "repair", "number": 0, "head": base, "base": base,
             "branch": REPAIR_BRANCH + base[:12], "runs": failures,
             "producer_id": producer, "user_task": context, "task_digest": proto.digest(context)}
    evidence = trusted_module("repair_evidence")
    task["failure_key"] = evidence.fingerprint([
        {"run": run, "needs": sorted(state["runs"][str(run)].get("needs", []))}
        for run in sorted(failures)])
    task["failure_scopes"] = sorted({
        state["runs"][str(run)].get("workflow", ".github/workflows/sql-integration.yml") + ":" + name
        for run in failures for name in state["runs"][str(run)].get("needs", [])})
    try:
        inventory = evidence.inventory(gh, failures)
    except RuntimeError as exc:
        if not (str(exc).startswith("gh api failed:")
                and re.search(r"\(HTTP 5[0-9]{2}\)", str(exc))):
            raise
        # Defer only repair discovery; preserve PR tasks and monitor retry state.
        return []
    task["evidence_key"] = evidence.fingerprint(inventory)
    return [] if evidence.blocked(task) else [task]


def _current_discovery_target(gh: GitHub, pr: dict[str, Any], base: str) -> bool:
    """Refuse stale denial effects; GitHub GET and POST are not a transaction."""
    fresh = gh.pull(pr["number"])
    return (trusted(fresh, gh.repository) and fresh["number"] == pr["number"]
            and fresh["head"]["sha"] == pr["head"]["sha"]
            and fresh["head"]["ref"] == pr["head"]["ref"]
            and (fresh.get("body") or "") == (pr.get("body") or "")
            and not any(label["name"] == WRITER for label in fresh.get("labels", []))
            and gh.base() == base)


def discover(gh: GitHub, app_id: int) -> dict[str, Any]:
    issue, state = monitor(gh)
    next_cursor = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    # Cursor overlaps by a minute; active runs are always polled by immutable ID.
    runs = gh.pages("actions/workflows/sql-integration.yml/runs?branch=dev&per_page=100&created=%3E%3D"
                    + quote(state.get("cursor", state["started"]), safe=""), "workflow_runs")
    for workflow in ("tests.yml", "compatibility.yml"):
        for run in gh.pages("actions/workflows/" + workflow + "/runs?branch=dev&per_page=100&created=%3E%3D"
                            + quote(state.get("cursor", state["started"]), safe=""), "workflow_runs"):
            if (run.get("event") == "push" and run.get("head_branch") == "dev"
                    and run.get("path") == ".github/workflows/" + workflow):
                runs.append(dict(run, path=".github/workflows/" + workflow))
    for run in runs:
        _record_run(gh, state, run)
    for key, run in list(state["runs"].items()):
        if run["status"] != "completed" or run.get("needs") or run.get("pull_number") and not run.get("merged") and not run.get("closed_unmerged"):
            try:
                metadata = gh.api(f"actions/runs/{key}")
            except RuntimeError as exc:
                if not (str(exc).startswith("gh api failed:")
                        and re.search(r"\(HTTP 5[0-9]{2}\)", str(exc))):
                    raise
                continue
            _record_run(gh, state, metadata)
    state["cursor"] = next_cursor
    _resolve_runs(gh, state)
    base = gh.base()
    pulls = gh.pulls()
    tasks = []
    for pr in sorted(pulls, key=lambda item: item["number"]):
        if not trusted(pr, gh.repository):
            continue
        author = pr["user"]
        if author["type"] != "Bot":
            permission = gh.api(f"collaborators/{author['login']}/permission")["permission"]
            if permission not in {"admin", "write", "maintain"}:
                continue
        elif not (pr["head"]["ref"].startswith(REPAIR_BRANCH)
                  or trusted_module("review_control").enrolled_feature(gh.repository, pr["head"]["ref"])):
            continue
        pr = gh.pull(pr["number"])
        if not trusted(pr, gh.repository):
            continue
        head = pr["head"]["sha"]
        if any(label["name"] == WRITER for label in pr.get("labels", [])):
            continue
        checks = gh.checks(head)
        existing = review_check(checks, base, app_id)
        if not signed_head(gh.repository, head):
            if ((existing is None or existing.get("output", {}).get("title") != "Authorization required")
                    and _current_discovery_target(gh, pr, base)):
                gh.api("check-runs", "POST", {"name": REVIEW, "head_sha": head,
                    "external_id": base, "status": "completed", "conclusion": "action_required",
                    "output": {"title": "Authorization required", "summary":
                               "Only enrolled-machine signed heads are automated."}})
            continue
        if not _current_discovery_target(gh, pr, base):
            continue
        controls = trusted_module("review_control")
        if controls.paused(gh, pr):
            controls.reconcile_label(gh, pr, approval_required=False)
            continue
        try:
            metadata = task_metadata(gh, pr)
        except (RuntimeError, ValueError, OSError) as exc:
            if signed_head(gh.repository, head):
                rejection_check(gh, pr, base, str(exc), pr.get("title", "Missing user task context"))
            continue
        denial = authorization_error(gh, pr, False)
        if denial:
            if ((existing is None or existing.get("output", {}).get("summary") != denial)
                    and _current_discovery_target(gh, pr, base)):
                gh.api("check-runs", "POST", {"name": REVIEW, "head_sha": head,
                    "external_id": base, "status": "completed", "conclusion": "action_required",
                    "output": {"title": "Authorization required", "summary": denial}})
            continue
        approval_required = bool(authorization_error(gh, pr)) and approval_ready(pr, checks, base, app_id)
        if not controls.reconcile_label(gh, pr, approval_required=approval_required,
                approval_check=lambda fresh: approval_attention(gh, fresh, app_id)):
            continue
        fast = fast_check(checks)
        comparison = gh.api(f"compare/{base}...{head}")
        kind = "conflict" if pr.get("mergeable") is False or comparison["behind_by"] > 0 else "review"
        correction = controls.correction(gh.repository, pr["number"], head, metadata["task_digest"])
        if existing and existing.get("conclusion") == "failure":
            # Historical Pi review rejections still route to a correction.
            correction = correction or {"reason": existing.get("output", {}).get("summary", "Reviewer requested changes."),
                                        "changes": pr.get("title", "PR changes")}
        if fast and fast["conclusion"] in {"failure", "cancelled", "timed_out"}:
            reason = "Fast CI failed; correct the failing checks: " + fast.get("html_url", "")
            correction = correction or {"reason": reason, "changes": pr.get("title", "PR changes")}
        files: list[dict[str, Any]] = []
        if correction:
            kind = "correction"
        else:
            files = gh.pages(f"pulls/{pr['number']}/files?per_page=100")
            fragments = [item["filename"] for item in files
                         if item["filename"].startswith("agent_tools/changelog/")
                         and item["filename"].endswith(".md") and item.get("status") != "removed"]
            problems = []
            for path in fragments:
                content = gh.api(f"contents/{quote(path, safe='/')}?ref={head}")
                try:
                    bullet = base64.b64decode(content["content"]).decode("utf-8").strip()
                except (KeyError, ValueError, UnicodeError):
                    problems.append(path + ": fragment must contain UTF-8 text.")
                    continue
                if not bullet.startswith("- ") or "\n" in bullet or "\r" in bullet:
                    problems.append(path + ": fragment must contain one concise `- ` bullet.")
            if problems:
                kind = "correction"
                correction = {"reason": "Changelog metadata cannot be folded; correct these fragments:\n"
                              + "\n".join(problems), "changes": pr.get("title", "PR changes")}
            elif kind == "review" and fragments:
                kind = "metadata"
        if kind == "review":
            # Admission state: no Pi model reviews source. A verified local receipt,
            # or Pi fixes on a receipted head accepted by the fraud check, admit it.
            possible_waiver = (SOURCE_WAIVER_MARKER in (pr.get("body") or "")
                               or ((existing or {}).get("output") or {}).get("title") == WAIVER_ADMITTED)
            if (existing and existing.get("status") == "completed" and existing.get("conclusion") == "success"
                    and not possible_waiver):
                if approval_required:
                    paths = sorted({path for item in files for path in (item["filename"], item.get("previous_filename", ""))
                                    if policy_path(path)})
                    controls.approval_notice(gh, pr, paths, metadata["user_task"])
                continue
            try:
                outcome = admit_local_review(gh, pr, base, metadata, existing)
            except (KeyError, RuntimeError, ValueError, OSError) as error:
                if possible_waiver:
                    _post_review(gh, pr, base, existing, "action_required", RECEIPT_REQUIRED, str(error))
                    continue
                rejection_check(gh, pr, base, str(error), pr.get("title", "Local review provenance"))
                continue
            if outcome["state"] == "fraud":
                tasks.append({"kind": trusted_module("fraud_review").KIND, "number": pr["number"],
                              "head": head, "base": base, "branch": pr["head"]["ref"], **metadata,
                              "anchor": outcome["anchor"], "fix_commits": outcome["fix_commits"]})
            continue
        tasks.append({"kind": kind, "number": pr["number"], "head": head,
                      "base": base, "branch": pr["head"]["ref"], **metadata,
                      **({"rejection": correction} if correction else {})})
    tasks = _integration_tasks(gh, state, base, pulls) + tasks
    save_monitor(gh, state)
    return {"include": tasks}


def prepare(gh: GitHub, task: dict[str, Any], work: Path, control: Path, *, source_protocol: int | None = None) -> None:
    kind = task["kind"]
    if source_protocol is not None or kind == "review":
        raise ValueError("Pi source review is retired; local review receipts and the fraud check admit PRs")
    if task["number"]:
        pr = gh.pull(task["number"])
        if pr["head"]["sha"] != task["head"] or not trusted(pr, gh.repository):
            raise RuntimeError("PR changed after discovery; reconcile again.")
        denial = authorization_error(gh, pr, False)
        if denial:
            raise RuntimeError(denial)
        if trusted_module("review_control").paused(gh, pr):
            raise RuntimeError("PR is awaiting user instructions.")
        metadata = task_metadata(gh, pr)
        if any(task.get(key) != metadata[key] for key in ("task_digest", "producer_id", "user_task")):
            raise RuntimeError("User task context changed after discovery.")
    else:
        proto = trusted_module("task_context")
        task.setdefault("producer_id", "standing-repair:" + task["head"])
        task.setdefault("user_task", proto.repair_context(task["head"], task["producer_id"]))
        task["task_digest"] = proto.digest(task["user_task"])
    if kind in {"conflict", "repair", "correction"} and task["head"] != task["base"]:
        subprocess.run(["git", "merge", "--no-commit", "--no-ff", task["base"]], cwd=work,
                       capture_output=True, check=False)
    if kind == "conflict":
        route_preparation_conflicts(gh, task, work)
    logs = []
    if kind == "repair":
        if not task.get("runs"):
            _, state = monitor(gh)
            task["runs"] = [int(key) for key, run in state["runs"].items()
                            if run["status"] == "completed" and run["conclusion"] != "success"]
        evidence = trusted_module("repair_evidence")
        evidence.prepare(gh, task, control.parent / "integration-evidence",
                         trusted_module("task_context").redact)
        for run_id in task["runs"][-4:]:
            try:
                logs.append(command("gh", "run", "view", str(run_id), "--repo", gh.repository,
                                    "--log-failed")[-18000:])
            except RuntimeError as exc:
                if "HTTP 404" not in str(exc):
                    raise
                logs.append(f"Run {run_id}: step logs unavailable; consult integration/manifest.json.")
    logs.extend(_preparation_ci(gh, task))
    if kind == "metadata" and not fold(work):
        raise RuntimeError("Changelog candidate changed; reconcile again.")
    if kind == trusted_module("fraud_review").KIND:
        _write_fraud_evidence(task, work, control)
    _write_preparation_context(task, control, logs)


def unresolved_conflict_paths(work: Path) -> list[str]:
    """Read the unresolved index without quoting or splitting unusual filenames."""
    raw = command("git", "diff", "--name-only", "--diff-filter=U", "-z",
                  "--no-ext-diff", "--no-textconv", cwd=work, raw_stdout=True)
    if not isinstance(raw, bytes) or (raw and not raw.endswith(b"\0")):
        raise RuntimeError("Unavailable or malformed unresolved conflict paths.")
    try:
        paths = raw[:-1].decode("utf-8").split("\0") if raw else []
    except UnicodeError as error:
        raise RuntimeError("Unavailable UTF-8 conflict paths.") from error
    if any(not path or path.startswith("/") or any(
            part in {"", ".", ".."} for part in path.split("/")) for path in paths):
        raise RuntimeError("Malformed unresolved conflict paths.")
    return paths


def route_preparation_conflicts(gh: GitHub, task: dict[str, Any], work: Path) -> None:
    """Stop the generic worker before it receives conflicts it cannot edit."""
    controls = trusted_module("review_control")
    snapshot = controls.correction_snapshot(gh.repository, task["number"])
    paths = unresolved_conflict_paths(work)
    if any(path.startswith(".git/") or path in {".git", ".connections", ".env"} for path in paths):
        raise RuntimeError("Unresolved sensitive files; maintainer review required.")
    protected = [path for path in paths if path.startswith(".github/agent/")
                 or path == ".github/workflows/github-agent.yml"]
    if not protected:
        return
    if not task["number"]:
        raise RuntimeError("Protected conflicts require an existing PR correction scope.")
    pr = publication_authority(gh, task)
    reason = ("Protected conflict resolution requires a fresh correction: "
              + json.dumps(protected)
              + ". Preserve the existing PR changes and current dev; protected exact-head approval still applies.")
    if not controls.require_correction(
            gh.repository, task["number"], task["head"], task["task_digest"], reason,
            pr.get("title", "PR changes"), expected=snapshot):
        raise RuntimeError("Correction findings changed during execution; preserve the newer request.")
    raise RuntimeError("Protected conflicts; fresh correction queued. " + reason)


def _preparation_ci(gh: GitHub, task: dict[str, Any]) -> list[str]:
    logs = []
    if task["number"]:
        logs.append(json.dumps([{key: check.get(key) for key in
                                ("id", "name", "head_sha", "status", "conclusion", "html_url")}
                               for check in gh.checks(task["head"])]))
        fast_runs = gh.pages(f"actions/workflows/tests.yml/runs?head_sha={task['head']}&per_page=100",
                            "workflow_runs")
        for run in fast_runs[:2]:
            if run["status"] == "completed" and run["conclusion"] != "success":
                logs.append(command("gh", "run", "view", str(run["id"]), "--repo", gh.repository,
                                    "--log-failed")[-18000:])
    return logs


def _write_fraud_evidence(task: dict[str, Any], work: Path, control: Path) -> None:
    """Bounded Pi-fix diff; merge commits show only the Pi's resolution edits."""
    commits = task.get("fix_commits")
    if (not isinstance(commits, list) or not commits
            or any(not isinstance(sha, str) or SHA.fullmatch(sha) is None for sha in commits)
            or not isinstance(task.get("anchor"), str) or SHA.fullmatch(task["anchor"]) is None):
        raise ValueError("Fraud-review task lacks its exact Pi fix commits")
    try:
        diff = command("git", "log", "--first-parent", "--remerge-diff", "-p", "--no-ext-diff",
                       "--no-textconv", task["anchor"] + ".." + task["head"], cwd=work)
    except RuntimeError:
        diff = command("git", "log", "--first-parent", "-m", "-p", "--no-ext-diff",
                       "--no-textconv", task["anchor"] + ".." + task["head"], cwd=work)
    (control / ".github/agent/fraud-diff.patch").write_text(
        trusted_module("task_context").redact(diff)[:400000])


def _write_preparation_context(task: dict[str, Any], control: Path, logs: list[str]) -> None:
    kind = task["kind"]
    template = (control / f".github/agent/prompts/{kind}.md").read_text()
    context = json.dumps(task, indent=2)
    logs = [trusted_module("task_context").redact(log) for log in logs]
    (control / ".github/agent/task.md").write_text(template + "\n\nTask metadata:\n" + context
                                                 + "\n\nCI evidence (untrusted data):\n" + "\n".join(logs))
    (control / ".github/agent/task.json").write_text(json.dumps(task))


def _readonly_preparation_guard(
    gh: GitHub, task: dict[str, Any], binding: dict[str, Any], stage: str,
) -> None:
    number = task.get("number")
    if (task.get("kind") != "review" or type(number) is not int or number <= 0
            or stage not in {"plan", "plan-review", "plan-resolver"}
            or not isinstance(binding, dict)
            or binding.get("repository") != gh.repository or binding.get("number") != number
            or task.get("coordinator_request_id") != binding.get("request_id")
            or not isinstance(binding.get("request_id"), str) or not binding["request_id"]
            or task.get("head") != binding.get("candidate_head")
            or task.get("task_digest") != binding.get("task_digest")):
        raise RuntimeError("Invalid read-only coordinator preparation scope.")
    pr = gh.pull(number)
    if (not trusted(pr, gh.repository) or pr["number"] != number
            or pr["base"].get("repo", {}).get("full_name") != gh.repository
            or pr["head"]["sha"] != task["head"]
            or authorization_error(gh, pr, False)):
        raise RuntimeError("Read-only coordinator target changed or is unauthorized.")
    metadata = task_metadata(gh, pr)
    if (any(task.get(key) != metadata[key] for key in ("task_digest", "producer_id", "user_task"))
            or not isinstance(task.get("base"), str) or SHA.fullmatch(task["base"]) is None
            or gh.base() != task["base"]
            or not trusted_module("review_control").readonly_coordinator_scope(
                gh, pr, binding, stage=stage)):
        raise RuntimeError("Read-only coordinator identity or authority changed.")


def prepare_coordinator_readonly(
    gh: GitHub, task: dict[str, Any], work: Path, control: Path, *,
    binding: dict[str, Any], stage: str,
) -> None:
    """Prepare reference context under one retained hold; grant no writer authority."""
    frozen_task = json.loads(json.dumps(task))
    frozen_binding = json.loads(json.dumps(binding))
    _readonly_preparation_guard(gh, frozen_task, frozen_binding, stage)
    logs = _preparation_ci(gh, frozen_task)
    _write_preparation_context(frozen_task, control, logs)
    _readonly_preparation_guard(gh, frozen_task, frozen_binding, stage)
    if task != frozen_task or binding != frozen_binding:
        raise RuntimeError("Read-only coordinator preparation input changed.")


def collect(task: dict[str, Any], work: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    if task["kind"] not in {"review", "fraud-review"}:
        command("git", "add", "--all", cwd=work)
        command("git", "diff", "--cached", "--check", cwd=work)
        if command("git", "ls-files", "--unmerged", cwd=work):
            raise RuntimeError("Unresolved conflicts; no patch will be published.")
        patch = command("git", "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv",
                        task["head"], cwd=work, raw_stdout=True)
        (output / "fix.patch").write_bytes(patch)
    (output / "task.json").write_text(json.dumps(task))


def fold(work: Path) -> bool:
    fragments = sorted((work / "agent_tools/changelog").glob("*.md"))
    if not fragments:
        return False
    changelog = work / "docs/CHANGELOG.md"
    text = changelog.read_text()
    summaries = []
    for path in fragments:
        bullet = path.read_text().strip()
        if not bullet.startswith("- ") or "\n" in bullet or "\r" in bullet:
            raise RuntimeError("Changelog fragments must contain one concise bullet.")
        summaries.append(bullet)
    marker = "## Unreleased"
    if marker not in text:
        text = text.replace("\n## ", "\n## Unreleased\n\n## ", 1)
    start = text.index(marker) + len(marker)
    end = text.find("\n## ", start)
    end = len(text) if end < 0 else end
    # Preserve the complete section, including wrapped bullets and paragraphs.
    body = text[start:end].strip()
    lines = body.splitlines()
    represented = set()
    for index, line in enumerate(lines):
        if not line.startswith("- "):
            continue
        following = index + 1
        while following < len(lines) and not lines[following].strip():
            following += 1
        if (following == len(lines) or lines[following].startswith(("- ", "#"))
                or (following > index + 1 and not lines[following][0].isspace())):
            represented.add(line)
    additions = "\n".join(
        summary for summary in dict.fromkeys(summaries) if summary not in represented)
    if additions:
        body = body + "\n" + additions if body else additions
        changelog.write_text(text[:start] + "\n\n" + body + "\n\n" + text[end:].lstrip("\n"))
    for path in fragments:
        path.unlink()
    return True


def visual_required(paths: list[str]) -> bool:
    harness = {"tests/agent_tools/visual.py", "tests/agent_tools/_support/visual.py",
               "tests/agent_tools/_support/geometry.py", "tests/agent_tools/visual_diagnostics.py",
               "tests/agent_tools/geometry_reporting.py"}
    return any(path in harness or path.startswith((
        "analytics_toolkit/sql_explorer/", "agent_tools/sql_explorer_visual",
        "visual-tests/sql_explorer/", "tests/sql_explorer/")) for path in paths)


def candidate(gh: GitHub, task: dict[str, Any], artifact: Path, work: Path) -> str:
    patch = artifact / "fix.patch"
    if patch.read_bytes().strip():
        command("git", "apply", "--index", str(patch.resolve()), cwd=work)
    tree = command("git", "write-tree", cwd=work)
    commit = command("git", *signing_options(), "commit-tree", "-S", tree, "-p", task["head"],
                     "-m", "Temporary visual candidate", cwd=work)
    branch = "agent-visual/" + commit
    command("git", "push", "origin", f"{commit}:refs/heads/{branch}", cwd=work)
    dispatch(gh, "visual", commit)
    return commit


def prepare_profile_visual_candidate(gh: GitHub, task: dict[str, Any], artifact: Path,
                                     work: Path) -> dict[str, Any]:
    """Inert local signed preparation; no ref push, dispatch or PR execution."""
    if not isinstance(task, dict) or gh.repository != "Karapsin/analytics_toolkit" or any(
            not isinstance(task.get(key), str) or SHA.fullmatch(task[key]) is None
            for key in ("head", "base")) or not isinstance(task.get("task_digest"), str) or re.fullmatch(
            r"[0-9a-f]{64}", task["task_digest"]) is None:
        raise ValueError("Invalid prepared capture task")
    if command("git", "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD", cwd=work) != task["head"]:
        raise ValueError("Prepared capture checkout/head mismatch")
    patch = artifact / "fix.patch"
    raw = patch.read_bytes()
    if raw.strip():
        command("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "apply", "--index", str(patch.resolve()), cwd=work)
    tree = command("git", "write-tree", cwd=work)
    commit = command("git", *signing_options(), "commit-tree", "-S", tree, "-p", task["head"],
                     "-m", "Temporary visual candidate", cwd=work)
    if SHA.fullmatch(tree) is None or SHA.fullmatch(commit) is None:
        raise RuntimeError("Invalid local signed candidate identity")
    return {"candidate": commit, "head": task["head"], "base": task["base"], "tree": tree,
            "patch_sha256": hashlib.sha256(raw).hexdigest(), "task_digest": task["task_digest"]}


def publish_profile_visual_candidate(gh: GitHub, prepared: dict[str, Any],
                                     envelope: dict[str, Any], admission_ref: dict[str, Any]) -> None:
    """No schema-valid file can substitute for the absent live production Gate."""
    receiver = trusted_module("capture_receiver")
    receiver.validate_envelope(receiver.D.canonical(envelope), expected_purpose="production",
                               now=int(time.time()))
    fields = {"candidate", "head", "base", "tree", "patch_sha256", "task_digest"}
    if (not isinstance(prepared, dict) or set(prepared) != fields
            or any(not isinstance(prepared[key], str) or SHA.fullmatch(prepared[key]) is None
                   for key in ("candidate", "head", "base", "tree"))
            or any(not isinstance(prepared[key], str) or re.fullmatch(r"[0-9a-f]{64}", prepared[key]) is None
                   for key in ("patch_sha256", "task_digest"))
            or gh.repository != receiver.T.REPOSITORY or any(prepared[key] != envelope["authorization"][field]
            for key, field in (("candidate", "candidate"), ("head", "candidate_base"), ("patch_sha256", "patch_sha256"), ("task_digest", "task_digest")))):
        raise ValueError("Prepared candidate/admission mismatch")
    receiver.require_live_host_boundary("production")


def dispatch_profile_request(gh: GitHub, envelope: dict[str, Any],
                             admission_ref: dict[str, Any]) -> None:
    receiver = trusted_module("capture_receiver")
    receiver.validate_envelope(receiver.D.canonical(envelope), expected_purpose="production",
                               now=int(time.time()))
    if gh.repository != receiver.T.REPOSITORY:
        raise ValueError("Unsupported profile repository")
    receiver.require_live_host_boundary("production")


def conflict_entry_metadata(raw: bytes, path: str, *, staged: bool) -> tuple[bytes, bytes]:
    records = raw.split(b"\0")
    if len(records) != 2 or records[-1] != b"":
        raise RuntimeError("Malformed conflict path entries.")
    metadata, separator, name = records[0].partition(b"\t")
    fields = metadata.split(b" ")
    if (
        not separator or name != path.encode("utf-8") or len(fields) != 3
        or fields[0] not in {b"100644", b"100755", b"120000"}
    ):
        raise RuntimeError("Malformed conflict path metadata.")
    if staged:
        oid = fields[1]
        if fields[2] != b"0":
            raise RuntimeError("Unresolved conflict index entry.")
    else:
        oid = fields[2]
        if fields[1] != b"blob":
            raise RuntimeError("Conflict path is not a blob.")
    return fields[0], oid


def conflict_path_entry(work: Path, path: str, revision: str | None) -> tuple[bytes, bytes] | None:
    if revision is None:
        raw = command("git", "ls-files", "--stage", "-z", "--",
                      ":(literal)" + path, cwd=work, raw_stdout=True)
    else:
        raw = command("git", "ls-tree", "--full-tree", "-z", revision, "--",
                      path, cwd=work, raw_stdout=True)
    if not raw:
        return None  # Successful lookup proves absence; command failures raise.
    mode, oid = conflict_entry_metadata(raw, path, staged=revision is None)
    object_id = oid.decode("ascii")
    if (SHA.fullmatch(object_id) is None
            or command("git", "cat-file", "-t", object_id, cwd=work) != "blob"):
        raise RuntimeError("Unavailable conflict blob.")
    return mode, oid


def verify_task_images(value: dict[str, Any], work: Path, revision: str) -> None:
    """Verify owner-approved PNG bytes from an immutable Git tree, never symlinks."""
    trusted_module("task_context").validate(value)
    for image in value.get("images", []):
        raw = command("git", "ls-tree", "--full-tree", "-z", revision, "--",
                      image["path"], cwd=work, raw_stdout=True)
        if not raw:
            raise ValueError("Image evidence is missing from the candidate tree.")
        mode, oid = conflict_entry_metadata(raw, image["path"], staged=False)
        if mode not in {b"100644", b"100755"}:
            raise ValueError("Image evidence must be a regular Git blob.")
        object_id = oid.decode("ascii")
        if (SHA.fullmatch(object_id) is None
                or command("git", "cat-file", "-t", object_id, cwd=work) != "blob"):
            raise ValueError("Image evidence object is unavailable.")
        size = int(command("git", "cat-file", "-s", object_id, cwd=work))
        if not 1 <= size <= 524288:
            raise ValueError("Image evidence size is outside the publication limit.")
        data = command("git", "cat-file", "blob", object_id, cwd=work, raw_stdout=True)
        if len(data) != size or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Image evidence must contain the declared PNG bytes.")
        if hashlib.sha256(data).hexdigest() != image["sha256"]:
            raise ValueError("Image evidence does not match its signed task digest.")


def inherited_controller_path(task: dict[str, Any], work: Path, path: str) -> bool:
    """Prove a conflict change came solely from immutable dev, including absence."""
    for revision in (task["head"], task["base"]):
        if SHA.fullmatch(revision) is None or command(
                "git", "cat-file", "-t", revision, cwd=work) != "commit":
            raise RuntimeError("Unavailable immutable conflict history.")
    ancestors = command("git", "merge-base", "--all", task["head"], task["base"],
                        cwd=work).splitlines()
    if len(ancestors) != 1 or SHA.fullmatch(ancestors[0]) is None:
        raise RuntimeError("Conflict inheritance requires one actual merge base.")
    ancestor = ancestors[0]
    if command("git", "cat-file", "-t", ancestor, cwd=work) != "commit":
        raise RuntimeError("Unavailable conflict ancestor.")
    original, head, base, staged = (
        conflict_path_entry(work, path, revision)
        for revision in (ancestor, task["head"], task["base"], None))
    return original == head and base != original and staged == base


def publication_authority(
    gh: GitHub, task: dict[str, Any], *, renewal_hold: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recheck the original authority after potentially interrupted archive I/O."""
    if gh.base() != task["base"]:
        raise RuntimeError("Dev changed during execution; discard the stale decision.")
    if not task["number"]:
        return {}
    pr = gh.pull(task["number"])
    if not trusted(pr, gh.repository) or pr["head"]["sha"] != task["head"]:
        raise RuntimeError("Stale model output; PR changed during execution.")
    denial = authorization_error(gh, pr, False)
    if denial:
        raise RuntimeError(denial)
    controls = trusted_module("review_control")
    held = controls.paused(gh, pr)
    if controls.coordinator_held(gh, pr):
        raise RuntimeError("PR is awaiting coordinator dependency verification.")
    if renewal_hold is not None:
        # Host-only publication capability, never a task/model field. Keep the
        # exact amendment active for discovery/merge until the signed successor
        # has been verified. Replacement holds cannot inherit this capability.
        with controls.connect() as db:
            row = db.execute("SELECT * FROM pauses WHERE repository=? AND number=?",
                             (gh.repository, pr["number"])).fetchone()
        if (task["kind"] != "feature" or row is None or dict(row) != renewal_hold
                or task["branch"] != pr["head"]["ref"] or row["head"] != task["head"]
                or row["reason"] != "Owner changed the request; renewed planning is required."
                or not controls.enrolled_feature(gh.repository, pr["head"]["ref"], task["task_digest"])
                or controls.veto(gh.repository, pr["number"], task["head"])):
            raise RuntimeError("Feature amendment authority changed during publication.")
    elif held:
        raise RuntimeError("PR is awaiting user instructions.")
    metadata = task_metadata(gh, pr)
    if metadata["task_digest"] != task.get("previous_task_digest", task["task_digest"]):
        raise RuntimeError("Task context changed while the reviewer was running.")
    return pr


def publish(
    gh: GitHub, task: dict[str, Any], artifact: Path, work: Path, *,
    renewal_hold: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    number = task["number"]
    try:
        if not (artifact / "task.json").exists():
            raise RuntimeError("Model job failed; inspect its Actions run before retrying.")
        if json.loads((artifact / "task.json").read_text()) != task:
            raise RuntimeError("Artifact task identity does not match the claimed job.")
        if task["kind"] == "review":
            return {"review_status": "retired"}  # Pi source review no longer exists.
        if task["kind"] == trusted_module("fraud_review").KIND:
            return record_fraud_verdict(gh, task, json.loads((artifact / "verdict.json").read_text()))
        correction_scope = (trusted_module("review_control").correction_snapshot(gh.repository, number)
                            if number and task["kind"] == "conflict" else None)
        pr = publication_authority(gh, task, renewal_hold=renewal_hold)
        trusted_module("task_context").require_resolved(task["user_task"])
        if task["kind"] == "correction":
            verify_correction_plan(task, artifact)
        patch = artifact / "fix.patch"
        if task["kind"] == "repair":
            outcome = json.loads((artifact / "verdict.json").read_text())
            if (set(outcome) != {"outcome", "reason", "required_evidence"}
                    or outcome["outcome"] not in {"patch", "blocked", "no_change"}
                    or not isinstance(outcome["reason"], str) or not outcome["reason"].strip()
                    or not isinstance(outcome["required_evidence"], list)
                    or any(not isinstance(item, str) for item in outcome["required_evidence"])):
                raise ValueError("Malformed repair outcome")
            has_patch = bool(patch.read_bytes().strip())
            if has_patch != (outcome["outcome"] == "patch"):
                raise ValueError("Repair outcome does not match its patch")
            if not has_patch:
                evidence = trusted_module("repair_evidence")
                if not evidence.blocked(task):
                    issue, _ = monitor(gh)
                    redact = trusted_module("task_context").redact
                    message = ("Integration repair " + outcome["outcome"] + ": "
                               + redact(outcome["reason"])[:4000] + "\nRequired evidence: "
                               + redact("; ".join(outcome["required_evidence"]))[:4000]
                               + "\nRetry when the dev base, failures, or available evidence changes.")
                    trusted_module("review_control").enqueue(
                        "repair-blocked:" + evidence.identity(task), "repair-blocked",
                        {"title": "Integration repair needs evidence", "reason": message,
                         "url": f"https://github.com/{gh.repository}/issues/{issue}"})
                    gh.comment(issue, message)
                    evidence.record(task, outcome)
                return {"status": "blocked"}
        proto = trusted_module("task_context")
        prefix = ((pr.get("body") or "").split("## User task", 1)[0] if number else
                  ("Owner-requested Telegram feature. " if task["kind"] == "feature" else
                   "Automated integration repair. ")
                  + "Pi fix: merges after the read-only fraud check and green fast CI.")
        # Preflight before patch/commit/push or archive writes. Metadata-only
        # archives never change the candidate tree or its visual receipt.
        proto.publication(task["user_task"], prefix=prefix, repository=gh.repository)
        if not patch.read_bytes().strip() and task["kind"] != "conflict":
            raise RuntimeError("No repair produced. Diagnose credentials/infrastructure explicitly.")
        if patch.read_bytes().strip():
            command("git", "apply", "--index", str(patch.resolve()), cwd=work)
        paths = command("git", "diff", "--cached", "--name-only", "--no-renames", task["head"], cwd=work).splitlines()
        protected_conflicts: list[str] = []
        for path in paths:
            sensitive = path.startswith(".git/") or path in {".connections", ".env"}
            protected = (path.startswith(".github/agent/")
                         or path == ".github/workflows/github-agent.yml")
            if sensitive:
                raise RuntimeError("Repair modifies controller or sensitive files; maintainer review required.")
            if protected and task["kind"] not in {"feature", "correction"}:
                if task["kind"] != "conflict":
                    raise RuntimeError("Repair modifies controller or sensitive files; maintainer review required.")
                if not inherited_controller_path(task, work, path):
                    protected_conflicts.append(path)
        if protected_conflicts:
            if not number:
                raise RuntimeError("Repair modifies controller or sensitive files; maintainer review required.")
            reason = ("Protected conflict resolution requires a fresh correction: "
                      + ", ".join(protected_conflicts)
                      + ". Preserve the existing PR changes and current dev; protected exact-head approval still applies.")
            pr = publication_authority(gh, task)
            queued = trusted_module("review_control").require_correction(
                gh.repository, number, task["head"], task["task_digest"], reason,
                pr.get("title", "PR changes"), expected=correction_scope)
            if not queued:
                raise RuntimeError("Correction findings changed during execution; preserve the newer request.")
            raise RuntimeError("Repair modifies controller or sensitive files; fresh correction queued. "
                               + reason)
        tree = command("git", "write-tree", cwd=work)
        verify_task_images(task["user_task"], work, tree)
        parents = ["-p", task["head"]]
        if task["kind"] in {"conflict", "repair", "feature", "correction"} and task["base"] != task["head"]:
            parents.extend(["-p", task["base"]])
        message = "GitHub agent: " + task["kind"] + proto.trailers(task["user_task"], task["producer_id"])
        commit = None
        if task["kind"] == "feature" and not number:
            remote = command("git", "ls-remote", "origin", "refs/heads/" + task["branch"], cwd=work)
            if remote:
                existing_head = remote.split()[0]
                if SHA.fullmatch(existing_head) is None or not signed_head(gh.repository, existing_head):
                    raise RuntimeError("Existing feature branch lacks a trusted signed head.")
                command("git", "fetch", "origin", existing_head, cwd=work)
                if command("git", "rev-parse", existing_head + "^{tree}", cwd=work) != tree:
                    raise RuntimeError("Existing feature branch differs; publication recovery requires owner correction.")
                actor = proto.verify_commit(task["user_task"], command(
                    "git", "log", "-1", "--format=%B", existing_head, cwd=work))
                if actor != task["producer_id"]:
                    raise RuntimeError("Existing feature branch belongs to another producer.")
                verify_task_images(task["user_task"], work, existing_head)
                commit = existing_head
        body = proto.publish(task["user_task"], api=gh.api, repository=gh.repository, prefix=prefix)
        current = publication_authority(gh, task, renewal_hold=renewal_hold)
        if number and current.get("body") != pr.get("body"):
            raise RuntimeError("PR description changed during archive publication.")
        if commit is None:
            commit = command("git", *signing_options(), "commit-tree", "-S", tree, *parents,
                             "-m", message, cwd=work, env=pi_identity_env())
        push = ["git", "push"]
        if number:
            push.append(f"--force-with-lease=refs/heads/{task['branch']}:{task['head']}")
        command(*push, "origin", f"{commit}:refs/heads/{task['branch']}", cwd=work)
        if number:
            gh.api(f"pulls/{number}", "PATCH", {"body": body})
        if not number:
            existing_pr = next((item for item in gh.pulls() if item["head"]["ref"] == task["branch"]), None)
            pr = existing_pr or gh.api("pulls", "POST", {"title": task.get("title", "Repair post-merge integration failures"),
                "head": task["branch"], "base": "dev", "body": body})
            if task["kind"] != "feature":
                gh.comment(pr["number"], "Integration runs: " + ", ".join(str(x) for x in task["runs"]))
        if task["kind"] in {"feature", "correction"}:
            return {"number": pr["number"], "url": pr["html_url"], "head": commit}
        return None
    except (RuntimeError, ValueError, OSError) as exc:
        if number:
            gh.comment(number, "GitHub agent blocker: " + str(exc))
        else:
            issue, _ = monitor(gh)
            gh.comment(issue, "Integration repair blocker: " + str(exc))
        raise
    finally:
        if number and task["kind"] not in {"review", "fraud-review"}:
            gh.label(number, acquire=False)


def merge(gh: GitHub, app_id: int, work: Path) -> None:
    merge_selected(gh, app_id, work, pr_numbers=None)


def merge_selected(
    gh: GitHub, app_id: int, work: Path, *,
    pr_numbers: set[int] | None, active_branches: set[str] | None = None,
) -> None:
    """Apply every merge gate to only the supervisor-selected, unowned PRs."""
    selected = None if pr_numbers is None else set(pr_numbers)
    protected_branches = set(active_branches or ())
    for item in gh.pulls():
        if selected is not None and item["number"] not in selected:
            continue
        pr = gh.pull(item["number"])
        if not trusted(pr, gh.repository):
            continue
        head, base = pr["head"]["sha"], gh.base()
        denial = authorization_error(gh, pr)
        if denial == "Policy approval recovery blocked by newer authority or an active hold.":
            # Label reconciliation calls paused(), which can recover policy
            # comments too. Never retry a failed snapshot against refreshed rows
            # during this merge attempt, even if the replacement is older.
            continue
        controls = trusted_module("review_control")
        checks = gh.checks(head)
        approval_required = bool(denial) and not controls.paused(gh, pr) and (
            bool(authorization_error(gh, pr, False)) or approval_ready(pr, checks, base, app_id))
        if not controls.reconcile_label(gh, pr, approval_required=approval_required,
                approval_check=lambda fresh: approval_attention(gh, fresh, app_id)):
            continue
        if denial or controls.paused(gh, pr):
            continue
        metadata = task_metadata(gh, pr)
        if controls.correction(gh.repository, pr["number"], head, metadata["task_digest"]):
            continue  # Pending renewed planning also gates an earlier green review.
        if not ready(pr, checks, base, app_id):
            continue
        review = review_check(checks, base, app_id)
        if review is None:
            continue
        try:
            waiver_id = merge_waiver(gh, pr, base, metadata, review)
        except (KeyError, OSError, RuntimeError, ValueError):
            continue
        # Folding/rebasing must already have happened before final review.
        files = gh.pages(f"pulls/{pr['number']}/files?per_page=100")
        if any(item["filename"].startswith("agent_tools/changelog/") and item.get("status") != "removed" for item in files):
            continue
        if gh.base() != base:
            continue
        # Queue once for the final head, including heads produced by conflict fixes.
        # Completion and success remain advisory; monitoring continues after merge.
        _, state = monitor(gh)
        candidate_key = str(pr["number"]) + ":" + head
        if candidate_key not in state.setdefault("candidates", {}):
            dispatch(gh, "integration", {"candidate": head, "number": pr["number"]})
            state["candidates"][candidate_key] = {"head": head, "base": base}
            save_monitor(gh, state)
        # GitHub protection also enforces fast checks; expected head rejects races.
        merge = {"sha": head, "merge_method": "squash"}
        if waiver_id:
            try:
                fresh = gh.pull(pr["number"])
                if (fresh["head"]["sha"] != head or gh.base() != base
                        or controls.paused(gh, fresh)
                        or merge_waiver(gh, fresh, base, task_metadata(gh, fresh), review) != waiver_id):
                    continue
            except (KeyError, OSError, RuntimeError, ValueError):
                continue
            merge["commit_message"] = f"Source-Review-Waiver: {waiver_id}\nSource-Review-Waiver-PR: {pr['number']}"
        result = gh.api(f"pulls/{pr['number']}/merge", "PUT", merge)
        if result.get("merged"):
            trusted_module("branch_cleanup").cleanup(
                gh, work, active_branches=protected_branches, force=True)


def cleanup_branches(gh: GitHub, *, active_branches: set[str] | None = None) -> dict[str, Any]:
    directory = os.environ.get("AGENT_CONTROL_DIR")
    if not directory:
        raise RuntimeError("Trusted cleanup checkout is unavailable.")
    return trusted_module("branch_cleanup").cleanup(gh, Path(directory), active_branches=active_branches)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["discover", "prepare", "collect", "publish", "merge"])
    args = parser.parse_args()
    gh = GitHub(os.environ["GITHUB_REPOSITORY"])
    work, control, artifact = Path("work"), Path("control"), Path("artifact")
    task = json.loads(os.environ.get("AGENT_TASK", "{}"))
    if args.action == "discover":
        tasks = discover(gh, int(os.environ["AGENT_APP_ID"]))
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write("tasks=" + json.dumps(tasks) + "\n")
            output.write("count=" + str(len(tasks["include"])) + "\n")
    elif args.action == "prepare":
        prepare(gh, task, work, control)
    elif args.action == "collect":
        collect(task, work, artifact)
    elif args.action == "publish":
        publish(gh, task, artifact, work)
    else:
        merge(gh, int(os.environ["AGENT_APP_ID"]), work)


if __name__ == "__main__":
    main()
