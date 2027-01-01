"""Deterministic, verifiable Audit Pack builder (ADR 0014).

Guarantees:
- Canonical pack files exclude volatile exporter paths and ``exportedAt`` timestamps so
  two clones of the same commit produce byte-identical ``manifest.json`` hashes.
- ``manifest.sig`` carries ``exportedAt``, ``manifestSha256``, and optional Ed25519 signature.
- ``limitations.md`` is always included and states plainly what the pack does not prove.
"""
from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
from typing import Any

from .chain_hash import canonical_json_bytes, load_policy
from .commit_signing import load_ssh_agent_identities
from .eval_store import (
    derive_trust_tier,
    load_all_eval_records,
    load_evaluator,
    verify_eval_record_static,
)
from .key_store import parse_iso_utc, sign_domain_bytes, utc_now_iso

AUDIT_MANIFEST_SIGNATURE_DOMAIN = "flair-audit-manifest-v1"
VALID_FRAMEWORKS = ("generic", "eu-ai-act", "rbi")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_text(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def _load_review_records(flair_dir: Path, chain_hashes: set[str]) -> list[dict[str, Any]]:
    """Load sidecar Review Records under ``.flair/reviews/`` matching lineage chainHashes."""
    reviews_dir = flair_dir / "reviews"
    if not reviews_dir.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(reviews_dir.glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if rec.get("chainHash") in chain_hashes:
            records.append(rec)
    records.sort(key=lambda r: (r.get("createdAt") or "", r.get("reviewId") or ""))
    return records


def _load_tags(flair_dir: Path) -> list[dict[str, Any]]:
    tags_file = flair_dir / "tags.json"
    if not tags_file.exists():
        return []
    try:
        raw = json.loads(tags_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(raw, dict):
        return [dict(v, name=k) if isinstance(v, dict) else {"name": k, "chainHash": v} for k, v in sorted(raw.items())]
    if isinstance(raw, list):
        return sorted(raw, key=lambda t: t.get("name") or "")
    return []


def _redact_value(text: Any) -> Any:
    if text is None:
        return None
    return "[REDACTED]"


def _build_limitations_md(redacted: bool, *, has_non_strict_eval: bool = False) -> str:
    sandbox_note = (
        "- **Evaluator isolation:** One or more evaluations in this pack ran with `isolationLevel != \"strict\"` (partial Windows Job Object or unsandboxed). Inspect third-party evaluator scripts before trusting or re-running them."
        if has_non_strict_eval
        else "- **Evaluator isolation:** Strict OS sandboxes (`bwrap` / `sandbox-exec`) block network access and restrict writes to an ephemeral directory, but do not defend against host kernel vulnerabilities."
    )
    lines = [
        "# Audit Pack Limitations",
        "",
        "This pack documents integrity, identity, recorded evaluations, and process metadata.",
        "It is **not** a legal, regulatory, or compliance certification.",
        "",
        "## What this pack does NOT prove",
        "",
        "- **Data quality or legitimacy:** A dataset fingerprint binds an evaluation to a specific file manifest, but says nothing about bias, accuracy, consent, or representativeness.",
        "- **Proof of training:** This pack does not cryptographically prove that training actually occurred as described. Optional zero-knowledge proofs (`flair-zkp`) prove quantized inference only, not training.",
        "- **Truth of `self-reported` metrics:** Values staged with `flair metrics set` or `flair-export` are labeled `self-reported` and are not verified by Flair.",
        "- **Signer honesty:** Cryptographic signatures prove control of a signing key at the recorded timestamp, not that the signer acted honestly.",
        sandbox_note,
        "- **Remote policy enforcement:** Local `.flair/policy.yaml` and `.flair/keys/` are advisory on a user's own machine until FlairHub enforces them server-side. `.flair/audit/log` provides hash-chained tamper detection, not remote authority.",
    ]
    if redacted:
        lines.extend([
            "",
            "## Redaction notice (`--redact`)",
            "",
            "Human-readable names, commit messages, review messages, and free-text notes were stripped from this pack.",
            "Hashes, key fingerprints, timestamps, metrics, and trust tiers were preserved.",
            "Recomputing `chainHash` or signatures over stripped free-text fields requires the original unredacted repository.",
        ])
    return "\n".join(lines) + "\n"


def _compute_diff_summary(commit_a: str, commit_b: str) -> dict[str, Any]:
    """Reuse ``flair diff`` helpers as the single source of truth for structural model diffs."""
    from ..diff import (
        compute_class_space_compatibility,
        compute_layer_stats,
        compute_merge_readiness,
        compute_overall_stats,
        extract_metadata_changes,
        extract_metric_changes,
        format_json_output,
        load_commit_params,
    )

    try:
        params_a, meta_a = load_commit_params(commit_a)
        params_b, meta_b = load_commit_params(commit_b)
        arch_a = meta_a.get("architectureHash", "unknown")
        arch_b = meta_b.get("architectureHash", "unknown")
        overall = compute_overall_stats(params_a, params_b, arch_a, arch_b)
        if not overall.get("architecture_compatible", True):
            return {
                "fromCommit": commit_a,
                "toCommit": commit_b,
                "architectureCompatible": False,
                "architectureHashA": arch_a,
                "architectureHashB": arch_b,
            }
        layers = compute_layer_stats(params_a, params_b)
        meta_changes = extract_metadata_changes(meta_a, meta_b)
        metric_changes = extract_metric_changes(meta_a, meta_b)
        class_space = compute_class_space_compatibility(meta_a, meta_b)
        readiness = compute_merge_readiness(
            overall["architecture_compatible"],
            class_space.get("class_space_compatible", False),
            params_a,
            params_b,
            overall,
        )
        raw_json = format_json_output(
            commit_a,
            commit_b,
            meta_a,
            meta_b,
            overall,
            layers,
            meta_changes,
            metric_changes,
            class_space,
            readiness,
        )
        return json.loads(raw_json)
    except Exception as exc:
        return {
            "fromCommit": commit_a,
            "toCommit": commit_b,
            "error": str(exc),
        }


def _framework_section_order(framework: str) -> list[tuple[str, str]]:
    if framework == "eu-ai-act":
        return [
            ("inventory", "Model Identification & Inventory"),
            ("integrity", "Technical Robustness & Integrity Checks"),
            ("provenance", "Record-Keeping & Provenance"),
            ("evals", "Evaluation & Testing Evidence"),
            ("governance", "Human Oversight & Governance"),
            ("changes", "Change Management & Lineage Diffs"),
        ]
    if framework == "rbi":
        return [
            ("inventory", "Model Inventory & Ownership"),
            ("governance", "Governance, Approvals & Policy"),
            ("integrity", "Integrity, Hashing & Tamper Checks"),
            ("evals", "Independent Validation & Metrics"),
            ("changes", "Change Log & Material Changes"),
            ("provenance", "Lineage & Environment Documentation"),
        ]
    return [
        ("integrity", "Integrity Checks"),
        ("inventory", "Model Summary"),
        ("provenance", "Provenance"),
        ("evals", "Evaluation Evidence & Metric Trajectory"),
        ("governance", "Reviews, Tags & Governance"),
        ("changes", "Structural Changes"),
    ]


def _render_summary_html(
    *,
    framework: str,
    status_label: str,
    checks: list[dict[str, Any]],
    lineage_entries: list[dict[str, Any]],
    eval_entries: list[dict[str, Any]],
    reviews_entries: list[dict[str, Any]],
    tags_entries: list[dict[str, Any]],
    changes_entries: list[dict[str, Any]],
    arch_changes: list[dict[str, Any]],
    redacted: bool,
) -> str:
    def _badge(status: str) -> str:
        colors = {"PASS": "#166534", "FAIL": "#991b1b", "WARN": "#92400e"}
        bg = {"PASS": "#dcfce7", "FAIL": "#fee2e2", "WARN": "#fef3c7"}
        c = colors.get(status, "#334155")
        b = bg.get(status, "#f1f5f9")
        return f'<span style="background:{b};color:{c};padding:2px 8px;border-radius:4px;font-weight:600;font-size:12px;">{html.escape(status)}</span>'

    check_rows = "".join(
        f"<tr><td>{html.escape(str(c['check']))}</td><td>{_badge(c['status'])}</td><td>{html.escape(str(c.get('reason') or '-'))}</td></tr>"
        for c in checks
    )
    lineage_rows = "".join(
        f"<tr><td><code>{html.escape(str(e['commitHash'])[:12])}</code></td>"
        f"<td><code>{html.escape(str(e['chainHash'])[:12])}</code></td>"
        f"<td>{html.escape(str(e.get('commitType') or '-'))}</td>"
        f"<td>{html.escape(str(e.get('signatureStatus') or '-'))}</td>"
        f"<td>{html.escape(str(e.get('message') or '-'))}</td></tr>"
        for e in lineage_entries
    )
    eval_rows = "".join(
        f"<tr><td><code>{html.escape(str(e.get('resultId') or '-'))}</code></td>"
        f"<td>{html.escape(str(e.get('evaluatorName') or '-'))}</td>"
        f"<td><strong>{html.escape(str(e.get('trustTier') or 'evaluated-local'))}</strong></td>"
        f"<td>{html.escape(str((e.get('sandbox') or {}).get('isolationLevel') or 'none'))}</td>"
        f"<td>{html.escape(str(e.get('datasetStatus') or '-'))}</td>"
        f"<td>{html.escape(json.dumps(e.get('metrics') or {}, sort_keys=True))}</td></tr>"
        for e in eval_entries
    )
    review_rows = "".join(
        f"<tr><td>{html.escape(str(r.get('decision') or '-'))}</td>"
        f"<td>{html.escape(str(r.get('role') or '-'))}</td>"
        f"<td><code>{html.escape(str((r.get('signature') or {}).get('keyFingerprint') or 'unsigned')[:20])}</code></td>"
        f"<td>{html.escape(str(r.get('message') or '-'))}</td></tr>"
        for r in reviews_entries
    ) or "<tr><td colspan='4'>No review records in lineage.</td></tr>"
    tag_text = ", ".join(html.escape(str(t.get("name"))) for t in tags_entries) or "None"
    arch_text = f"{len(arch_changes)} architecture change(s)" if arch_changes else "No architecture changes"

    empty_eval_row = "<tr><td colspan='6'>No evaluation records (only self-reported metrics if any).</td></tr>"
    sections_html = {
        "integrity": f"<table><thead><tr><th>Check</th><th>Status</th><th>Reason</th></tr></thead><tbody>{check_rows}</tbody></table>",
        "inventory": f"<p>Commits in lineage: <strong>{len(lineage_entries)}</strong> | Tags: <strong>{tag_text}</strong> | {html.escape(arch_text)} | Framework layout: <code>{html.escape(framework)}</code> (checklist helper only, not certification) | Redacted: <strong>{'yes' if redacted else 'no'}</strong></p>",
        "provenance": f"<table><thead><tr><th>Commit</th><th>Chain Hash</th><th>Type</th><th>Signature</th><th>Message</th></tr></thead><tbody>{lineage_rows}</tbody></table>",
        "evals": f"<table><thead><tr><th>Result ID</th><th>Evaluator</th><th>Tier</th><th>Isolation</th><th>Dataset</th><th>Metrics</th></tr></thead><tbody>{eval_rows or empty_eval_row}</tbody></table>",
        "governance": f"<table><thead><tr><th>Decision</th><th>Role</th><th>Signer</th><th>Message</th></tr></thead><tbody>{review_rows}</tbody></table>",
        "changes": f"<p>Consecutive diff records included in <code>changes.json</code>: <strong>{len(changes_entries)}</strong>.</p>",
    }

    body_sections = "\n".join(
        f"<section><h2>{html.escape(title)}</h2>{sections_html[key]}</section>"
        for key, title in _framework_section_order(framework)
    )

    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        "<title>Flair Audit Pack Summary</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#0f172a;line-height:1.5;}"
        "table{border-collapse:collapse;width:100%;margin:0.75rem 0;font-size:14px;}"
        "th,td{border:1px solid #cbd5e1;padding:6px 10px;text-align:left;vertical-align:top;}"
        "th{background:#f8fafc;}code{font-size:12px;background:#f1f5f9;padding:1px 4px;border-radius:3px;}"
        "section{margin:1.75rem 0;}"
        "</style></head><body>\n"
        f"<h1>Flair Audit Pack — {_badge(status_label)}</h1>\n"
        "<p>See <code>limitations.md</code> for what this evidence pack does and does not prove.</p>\n"
        f"{body_sections}\n"
        "</body></html>\n"
    )


def build_audit_pack(
    flair_dir: Path,
    lineage: list[tuple[dict[str, Any], Path]],
    *,
    output_dir: Path,
    formats: set[str],
    framework: str = "generic",
    redacted: bool = False,
    since: str | None = None,
    until: str | None = None,
    reproduction: dict[str, Any] | None = None,
    remote_check: dict[str, Any] | None = None,
) -> tuple[int, str, list[dict[str, Any]]]:
    """Build and write a deterministic Audit Pack to ``output_dir``.

    Returns ``(exit_code, manifest_sha256, checks)``.
    Exit codes: ``0`` pass, ``1`` verification failure, ``2`` pass with warnings.
    """
    from ..verify import _verify_single_commit

    if framework not in VALID_FRAMEWORKS:
        raise ValueError(f"Unsupported framework '{framework}'. Use: {', '.join(VALID_FRAMEWORKS)}")

    since_dt = parse_iso_utc(since) if since else None
    until_dt = parse_iso_utc(until) if until else None
    filtered_lineage: list[tuple[dict[str, Any], Path]] = []
    for c_data, c_dir in lineage:
        c_ts = parse_iso_utc(c_data.get("createdAt"))
        if since_dt and (c_ts is None or c_ts < since_dt):
            continue
        if until_dt and (c_ts is None or c_ts > until_dt):
            continue
        filtered_lineage.append((c_data, c_dir))

    policy = load_policy(flair_dir)
    require_signature = bool(policy.get("require_signature"))
    require_sandbox = bool(policy.get("require_sandbox"))
    commits_by_hash = {str(c.get("commitHash")): c for c, _ in lineage}

    checks: list[dict[str, Any]] = []
    has_failure = False
    has_warning = False

    lineage_entries: list[dict[str, Any]] = []
    provenance_entries: list[dict[str, Any]] = []
    arch_changes: list[dict[str, Any]] = []
    prev_arch: str | None = None
    first_bad_commit: str | None = None

    for c_data, c_dir in filtered_lineage:
        c_hash = str(c_data.get("commitHash") or "unknown")
        ok, warnings, reason = _verify_single_commit(
            c_data,
            c_dir,
            flair_dir,
            require_signature=require_signature,
            commits_by_hash=commits_by_hash,
        )
        if not ok:
            has_failure = True
            if first_bad_commit is None:
                first_bad_commit = c_hash
            checks.append({"check": f"commit:{c_hash[:12]}", "status": "FAIL", "reason": reason})
            sig_status = "invalid"
        elif "unsigned" in warnings:
            has_warning = True
            checks.append({"check": f"commit:{c_hash[:12]}", "status": "WARN", "reason": "commit is unsigned"})
            sig_status = "unsigned"
        else:
            checks.append({"check": f"commit:{c_hash[:12]}", "status": "PASS", "reason": "hash chain, signature, and weights verified"})
            sig_status = "valid"

        curr_arch = c_data.get("architectureHash")
        if prev_arch is not None and curr_arch != prev_arch:
            arch_changes.append({"commitHash": c_hash, "from": prev_arch, "to": curr_arch})
        prev_arch = curr_arch

        lineage_entries.append(
            {
                "commitHash": c_hash,
                "previousCommitHash": c_data.get("previousCommitHash"),
                "mergedParentHashes": c_data.get("mergedParentHashes"),
                "chainHash": c_data.get("chainHash"),
                "previousCommitChainHash": c_data.get("previousCommitChainHash"),
                "mergedParentChainHashes": c_data.get("mergedParentChainHashes"),
                "commitType": c_data.get("commitType"),
                "artifactEncoding": c_data.get("artifactEncoding"),
                "architectureHash": curr_arch,
                "reconstructedParamHash": c_data.get("reconstructedParamHash"),
                "signatureStatus": sig_status,
                "localSignature": c_data.get("localSignature"),
                "createdAt": c_data.get("createdAt"),
                "message": _redact_value(c_data.get("message")) if redacted else c_data.get("message"),
            }
        )

        self_metrics = c_data.get("metrics") or {}
        prov = c_data.get("provenance")
        if redacted and isinstance(prov, dict):
            prov = dict(prov)
            if "author" in prov:
                prov["author"] = "[REDACTED]"
        provenance_entries.append(
            {
                "commitHash": c_hash,
                "chainHash": c_data.get("chainHash"),
                "createdAt": c_data.get("createdAt"),
                "message": _redact_value(c_data.get("message")) if redacted else c_data.get("message"),
                "provenance": prov,
                "selfReportedMetrics": self_metrics,
                "metricsTrustTier": "self-reported",
            }
        )

    if remote_check is not None:
        checks.append(remote_check)
        if remote_check["status"] == "FAIL":
            has_failure = True
        elif remote_check["status"] == "WARN":
            has_warning = True

    if reproduction is not None:
        checks.append(reproduction)
        if reproduction["status"] == "FAIL":
            has_failure = True

    # Collect Evaluation Records for lineage
    chain_hash_set = {str(c.get("chainHash")) for c, _ in filtered_lineage if c.get("chainHash")}
    chain_to_commit = {str(c.get("chainHash")): c for c, _ in filtered_lineage if c.get("chainHash")}
    all_evals = load_all_eval_records(flair_dir)
    eval_entries: list[dict[str, Any]] = []
    has_non_strict_eval = False
    for rec in sorted(all_evals, key=lambda r: (r.get("startedAt") or "", r.get("resultId") or "")):
        c_data = chain_to_commit.get(str(rec.get("chainHash") or ""))
        if not c_data:
            continue
        ev_ok, tier, detail = verify_eval_record_static(rec, c_data, flair_dir)
        if not ev_ok:
            has_failure = True
            checks.append({"check": f"eval:{rec.get('resultId')}", "status": "FAIL", "reason": detail})
        sandbox_info = rec.get("sandbox") if isinstance(rec.get("sandbox"), dict) else {"backend": "none", "isolationLevel": "none"}
        iso_level = sandbox_info.get("isolationLevel") or "none"
        if iso_level != "strict":
            has_non_strict_eval = True
            if require_sandbox:
                has_failure = True
                checks.append({
                    "check": f"sandbox:{rec.get('resultId')}",
                    "status": "FAIL",
                    "reason": f"policy requires strict sandbox, but eval ran with isolationLevel='{iso_level}' ({sandbox_info.get('backend')})",
                })
            else:
                has_warning = True
                checks.append({
                    "check": f"sandbox:{rec.get('resultId')}",
                    "status": "WARN",
                    "reason": f"eval ran with isolationLevel='{iso_level}' ({sandbox_info.get('backend')})",
                })
        eval_entries.append(
            {
                "resultId": rec.get("resultId"),
                "recordHash": rec.get("recordHash"),
                "chainHash": rec.get("chainHash"),
                "commitHash": c_data.get("commitHash"),
                "evaluatorName": rec.get("evaluatorName"),
                "evaluatorSha256": rec.get("evaluatorSha256"),
                "datasetRootHash": rec.get("datasetRootHash"),
                "datasetStatus": rec.get("datasetStatus"),
                "metrics": rec.get("metrics"),
                "trustTier": tier,
                "trustTierReason": detail,
                "gates": rec.get("gates"),
                "gatesPassed": rec.get("gatesPassed"),
                "environment": rec.get("environment"),
                "startedAt": rec.get("startedAt"),
                "endedAt": rec.get("endedAt"),
                "signature": rec.get("signature"),
                "executionMode": rec.get("executionMode"),
                "sandbox": sandbox_info,
            }
        )

    # Flag when no evaluated metrics exist (FAIL only if policy requires eval; WARN otherwise).
    if not eval_entries:
        if bool(policy.get("require_eval")):
            has_failure = True
            checks.append({
                "check": "evaluation_coverage",
                "status": "FAIL",
                "reason": "policy requires Evaluation Records (require_eval: true), but none exist in lineage",
            })
        else:
            has_warning = True
            checks.append({
                "check": "evaluation_coverage",
                "status": "WARN",
                "reason": "no flair eval records in lineage (evaluation is optional; only self-reported metrics are present)",
            })

    # Detect metric regressions across lineage per evaluator
    regressions: list[dict[str, Any]] = []
    last_by_eval: dict[str, dict[str, Any]] = {}
    for ev in eval_entries:
        name = str(ev.get("evaluatorName") or "")
        prev_ev = last_by_eval.get(name)
        if prev_ev:
            try:
                eval_def, _ = load_evaluator(flair_dir, name)
                directions = {m["name"]: m["direction"] for m in eval_def.get("metrics") or []}
            except Exception:
                directions = {}
            for mk, mv in (ev.get("metrics") or {}).items():
                pv = (prev_ev.get("metrics") or {}).get(mk)
                if not isinstance(pv, (int, float)) or not isinstance(mv, (int, float)):
                    continue
                direction = directions.get(mk, "higher")
                if (direction == "higher" and mv < pv) or (direction == "lower" and mv > pv):
                    regressions.append(
                        {
                            "evaluator": name,
                            "metric": mk,
                            "fromResultId": prev_ev.get("resultId"),
                            "toResultId": ev.get("resultId"),
                            "fromValue": pv,
                            "toValue": mv,
                        }
                    )
        last_by_eval[name] = ev

    # Governance records: reviews + tags
    reviews_raw = _load_review_records(flair_dir, chain_hash_set)
    reviews_entries: list[dict[str, Any]] = []
    for r in reviews_raw:
        entry = dict(r)
        if redacted:
            if "message" in entry:
                entry["message"] = _redact_value(entry["message"])
            if "reviewer" in entry:
                entry["reviewer"] = _redact_value(entry["reviewer"])
        reviews_entries.append(entry)

    tags_entries = [t for t in _load_tags(flair_dir) if t.get("chainHash") in chain_hash_set]
    if redacted:
        tags_entries = [
            {**t, "message": _redact_value(t.get("message"))} if "message" in t else t
            for t in tags_entries
        ]

    # Structural diffs between consecutive commits
    changes_entries: list[dict[str, Any]] = []
    for idx in range(1, len(filtered_lineage)):
        prev_hash = str(filtered_lineage[idx - 1][0].get("commitHash"))
        curr_hash = str(filtered_lineage[idx][0].get("commitHash"))
        changes_entries.append(_compute_diff_summary(prev_hash, curr_hash))

    overall_status = "FAIL" if has_failure else ("WARN" if has_warning else "PASS")
    exit_code = 1 if has_failure else (2 if has_warning else 0)

    # Write canonical files (no volatile timestamps or paths!)
    output_dir.mkdir(parents=True, exist_ok=True)
    written_files: dict[str, bytes] = {}

    if "json" in formats:
        written_files["lineage.json"] = _canonical_json_text(
            {
                "version": 1,
                "status": overall_status,
                "firstBadCommit": first_bad_commit,
                "architectureChanges": arch_changes,
                "commits": lineage_entries,
            }
        ).encode("utf-8")
        written_files["provenance.json"] = _canonical_json_text(
            {"version": 1, "entries": provenance_entries}
        ).encode("utf-8")
        written_files["evals.json"] = _canonical_json_text(
            {"version": 1, "results": eval_entries, "regressions": regressions}
        ).encode("utf-8")
        written_files["reviews.json"] = _canonical_json_text(
            {"version": 1, "reviews": reviews_entries, "tags": tags_entries}
        ).encode("utf-8")
        written_files["changes.json"] = _canonical_json_text(
            {"version": 1, "diffs": changes_entries}
        ).encode("utf-8")

    written_files["limitations.md"] = _build_limitations_md(redacted=redacted, has_non_strict_eval=has_non_strict_eval).encode("utf-8")

    if "html" in formats:
        written_files["summary.html"] = _render_summary_html(
            framework=framework,
            status_label=overall_status,
            checks=checks,
            lineage_entries=lineage_entries,
            eval_entries=eval_entries,
            reviews_entries=reviews_entries,
            tags_entries=tags_entries,
            changes_entries=changes_entries,
            arch_changes=arch_changes,
            redacted=redacted,
        ).encode("utf-8")

    manifest_files: dict[str, str] = {}
    for rel_name in sorted(written_files.keys()):
        data = written_files[rel_name]
        (output_dir / rel_name).write_bytes(data)
        manifest_files[rel_name] = _sha256_bytes(data)

    manifest_obj = {
        "version": 1,
        "framework": framework,
        "redacted": redacted,
        "status": overall_status,
        "files": manifest_files,
    }
    manifest_bytes = _canonical_json_text(manifest_obj).encode("utf-8")
    (output_dir / "manifest.json").write_bytes(manifest_bytes)
    manifest_sha256 = _sha256_bytes(manifest_bytes)

    # Volatile metadata + signature live exclusively inside manifest.sig
    sig_obj: dict[str, Any] = {
        "domain": AUDIT_MANIFEST_SIGNATURE_DOMAIN,
        "manifestSha256": manifest_sha256,
        "exportedAt": utc_now_iso(),
        "signature": None,
        "keyFingerprint": None,
        "algorithm": None,
    }
    identities = load_ssh_agent_identities()
    if identities:
        identity = identities[0]
        payload = {
            "domain": AUDIT_MANIFEST_SIGNATURE_DOMAIN,
            "manifestSha256": manifest_sha256,
            "exportedAt": sig_obj["exportedAt"],
        }
        sig_obj["algorithm"] = "ssh-ed25519"
        sig_obj["keyFingerprint"] = identity.fingerprint
        sig_obj["signature"] = sign_domain_bytes(canonical_json_bytes(payload), identity)

    (output_dir / "manifest.sig").write_text(_canonical_json_text(sig_obj), encoding="utf-8")

    return exit_code, manifest_sha256, checks
