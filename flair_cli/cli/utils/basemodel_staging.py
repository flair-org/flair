"""Offline local-first staging utilities for repository Base Models.

Stores staged Base Model binaries under `.flair/.basemodel/` and metadata under
`.flair/basemodel.json` so `flair basemodel add` runs 100% offline and `flair remote add`
never overwrites staged state when updating `.flair/repo.json`.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...core.config import ALLOWED_BASE_MODEL_EXTENSIONS

BASEMODEL_META_FILE = "basemodel.json"
BASEMODEL_STAGE_DIR = ".basemodel"
GENESIS_COMMIT_HASH = "_GENESIS_COMMIT_"


def _resolve_flair_dir(flair_dir: Path | None = None) -> Path:
    return flair_dir if flair_dir is not None else (Path.cwd() / ".flair")


def get_basemodel_meta_path(flair_dir: Path | None = None) -> Path:
    return _resolve_flair_dir(flair_dir) / BASEMODEL_META_FILE


def get_basemodel_stage_dir(flair_dir: Path | None = None) -> Path:
    return _resolve_flair_dir(flair_dir) / BASEMODEL_STAGE_DIR


def compute_file_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def load_basemodel_state(flair_dir: Path | None = None) -> dict[str, Any] | None:
    """Load `.flair/basemodel.json` if present."""
    meta_path = get_basemodel_meta_path(flair_dir)
    if not meta_path.exists():
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_basemodel_state(state: dict[str, Any], flair_dir: Path | None = None) -> None:
    """Write `.flair/basemodel.json`."""
    fdir = _resolve_flair_dir(flair_dir)
    fdir.mkdir(parents=True, exist_ok=True)
    meta_path = get_basemodel_meta_path(fdir)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_staged_basemodel(flair_dir: Path | None = None) -> tuple[dict[str, Any], Path] | None:
    """Return `(metadata, staged_file_path)` if a Base Model is staged locally and ready to push."""
    fdir = _resolve_flair_dir(flair_dir)
    state = load_basemodel_state(fdir)
    if not state or state.get("status") != "STAGED":
        return None
    staged_name = state.get("stagedFile") or state.get("fileName")
    if not staged_name:
        return None
    staged_path = get_basemodel_stage_dir(fdir) / staged_name
    if not staged_path.exists():
        return None
    return state, staged_path


def is_basemodel_pushed_locally(
    repo_config: dict[str, Any] | None = None,
    flair_dir: Path | None = None,
) -> bool:
    """Return True if a Base Model is already finalized/pushed locally or known on repo metadata."""
    fdir = _resolve_flair_dir(flair_dir)
    state = load_basemodel_state(fdir)
    if state and state.get("status") == "PUSHED":
        return True
    if isinstance(repo_config, dict):
        if repo_config.get("baseModelHash"):
            return True
        bm = repo_config.get("baseModel")
        if isinstance(bm, dict) and (bm.get("cid") or bm.get("uri") or bm.get("url")):
            return True
        if isinstance(bm, str) and bm.strip():
            return True
    return False


def has_pushed_commits_locally(flair_dir: Path | None = None) -> bool:
    """Return True if REMOTE_HEAD records an already-pushed remote commit."""
    fdir = _resolve_flair_dir(flair_dir)
    remote_head_file = fdir / "REMOTE_HEAD"
    if not remote_head_file.exists():
        return False
    try:
        with open(remote_head_file, "r", encoding="utf-8") as f:
            rh = json.load(f)
        if not isinstance(rh, dict):
            return False
        head_commit = rh.get("latestCommitHash") or rh.get("previousCommit")
        return bool(head_commit and head_commit != GENESIS_COMMIT_HASH)
    except Exception:
        return False


def check_cached_admin_authorization(
    repo_config: dict[str, Any] | None,
    principal: str | None,
) -> tuple[bool, str]:
    """Offline RBAC pre-check using cached owner/admin metadata in `.flair/repo.json`.

    Only rejects when cached ownership metadata is explicitly present and excludes the
    current principal. Authoritative enforcement always happens on the backend in
    `POST /push/manifest`.
    """
    if not isinstance(repo_config, dict):
        return True, ""

    owner = repo_config.get("ownerAddress") or repo_config.get("owner")
    admin_ids = repo_config.get("adminIds")

    if not owner and not admin_ids:
        return True, ""

    if not principal:
        # Unauthenticated offline check: if repo already has an explicit owner/admins,
        # defer final check unless principal is missing while linked to a remote.
        if repo_config.get("remote"):
            return False, "Permission denied: only repository owner or admin can upload a base model."
        return True, ""

    if owner and principal == owner:
        return True, ""

    if isinstance(admin_ids, list) and principal in admin_ids:
        return True, ""

    return False, "Permission denied: only repository owner or admin can upload a base model."


def stage_basemodel_file(
    file_path: Path,
    force: bool = False,
    flair_dir: Path | None = None,
    repo_config: dict[str, Any] | None = None,
    principal: str | None = None,
) -> tuple[bool, str, int, dict[str, Any] | None]:
    """Validate and stage a Base Model file locally under `.flair/.basemodel/`.

    Returns:
        (success, message, exit_code, metadata_dict_or_None)
    """
    fdir = _resolve_flair_dir(flair_dir)

    # 1. File existence & extension checks
    if not file_path.exists() or not file_path.is_file():
        return False, f"File not found: {file_path}", 1, None

    ext = file_path.suffix.lower()
    if ext not in ALLOWED_BASE_MODEL_EXTENSIONS:
        allowed = ", ".join(ALLOWED_BASE_MODEL_EXTENSIONS)
        return False, f"Invalid file type: {file_path.suffix} (allowed: {allowed})", 1, None

    # 2. Offline cached Owner/Admin pre-check
    allowed_admin, denial_reason = check_cached_admin_authorization(repo_config, principal)
    if not allowed_admin:
        return False, denial_reason, 2, None

    # 3. Post-push immutability check
    if is_basemodel_pushed_locally(repo_config, fdir):
        return (
            False,
            "Base model already exists. Base models are immutable and cannot be overwritten.",
            1,
            None,
        )

    # 4. First-commit-only local guard
    if has_pushed_commits_locally(fdir):
        return (
            False,
            "Cannot stage a base model after commits have already been pushed. "
            "Base models can only be uploaded with the first commit in an empty repository.",
            1,
            None,
        )

    # 5. Existing unpushed staged base model check
    existing_state = load_basemodel_state(fdir)
    if existing_state and existing_state.get("status") == "STAGED" and not force:
        existing_name = existing_state.get("fileName", "unknown")
        return (
            False,
            f"Base model '{existing_name}' is already staged locally. "
            "Use --force to replace it or 'flair basemodel delete' to unstage.",
            1,
            None,
        )

    # 6. Copy into `.flair/.basemodel/` and write `.flair/basemodel.json`
    stage_dir = get_basemodel_stage_dir(fdir)
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    dest_path = stage_dir / file_path.name
    shutil.copy2(file_path, dest_path)

    sha256_digest = compute_file_sha256(dest_path)
    file_size = dest_path.stat().st_size

    meta: dict[str, Any] = {
        "fileName": file_path.name,
        "fileExtension": ext,
        "stagedFile": file_path.name,
        "sha256": sha256_digest,
        "size": file_size,
        "status": "STAGED",
        "stagedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "pushedAt": None,
        "cid": None,
        "url": None,
    }
    save_basemodel_state(meta, fdir)
    return True, "Base model staged locally for first push.", 0, meta


def unstage_basemodel(flair_dir: Path | None = None) -> tuple[bool, str]:
    """Remove an unpushed locally staged Base Model."""
    fdir = _resolve_flair_dir(flair_dir)
    state = load_basemodel_state(fdir)
    if not state or state.get("status") != "STAGED":
        return False, "No locally staged base model to remove."

    stage_dir = get_basemodel_stage_dir(fdir)
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)

    meta_path = get_basemodel_meta_path(fdir)
    if meta_path.exists():
        meta_path.unlink()

    return True, f"Unstaged local base model '{state.get('fileName', '')}'."


def mark_basemodel_pushed(
    cid: str | None,
    url: str | None,
    file_extension: str | None = None,
    flair_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Transition `.flair/basemodel.json` to PUSHED, update `repo.json`, and clean up `.flair/.basemodel/`."""
    fdir = _resolve_flair_dir(flair_dir)
    state = load_basemodel_state(fdir) or {}
    ext = file_extension or state.get("fileExtension")

    state.update(
        {
            "status": "PUSHED",
            "cid": cid or state.get("cid"),
            "url": url or state.get("url"),
            "fileExtension": ext,
            "pushedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
    )
    save_basemodel_state(state, fdir)

    # Remove temporary staged weight copy to avoid duplicating large weights on disk
    stage_dir = get_basemodel_stage_dir(fdir)
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)

    # Mirror baseModelHash / baseModel onto `.flair/repo.json`
    repo_file = fdir / "repo.json"
    if repo_file.exists():
        try:
            with open(repo_file, "r", encoding="utf-8") as f:
                repo_data = json.load(f)
            if isinstance(repo_data, dict):
                if cid:
                    repo_data["baseModelHash"] = cid
                repo_data["baseModel"] = {
                    "cid": cid,
                    "url": url,
                    "uri": url,
                    "extension": ext,
                }
                with open(repo_file, "w", encoding="utf-8") as f:
                    json.dump(repo_data, f, indent=2)
        except Exception:
            pass

    return state


def build_manifest_basemodel_descriptor(flair_dir: Path | None = None) -> dict[str, Any] | None:
    """Build the optional `baseModel` descriptor for `POST /push/manifest`."""
    staged = get_staged_basemodel(flair_dir)
    if not staged:
        return None
    meta, staged_path = staged
    return {
        "fileName": meta["fileName"],
        "fileExtension": meta["fileExtension"],
        "sha256": meta.get("sha256") or compute_file_sha256(staged_path),
        "size": meta.get("size") or staged_path.stat().st_size,
    }
