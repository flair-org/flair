"""Append-only hash-chained repository event log (``.flair/audit/log``).

Each line is a canonical JSON object containing ``prevHash`` and ``entryHash``
(SHA-256 of the entry without ``entryHash``), making insertions, edits, deletions,
or truncations detectable offline.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .chain_hash import GENESIS_COMMIT_HASH, canonical_json_bytes
from .key_store import parse_iso_utc, utc_now_iso


def get_audit_log_path(flair_dir: Path) -> Path:
    return flair_dir / "audit" / "log"


def _compute_entry_hash(entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "entryHash"}
    return hashlib.sha256(canonical_json_bytes(body)).hexdigest()


def read_audit_log(
    flair_dir: Path,
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    """Read entries from ``.flair/audit/log``, optionally filtered by UTC ISO date/time."""
    log_path = get_audit_log_path(flair_dir)
    if not log_path.exists():
        return []

    since_dt = parse_iso_utc(since) if since else None
    until_dt = parse_iso_utc(until) if until else None

    entries: list[dict[str, Any]] = []
    for raw_line in log_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        entry = json.loads(line)
        ts = parse_iso_utc(entry.get("timestamp"))
        if since_dt and (ts is None or ts < since_dt):
            continue
        if until_dt and (ts is None or ts > until_dt):
            continue
        entries.append(entry)
    return entries


def append_audit_event(
    flair_dir: Path,
    event: str,
    *,
    actor: str | None = None,
    details: dict[str, Any] | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a new hash-chained event record to ``.flair/audit/log``."""
    log_path = get_audit_log_path(flair_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    prev_hash = GENESIS_COMMIT_HASH
    seq = 1
    if log_path.exists():
        lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last = json.loads(lines[-1])
            prev_hash = str(last.get("entryHash") or GENESIS_COMMIT_HASH)
            seq = int(last.get("seq", len(lines))) + 1

    entry: dict[str, Any] = {
        "seq": seq,
        "timestamp": timestamp or utc_now_iso(),
        "event": event,
        "actor": actor,
        "details": details or {},
        "prevHash": prev_hash,
    }
    entry["entryHash"] = _compute_entry_hash(entry)

    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")
    return entry


def verify_audit_log(flair_dir: Path) -> tuple[bool, str, int]:
    """Verify the hash chain of ``.flair/audit/log``.

    Returns ``(ok, detail, entry_count)``.
    """
    log_path = get_audit_log_path(flair_dir)
    if not log_path.exists():
        return True, "no audit log entries yet", 0

    lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    expected_prev = GENESIS_COMMIT_HASH
    for idx, line in enumerate(lines, start=1):
        try:
            entry = json.loads(line)
        except Exception as exc:
            return False, f"corrupt JSON on line {idx}: {exc}", idx - 1

        if entry.get("prevHash") != expected_prev:
            return False, f"audit log chain broken at entry {idx} (prevHash mismatch)", idx - 1

        recorded = entry.get("entryHash")
        expected = _compute_entry_hash(entry)
        if recorded != expected:
            return False, f"audit log entry {idx} hash mismatch (tampered)", idx - 1

        expected_prev = expected

    return True, f"verified {len(lines)} audit log entries", len(lines)
