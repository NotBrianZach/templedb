"""TempleDB-native authority for agent-launched CLI commands.

The Claude PreToolUse hook remains useful because it can see direct tools such
as Bash, Edit and git.  This module is a second boundary: when a TempleDB CLI
process inherits TEMPLEDB_AGENT_CAPABILITY, the central CLI dispatcher checks
the bearer token before executing a consequential TempleDB command.

Normal human CLI invocations carry no token and are unchanged.
"""
import hashlib
import os
import secrets
from datetime import datetime, timedelta

from db_utils import execute, query_one

POLICIES = ("readonly", "commit", "publish", "trusted")
DEFAULT_TTL_SECONDS = 7200


def _now():
    return datetime.utcnow()


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _rank(policy):
    try:
        return POLICIES.index(policy)
    except ValueError:
        return -1


def issue_run_capability(run_id, policy, ttl_seconds=DEFAULT_TTL_SECONDS):
    """Issue one bearer token for RUN_ID and persist only its hash."""
    if policy not in POLICIES:
        raise ValueError(f"unknown capability policy: {policy!r}")
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(seconds=max(1, int(ttl_seconds)))
    execute(
        """INSERT OR REPLACE INTO agent_run_capabilities
           (run_id, token_hash, policy, created_at, expires_at, revoked_at)
           VALUES (?, ?, ?, ?, ?, NULL)""",
        (run_id, _hash(token), policy, _fmt(_now()), _fmt(expires)),
    )
    return token


def revoke_run_capability(run_id):
    """Revoke RUN_ID's capability if one exists."""
    execute(
        """UPDATE agent_run_capabilities
           SET revoked_at = ?
           WHERE run_id = ? AND revoked_at IS NULL""",
        (_fmt(_now()), run_id),
    )


def inspect_token(token):
    """Return the live capability row for TOKEN, or None."""
    if not token:
        return None
    row = query_one(
        """SELECT *
           FROM agent_run_capabilities
           WHERE token_hash = ?
             AND revoked_at IS NULL
             AND datetime(expires_at) > datetime('now')""",
        (_hash(token),),
    )
    return row


# Minimum policy for TempleDB command paths.  This mirrors the consequential
# TempleDB subset in guard.py, but keys on the already-resolved CLI command
# rather than reparsing shell text.
_TRUSTED_PREFIXES = (
    "project.delete",
    "project.remove",
    "admin.checkout-gc",
    "ai.agent.run",
    "ai.agent.tick",
    "ai.agent.serve",
    "ai.agent.resume",
    "ai.agent.task.add",
    "ai.agent.task.rm",
    "ai.agent.task.remove",
    "ai.agent.task.enable",
    "ai.agent.task.disable",
    "ai.agent.task.set",
)

_PUBLISH_PREFIXES = (
    "publish",
    "deploy",
    "nixos",
    "reconcile",
    "sync.push",
    "sync.serve",
)

_COMMIT_PREFIXES = (
    "commit",
    "file.set",
    "vcs.add",
    "vcs.reset",
    "vcs.merge",
    "vcs.switch",
    "vcs.branch",
    "vcs.commit",
    "intent.apply",
    "admin.db.migrate",
    "storage.blob.migrate",
)


def minimum_policy(command_key):
    """Return the minimum policy for COMMAND_KEY, else 'readonly'."""
    key = (command_key or "").strip()
    for prefix in _TRUSTED_PREFIXES:
        if key == prefix or key.startswith(prefix + "."):
            return "trusted"
    for prefix in _PUBLISH_PREFIXES:
        if key == prefix or key.startswith(prefix + "."):
            return "publish"
    for prefix in _COMMIT_PREFIXES:
        if key == prefix or key.startswith(prefix + "."):
            return "commit"
    return "readonly"


def authorize(token, command_key):
    """Return None if TOKEN may execute COMMAND_KEY, else a denial string."""
    row = inspect_token(token)
    if row is None:
        return (
            "agent capability is missing, expired, revoked, or unknown; "
            f"refusing TempleDB command {command_key!r}"
        )
    policy = row["policy"]
    required = minimum_policy(command_key)
    if _rank(policy) < _rank(required):
        return (
            f"agent capability policy '{policy}' forbids TempleDB command "
            f"{command_key!r} (requires '{required}' or higher)"
        )
    return None


def authorize_from_environment(command_key):
    """Authorize COMMAND_KEY when this process is inside an agent capability.

    Returns None for ordinary invocations with no capability environment.
    If the marker is present, malformed/missing bearer state fails closed.
    """
    marker = os.environ.get("TEMPLEDB_AGENT_RUN_ID")
    token = os.environ.get("TEMPLEDB_AGENT_CAPABILITY")
    if marker is None and token is None:
        return None
    if not token:
        return (
            "agent-run environment has no TEMPLEDB_AGENT_CAPABILITY; "
            f"refusing TempleDB command {command_key!r}"
        )
    return authorize(token, command_key)
