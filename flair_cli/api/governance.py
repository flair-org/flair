"""API client helpers for FlairHub governance, eval, audit, and bisect endpoints (ADR 0014 / ADR 0015)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .utils import _base_url, _client_with_auth


def _repo_url(repo_hash: str, suffix: str) -> str:
    return f"{_base_url()}/api/repo/hash/{repo_hash}{suffix}"


def list_keys(repo_hash: str) -> list[dict[str, Any]]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/keys"))
        r.raise_for_status()
        return r.json().get("data", [])


def trust_key(repo_hash: str, public_key: str, label: str | None = None) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, "/keys/trust"), json={"publicKey": public_key, "label": label})
        r.raise_for_status()
        return r.json().get("data", {})


def revoke_key(repo_hash: str, fingerprint: str, *, reason: str | None = None, compromised: bool = False) -> dict[str, Any]:
    from urllib.parse import quote

    with _client_with_auth() as client:
        r = client.post(
            _repo_url(repo_hash, f"/keys/{quote(fingerprint, safe='')}/revoke"),
            json={"reason": reason, "compromised": compromised},
        )
        r.raise_for_status()
        return r.json().get("data", {})


def get_policy(repo_hash: str) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/policy"))
        r.raise_for_status()
        return r.json().get("data", {})


def update_policy(repo_hash: str, policy: dict[str, Any]) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.put(_repo_url(repo_hash, "/policy"), json=policy)
        r.raise_for_status()
        return r.json().get("data", {})


def list_evaluators(repo_hash: str) -> list[dict[str, Any]]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/evals"))
        r.raise_for_status()
        return r.json().get("data", [])


def register_evaluator(
    repo_hash: str,
    *,
    name: str,
    script_path: Path,
    metrics: list[dict[str, str]],
    dataset_fingerprint: dict[str, Any],
    seed: int = 42,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import json

    with _client_with_auth() as client:
        with open(script_path, "rb") as f:
            r = client.post(
                _repo_url(repo_hash, "/evals"),
                data={
                    "name": name,
                    "metrics": json.dumps(metrics),
                    "datasetFingerprint": json.dumps(dataset_fingerprint),
                    "seed": str(seed),
                    **({"runtime": json.dumps(runtime)} if runtime else {}),
                },
                files={"script": (script_path.name, f, "text/x-python")},
            )
        r.raise_for_status()
        return r.json().get("data", {})


def submit_eval_result(repo_hash: str, record: dict[str, Any]) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, "/evals/results"), json=record)
        r.raise_for_status()
        return r.json().get("data", {})


def list_eval_results(repo_hash: str, *, commit_hash: str | None = None, chain_hash: str | None = None) -> list[dict[str, Any]]:
    params = {}
    if commit_hash:
        params["commitHash"] = commit_hash
    if chain_hash:
        params["chainHash"] = chain_hash
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/evals/results"), params=params)
        r.raise_for_status()
        return r.json().get("data", [])


def verify_eval_result(repo_hash: str, result_id: str) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, f"/evals/results/{result_id}/verify"))
        r.raise_for_status()
        return r.json().get("data", {})


def list_reviews(repo_hash: str, *, chain_hash: str | None = None) -> list[dict[str, Any]]:
    params = {"chainHash": chain_hash} if chain_hash else {}
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/reviews"), params=params)
        r.raise_for_status()
        return r.json().get("data", [])


def submit_review(repo_hash: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, f"/reviews/{action}"), json=payload)
        r.raise_for_status()
        return r.json().get("data", {})


def list_tags(repo_hash: str) -> list[dict[str, Any]]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/tags"))
        r.raise_for_status()
        return r.json().get("data", [])


def save_tag(repo_hash: str, payload: dict[str, Any]) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, "/tags"), json=payload)
        r.raise_for_status()
        return r.json().get("data", {})


def delete_tag(repo_hash: str, name: str) -> dict[str, Any]:
    from urllib.parse import quote

    with _client_with_auth() as client:
        r = client.delete(_repo_url(repo_hash, f"/tags/{quote(name, safe='')}"))
        r.raise_for_status()
        return r.json().get("data", {})


def get_audit_log(repo_hash: str, *, since: str | None = None, until: str | None = None) -> dict[str, Any]:
    params = {}
    if since:
        params["since"] = since
    if until:
        params["until"] = until
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/audit/log"), params=params)
        r.raise_for_status()
        return r.json().get("data", {})


def get_audit_diff(repo_hash: str, from_ref: str, to_ref: str) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/audit/diff"), params={"from": from_ref, "to": to_ref})
        r.raise_for_status()
        return r.json().get("data", {})


def get_audit_pack(repo_hash: str, ref: str, *, redact: bool = False) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.get(_repo_url(repo_hash, "/audit/pack"), params={"ref": ref, "redact": str(redact).lower()})
        r.raise_for_status()
        return r.json().get("data", {})


def get_audit_inventory() -> list[dict[str, Any]]:
    with _client_with_auth() as client:
        r = client.get(f"{_base_url()}/api/audit/inventory")
        r.raise_for_status()
        return r.json().get("data", [])


def start_bisect(repo_hash: str, good: str, bad: str) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, "/bisect/start"), json={"good": good, "bad": bad})
        r.raise_for_status()
        return r.json().get("data", {})


def step_bisect(repo_hash: str, session_id: str, verdict: str, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(
            _repo_url(repo_hash, f"/bisect/{session_id}/step"),
            json={"verdict": verdict, "metrics": metrics},
        )
        r.raise_for_status()
        return r.json().get("data", {})


def reset_bisect(repo_hash: str, session_id: str) -> dict[str, Any]:
    with _client_with_auth() as client:
        r = client.post(_repo_url(repo_hash, f"/bisect/{session_id}/reset"))
        r.raise_for_status()
        return r.json().get("data", {})
