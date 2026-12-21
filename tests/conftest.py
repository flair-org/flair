"""
Pytest fixtures for Federated Learning CLI tests.
Includes multi-actor environment isolation, mocked auth/session,
mocked SSH agent identities, mocked ZKP (EZKL), and shared MockFederatedBackend.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Generator
from unittest.mock import MagicMock, patch

import pytest
import torch
import numpy as np
import httpx

# Ensure FLAIR_CONFIG_DIR is set immediately so imports never attempt to write to ~/.flair
if "FLAIR_CONFIG_DIR" not in os.environ:
    _default_test_cfg = Path(tempfile.gettempdir()) / "flair_pytest_default_config"
    _default_test_cfg.mkdir(parents=True, exist_ok=True)
    os.environ["FLAIR_CONFIG_DIR"] = str(_default_test_cfg)


def make_mock_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode("utf-8").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8").rstrip("=")
    return f"{header}.{body}.mock_signature"


class FakeLoop(asyncio.AbstractEventLoop):
    """
    Lightweight EventLoop stub that avoids Windows ProactorEventLoop / socketpair hangs
    during sandboxed pytest execution.
    """
    def __init__(self):
        self._is_closed = False

    def run_until_complete(self, coro):
        if hasattr(coro, "close"):
            try:
                coro.close()
            except Exception:
                pass

    def is_closed(self):
        return self._is_closed

    def close(self):
        self._is_closed = True


@pytest.fixture
def multi_actor_env(tmp_path: Path) -> Generator[Dict[str, Any], None, None]:
    """
    Creates an isolated multi-actor environment for Actor A (admin) and Actor B (contributor).
    Provides separate working directories and separate config directories.
    """
    actor_a_dir = tmp_path / "workspace_actor_a"
    actor_a_config = tmp_path / "config_actor_a"
    actor_b_dir = tmp_path / "workspace_actor_b"
    actor_b_config = tmp_path / "config_actor_b"

    actor_a_dir.mkdir(parents=True, exist_ok=True)
    actor_a_config.mkdir(parents=True, exist_ok=True)
    actor_b_dir.mkdir(parents=True, exist_ok=True)
    actor_b_config.mkdir(parents=True, exist_ok=True)

    # Actor A Session (Admin)
    session_a = {
        "token": "mock-jwt-admin-token-actor-a",
        "principal": "ActorAAdminWalletAddress11111111111111111111",
        "wallet_address": "ActorAAdminWalletAddress11111111111111111111",
        "expires_at": "2099-01-01T00:00:00Z"
    }
    (actor_a_config / "session.json").write_text(json.dumps(session_a), encoding="utf-8")

    # Actor B Session (Contributor)
    session_b = {
        "token": "mock-jwt-contributor-token-actor-b",
        "principal": "ActorBContributorWalletAddress22222222222222",
        "wallet_address": "ActorBContributorWalletAddress22222222222222",
        "expires_at": "2099-01-01T00:00:00Z"
    }
    (actor_b_config / "session.json").write_text(json.dumps(session_b), encoding="utf-8")

    original_env = os.environ.get("FLAIR_CONFIG_DIR")
    original_cwd = os.getcwd()

    env_data = {
        "actor_a": {
            "cwd": actor_a_dir,
            "config": actor_a_config,
            "wallet": session_a["wallet_address"],
            "token": session_a["token"],
            "role": "admin"
        },
        "actor_b": {
            "cwd": actor_b_dir,
            "config": actor_b_config,
            "wallet": session_b["wallet_address"],
            "token": session_b["token"],
            "role": "contributor"
        },
    }

    try:
        yield env_data
    finally:
        os.chdir(original_cwd)
        if original_env is not None:
            os.environ["FLAIR_CONFIG_DIR"] = original_env
        else:
            os.environ.pop("FLAIR_CONFIG_DIR", None)


@pytest.fixture
def mock_ssh_agent():
    """
    Mocks SSH agent keys and signing so tests do not require an active ssh-agent process.
    """
    mock_identity = MagicMock()
    mock_identity.fingerprint = "SHA256:mockfingerprint123456789"
    mock_identity.public_key_openssh = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey"

    with patch("flair_cli.cli.push.load_ssh_agent_identities", return_value=[mock_identity]), \
         patch("flair_cli.cli.push.find_agent_identity_by_fingerprint", return_value=mock_identity), \
         patch("flair_cli.cli.push.sign_canonical_payload", return_value="mock-signature-base64"), \
         patch("flair_cli.cli.auth.load_ssh_agent_identities", return_value=[mock_identity]):
        yield {
            "identity": mock_identity,
            "fingerprint": "SHA256:mockfingerprint123456789",
            "signature": "mock-signature-base64"
        }


@pytest.fixture
def mock_zkp():
    """No-op compatibility fixture retained after extracting ZKP into flair-zkp."""
    yield


@pytest.fixture
def dummy_pytorch_model():
    """
    Creates a simple PyTorch model file for testing.
    """
    class SimpleNet(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.linear = torch.nn.Linear(4, 2)

        def forward(self, x):
            return self.linear(x)

    def _creator(path: Path):
        model = SimpleNet()
        torch.save(model.state_dict(), path)
        return path

    return _creator


@pytest.fixture
def cli_runner():
    from typer.testing import CliRunner
    return CliRunner()


class MockFederatedBackend:
    """Stateful in-memory mock backend capturing multi-actor repository state."""

    def __init__(self, owner_address: str = "ActorAAdminWalletAddress11111111111111111111"):
        self.repo_hash = "mock-repo-hash-abc123456789"
        self.repo_id = "mock-repo-id-abc123"
        self.repo_name = "test-federated-repo"
        self.owner_address = owner_address
        self.admin_ids = [owner_address]
        self.base_model_cid = None
        self.base_model_url = None
        self.branches = {
            "main": {
                "branchId": "branch-main-id",
                "branchHash": "branch-main-hash-111",
                "name": "main",
                "commits": []
            }
        }
        self.commits: dict[str, dict] = {}
        self.keys = [{"fingerprint": "SHA256:mockfingerprint123456789", "publicKey": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey"}]
        self.call_counts: dict[str, int] = {}
        self.received_manifest_payloads: list[dict] = []
        self.received_finalize_payloads: list[dict] = []
        self.staged_basemodel_receipts: dict[str, dict] = {}
        self.basemodel_upload_calls: int = 0
        self.enforce_mandatory_basemodel: bool = True

    def _current_caller_principal(self) -> str | None:
        try:
            from flair_cli.core.session import load_session
            sess = load_session()
            if sess:
                return sess.principal or sess.wallet_address
        except Exception:
            pass
        return None

    def _make_error_resp(self, status_code: int, message: str):
        err_resp = MagicMock()
        err_resp.status_code = status_code
        err_resp.json.return_value = {"error": {"message": message}}
        err_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            message, request=MagicMock(), response=err_resp
        )
        return err_resp

    def create_repo(self, payload):
        self.repo_name = payload.get("name", self.repo_name)
        return {
            "id": self.repo_id,
            "hash": self.repo_hash,
            "repoHash": self.repo_hash,
            "name": self.repo_name,
            "ownerAddress": self.owner_address,
            "adminIds": self.admin_ids,
            "metadata": payload.get("metadata", {"framework": "PyTorch"})
        }

    def get_repo_by_hash(self, repo_hash):
        return {
            "id": self.repo_id,
            "hash": self.repo_hash,
            "repoHash": self.repo_hash,
            "name": self.repo_name,
            "ownerAddress": self.owner_address,
            "adminIds": self.admin_ids,
            "metadata": {"framework": "PyTorch"}
        }

    def upload_base_model(self, repo_hash, file_path):
        self.base_model_cid = "QmMockBaseModelCID123"
        self.base_model_url = f"https://mock-storage.flair/base/{Path(file_path).name}"
        return {
            "cid": self.base_model_cid,
            "url": self.base_model_url,
            "fileExtension": Path(file_path).suffix
        }

    def get_base_model_url(self, repo_hash):
        if not self.base_model_url:
            raise Exception("No base model exists")
        return {
            "data": self.base_model_url,
            "fileExtension": ".pt"
        }

    def delete_base_model(self, repo_hash):
        self.base_model_cid = None
        self.base_model_url = None
        return True

    def get_branch_by_name(self, repo_hash, branch_name):
        return self.branches.get(branch_name, {
            "id": f"branch-{branch_name}-id",
            "branchId": f"branch-{branch_name}-id",
            "branchHash": f"branch-{branch_name}-hash",
            "name": branch_name,
            "commits": []
        })

    def create_branch(self, repo_hash, name, parent_hash=None, description=""):
        branch = {
            "id": f"branch-{name}-id",
            "branchId": f"branch-{name}-id",
            "branchHash": f"branch-{name}-hash",
            "name": name,
            "commits": []
        }
        self.branches[name] = branch
        return branch

    def get_branches(self, repo_hash):
        return list(self.branches.values())

    def clone_repository(self, repo_hash):
        branch_commits = self.branches["main"]["commits"]
        latest_hash = branch_commits[-1] if branch_commits else None

        def _commit_meta(chash):
            rec = self.commits.get(chash, {})
            if not isinstance(rec, dict):
                rec = {}
            url = rec.get("_artifactUrl")
            ext = rec.get("_artifactExt") or ".pt.zz"
            params_obj = {"ipfsObject": {"uri": url, "extension": ext}} if url else {}
            return {
                "commitHash": chash,
                "message": rec.get("message") or f"Commit {chash[:8]}",
                "previousCommitHash": rec.get("previousCommitHash") or "_GENESIS_COMMIT_",
                "commitType": rec.get("commitType") or "CHECKPOINT",
                "artifactEncoding": rec.get("artifactEncoding") or "FULL_PARAMETERS",
                "codec": rec.get("codec"),
                "compressionMode": rec.get("compressionMode"),
                "deltaEncoding": rec.get("deltaEncoding"),
                "artifactFormatVersion": rec.get("artifactFormatVersion"),
                "parameterDtype": rec.get("parameterDtype"),
                "paramHash": rec.get("paramHash"),
                "reconstructedParamHash": rec.get("reconstructedParamHash"),
                "architectureHash": rec.get("architectureHash"),
                "classSpace": rec.get("classSpace"),
                "classSpaceHash": rec.get("classSpaceHash"),
                "params": params_obj,
            }

        latest_commit_dict = _commit_meta(latest_hash) if latest_hash else None
        commit_chain = [_commit_meta(h) for h in branch_commits] if latest_hash else []
        return {
            "repo": {
                "name": self.repo_name,
                "hash": self.repo_hash,
                "id": self.repo_id,
                "owner": self.owner_address,
                "metadata": {"framework": "PyTorch"},
                "baseModel": {"uri": self.base_model_url, "cid": self.base_model_cid, "extension": ".pt"} if self.base_model_url else None
            },
            "branches": [
                {
                    "name": bname,
                    "hash": b["branchHash"],
                    "branchHash": b["branchHash"],
                    "isDefault": (bname == "main"),
                    "latestCommit": latest_commit_dict if bname == "main" else None,
                    "commitChain": commit_chain if bname == "main" else [],
                }
                for bname, b in self.branches.items()
            ]
        }

    def handle_delete(self, url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        url_str = str(url)
        if "basemodel/delete" in url_str:
            self.base_model_cid = None
            self.base_model_url = None
            resp.json.return_value = {"data": "deleted-cid"}
        elif "branch/hash" in url_str:
            resp.json.return_value = {"data": "deleted"}
        else:
            resp.json.return_value = {"status": "SUCCESS"}
        return resp

    def handle_post(self, url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        url_str = str(url)

        endpoint_key = url_str.split("/api/")[-1] if "/api/" in url_str else url_str
        self.call_counts[endpoint_key] = self.call_counts.get(endpoint_key, 0) + 1

        if "push/manifest" in url_str:
            json_body = kwargs.get("json", {})
            self.received_manifest_payloads.append(json_body)
            bname = json_body.get("targetBranch", {}).get("name", "main")
            self._current_push_branch = bname
            commits_in_manifest = json_body.get("commits", [])
            base_model_req = json_body.get("baseModel")

            repo_has_commits = bool(self.commits) or any(
                bool(b.get("commits")) for b in self.branches.values()
            )
            first_prev = commits_in_manifest[0].get("previousCommitHash") if commits_in_manifest else None
            is_genesis = (not first_prev) or (first_prev == "_GENESIS_COMMIT_")

            bm_negotiation = None
            if base_model_req:
                caller = self._current_caller_principal()
                if caller and caller != self.owner_address and caller not in self.admin_ids:
                    return self._make_error_resp(
                        403,
                        "Only the repository owner or an admin can upload the base model.",
                    )
                if self.base_model_cid or self.base_model_url:
                    return self._make_error_resp(
                        409,
                        "Base model already exists and cannot be overwritten.",
                    )
                if repo_has_commits or not is_genesis:
                    return self._make_error_resp(
                        409,
                        "Base model can only be uploaded with the first commit in an empty repository.",
                    )
                bm_sha = base_model_req.get("sha256", "mocksha")
                cached_receipt = self.staged_basemodel_receipts.get(bm_sha)
                if cached_receipt:
                    bm_negotiation = {
                        "needsUpload": False,
                        "uploadToken": None,
                        "receiptToken": cached_receipt["baseModelReceiptToken"],
                        "cid": cached_receipt["cid"],
                        "fileExtension": cached_receipt["fileExtension"],
                        "url": cached_receipt["url"],
                    }
                else:
                    bm_negotiation = {
                        "needsUpload": True,
                        "uploadToken": f"mock-bm-upload-token-{bm_sha[:8]}",
                        "receiptToken": None,
                        "cid": None,
                        "fileExtension": base_model_req.get("fileExtension", ".pt"),
                        "url": None,
                    }
            elif (
                self.enforce_mandatory_basemodel
                and not repo_has_commits
                and not self.base_model_cid
                and not self.base_model_url
                and is_genesis
            ):
                return self._make_error_resp(
                    400,
                    "The first commit of a repository must include a base model.",
                )

            existing_commit_hash_map = {}
            missing_commits = []

            known_hashes = set()
            local_to_auth = {}
            for k, val in self.commits.items():
                known_hashes.add(k)
                if isinstance(val, dict):
                    c_sha = val.get("commitHash") or k
                    l_id = val.get("localCommitHash")
                    if l_id:
                        local_to_auth[l_id] = c_sha
                    known_hashes.add(c_sha)
            if bname in self.branches:
                for c_sha in self.branches[bname].get("commits", []):
                    known_hashes.add(c_sha)

            for c in commits_in_manifest:
                lch = c.get("localCommitHash")
                if lch in local_to_auth:
                    existing_commit_hash_map[lch] = local_to_auth[lch]
                elif lch in known_hashes:
                    existing_commit_hash_map[lch] = lch
                else:
                    missing_commits.append({
                        "localCommitHash": lch,
                        "needsParams": True,
                        "needsZkp": c.get("commitType") != "CHECKPOINT",
                        "sessionId": f"mock-session-{lch}",
                        "initiateToken": make_mock_jwt({"jti": f"mock-jti-{lch}", "sub": "test-user"}),
                        "zkmlToken": "mock-zkml-token-555"
                    })

            is_up_to_date = (len(commits_in_manifest) > 0 and len(missing_commits) == 0)

            manifest_resp_data = {
                "pushSessionId": "mock-push-session-123",
                "status": "UP_TO_DATE" if is_up_to_date else "NEGOTIATED",
                "branchHash": f"branch-{bname}-hash",
                "upToDate": is_up_to_date,
                "existingCommitHashMap": existing_commit_hash_map,
                "missingCommits": missing_commits
            }
            if bm_negotiation is not None:
                manifest_resp_data["baseModel"] = bm_negotiation

            resp.json.return_value = {"data": manifest_resp_data}
        elif "push/basemodel-upload" in url_str:
            self.basemodel_upload_calls += 1
            data_fields = kwargs.get("data", {})
            bm_sha = data_fields.get("sha256", "mocksha")
            receipt = {
                "baseModelReceiptToken": f"mock-bm-receipt-{bm_sha[:8]}",
                "cid": f"bafybasemodel{bm_sha[:12]}",
                "fileExtension": ".pt",
                "url": f"https://flair.mock/basemodel/{bm_sha[:12]}.pt",
            }
            self.staged_basemodel_receipts[bm_sha] = receipt
            resp.json.return_value = {"data": receipt}
        elif "push/finalize" in url_str:
            json_body = kwargs.get("json", {})
            self.received_finalize_payloads.append(json_body)
            envelopes = json_body.get("commits", [])
            completed = json_body.get("completedCommits", [])
            if envelopes:
                commit_ids = [e.get("localCommitHash") for e in envelopes if isinstance(e, dict)]
            else:
                commit_ids = completed
            bname = getattr(self, "_current_push_branch", "main")
            base_count = len(self.branches[bname]["commits"]) if bname in self.branches else len(self.commits)
            hash_map = {
                c_uuid: f"sha256-authoritative-{base_count + idx + 1}-{c_uuid[:8]}"
                for idx, c_uuid in enumerate(commit_ids)
            }
            for c_uuid, c_sha in hash_map.items():
                env = next((e for e in envelopes if isinstance(e, dict) and e.get("localCommitHash") == c_uuid), {})
                uploads = getattr(self, "_session_uploads", {})
                up = uploads.get(env.get("sessionId"), {})
                rec = {
                    **env,
                    "commitHash": c_sha,
                    "localCommitHash": c_uuid,
                    "_artifactUrl": up.get("url"),
                    "_artifactExt": up.get("ext"),
                }
                self.commits[c_sha] = rec
                if bname in self.branches:
                    if c_sha not in self.branches[bname]["commits"]:
                        self.branches[bname]["commits"].append(c_sha)
            latest_hash = list(hash_map.values())[-1] if hash_map else "sha256-head"

            bm_final_resp = None
            bm_receipt_token = json_body.get("baseModelReceiptToken")
            if bm_receipt_token:
                matched = next(
                    (r for r in self.staged_basemodel_receipts.values() if r["baseModelReceiptToken"] == bm_receipt_token),
                    None,
                )
                cid = matched["cid"] if matched else "bafybasemodelfinal"
                url = matched["url"] if matched else "https://flair.mock/basemodel/final.pt"
                ext = matched["fileExtension"] if matched else ".pt"
                self.base_model_cid = cid
                self.base_model_url = url
                bm_final_resp = {"cid": cid, "fileExtension": ext, "url": url}

            finalize_data = {
                "success": True,
                "branchHead": latest_hash,
                "commitHashMap": hash_map,
                "verificationStatus": "PENDING"
            }
            if bm_final_resp:
                finalize_data["baseModel"] = bm_final_resp
            resp.json.return_value = {"data": finalize_data}
        elif "commit/create/initiate" in url_str:
            resp.json.return_value = {
                "sessionId": "mock-session-123",
                "initiateToken": make_mock_jwt({"jti": "mock-jti-nonce-987", "sub": "test-user"})
            }
        elif "commit/create/zkml-check" in url_str:
            resp.json.return_value = {"unique": True, "zkmlToken": "mock-zkml-token-555"}
        elif "commit/create/zkml-upload" in url_str:
            resp.json.return_value = {"zkmlReceiptToken": "mock-zkml-receipt-token-111"}
        elif "commit/create/params-upload" in url_str:
            data_fields = kwargs.get("data", {})
            files_arg = kwargs.get("files", {})
            sid = data_fields.get("sessionId")
            p_tuple = files_arg.get("params") if isinstance(files_arg, dict) else None
            if sid and p_tuple:
                fname, fbytes = p_tuple[0], p_tuple[1]
                art_url = f"https://flair.mock/artifacts/{sid}/{fname}"
                if not hasattr(self, "artifact_store"):
                    self.artifact_store = {}
                if not hasattr(self, "_session_uploads"):
                    self._session_uploads = {}
                self.artifact_store[art_url] = fbytes
                ext = "".join(Path(fname).suffixes) or ".bin"
                self._session_uploads[sid] = {"url": art_url, "ext": ext}
            resp.json.return_value = {
                "paramsReceiptToken": "mock-params-receipt-token-222",
                "paramsIpfsId": "QmMockParamsIpfsCid333"
            }
        elif "commit/create/finalize" in url_str:
            data = kwargs.get("json", {})
            commit_hash = f"commit-hash-{len(self.commits) + 1}"
            self.commits[commit_hash] = data
            self.branches["main"]["commits"].append(commit_hash)
            resp.json.return_value = {
                "data": {
                    "status": "APPROVED",
                    "commitHash": commit_hash
                }
            }
        elif "basemodel/upload" in url_str:
            self.base_model_cid = "QmNewBaseModelCid"
            self.base_model_url = "https://flair.mock/basemodel.pt"
            resp.json.return_value = {
                "data": {
                    "cid": self.base_model_cid,
                    "fileExtension": ".pt",
                    "url": self.base_model_url
                },
                "warning": "DEPRECATED: Direct base model upload via /basemodel/upload is deprecated and will be discontinued."
            }
        elif "branch/create" in url_str:
            json_body = kwargs.get("json", {})
            bname = json_body.get("name", "new-branch")
            branch_data = self.create_branch(self.repo_hash, bname)
            resp.json.return_value = {"data": branch_data}
        elif "api/user/keys" in url_str:
            resp.json.return_value = {"status": "SUCCESS"}
        else:
            resp.json.return_value = {"status": "SUCCESS"}
        return resp

    def handle_get(self, url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        url_str = str(url)

        if "api/user/keys" in url_str:
            resp.json.return_value = {"data": self.keys}
        elif "commit/status/sync" in url_str:
            resp.json.return_value = {
                "data": [{"commitHash": h, "status": "APPROVED"} for h in self.branches["main"]["commits"]]
            }
        elif "commit/latest" in url_str:
            latest = self.branches["main"]["commits"][-1] if self.branches["main"]["commits"] else None
            resp.json.return_value = {"data": {"commitHash": latest}}
        elif "basemodel/fetch_url" in url_str:
            if not self.base_model_url:
                err_resp = MagicMock()
                err_resp.status_code = 400
                err_resp.raise_for_status.side_effect = httpx.HTTPStatusError("No base model", request=None, response=err_resp)
                return err_resp
            resp.json.return_value = {"data": self.base_model_url, "fileExtension": ".pt"}
        elif "clone" in url_str:
            resp.json.return_value = {"data": self.clone_repository(self.repo_hash)}
        elif "/branch/name/" in url_str:
            bname = url_str.split("/branch/name/")[-1]
            resp.json.return_value = {"data": self.get_branch_by_name(self.repo_hash, bname)}
        elif "/branch" in url_str:
            resp.json.return_value = {"data": self.get_branches(self.repo_hash)}
        elif "/repo/hash/" in url_str:
            has_commits = bool(self.commits) or any(bool(b.get("commits")) for b in self.branches.values())
            resp.json.return_value = {
                "data": {
                    "hash": self.repo_hash,
                    "id": self.repo_id,
                    "name": self.repo_name,
                    "ownerAddress": self.owner_address,
                    "adminIds": list(self.admin_ids),
                    "baseModelHash": self.base_model_cid,
                    "hasCommits": has_commits,
                    "isEmpty": not has_commits,
                }
            }
        else:
            resp.json.return_value = {"data": {}}
        return resp


@pytest.fixture
def mock_backend():
    """Provides a configured MockFederatedBackend instance with client patches."""
    backend = MockFederatedBackend()
    mock_http_client = MagicMock()
    mock_http_client.__enter__.return_value = mock_http_client
    mock_http_client.post.side_effect = backend.handle_post
    mock_http_client.get.side_effect = backend.handle_get
    mock_http_client.delete.side_effect = backend.handle_delete

    def fake_download(url, target_path):
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"dummy_bytes")

    with patch("flair_cli.cli.push._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.cli.pull._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.api.utils._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.api.basemodel._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.api.repo._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.api.branch._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.api.commit._client_with_auth", return_value=mock_http_client), \
         patch("flair_cli.cli.clone._download_file", side_effect=fake_download), \
         patch("flair_cli.cli.branch._download_file", side_effect=fake_download):
        yield backend
