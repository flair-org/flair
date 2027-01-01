"""Lightweight, zero-Docker evaluator sandbox backends (ADR 0015).

Backends:
- ``bwrap`` (Linux, ``isolationLevel="strict"``): Bubblewrap with ``--unshare-net``,
  minimal ``--ro-bind`` allowlist, ``--clearenv``, ``--die-with-parent``, ``--new-session``,
  and an ephemeral writable ``/tmp`` scratch directory.
- ``sandbox-exec`` (macOS, ``isolationLevel="strict"``): Built-in Seatbelt profile with
  ``(deny network*)`` and read-only allowlist.
- ``wsl-bwrap`` (Windows + WSL2, ``isolationLevel="strict"``): Explicit opt-in (or auto only
  when WSL2 has both ``bwrap`` and ``python3``); runs inside WSL2's Linux Python environment.
- ``job`` (Windows, ``isolationLevel="partial"``): Zero-install Win32 Job Object via ``ctypes``
  providing process-tree kill-on-timeout/close and optional commit memory limit. Does NOT
  block network or filesystem reads.
- ``none`` (any OS, ``isolationLevel="none"``): Direct local subprocess (requires
  ``--allow-unsandboxed``).
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 300.0
MAX_CAPTURE_BYTES = 1024 * 1024  # 1 MiB per stream (stdout/stderr)
VALID_SANDBOX_MODES = ("auto", "bwrap", "sandbox-exec", "wsl-bwrap", "job", "none")

# Linux/Unix standard runtime paths mounted read-only inside bwrap (only if present).
_POSIX_SYSTEM_RO_DIRS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/ssl",
)


class SandboxUnavailableError(RuntimeError):
    """Raised when no requested/strict sandbox backend is available and unsandboxed mode is disallowed."""


@dataclass(frozen=True)
class SandboxPlan:
    backend: str  # "bwrap" | "sandbox-exec" | "wsl-bwrap" | "job" | "none"
    isolation_level: str  # "strict" | "partial" | "none"
    network_blocked: bool
    readonly_mounts: bool
    reason: str

    def to_metadata(
        self,
        *,
        timeout: float | None,
        max_memory_mb: int | None,
        max_cpu_seconds: int | None,
    ) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "isolationLevel": self.isolation_level,
            "networkBlocked": self.network_blocked,
            "readonlyMounts": self.readonly_mounts,
            "reason": self.reason,
            "limits": {
                "timeoutSeconds": timeout,
                "maxMemoryMb": max_memory_mb,
                "maxCpuSeconds": max_cpu_seconds,
                "maxOutputBytes": MAX_CAPTURE_BYTES,
            },
        }


def _install_hint(current_os: str | None = None) -> str:
    os_name = (current_os or sys.platform).lower()
    if os_name.startswith("linux"):
        return (
            "Install bubblewrap (zero Docker, ~100 KB): "
            "'sudo apt install bubblewrap' (Debian/Ubuntu), "
            "'sudo dnf install bubblewrap' (Fedora/RHEL), or 'sudo pacman -S bubblewrap' (Arch). "
            "Or pass '--allow-unsandboxed' to run without strict isolation."
        )
    if os_name == "darwin":
        return (
            "Built-in macOS 'sandbox-exec' was not found. "
            "Pass '--allow-unsandboxed' to run without strict isolation."
        )
    if os_name == "win32":
        return (
            "Windows has no built-in daemonless equivalent to 'bwrap'. "
            "Install WSL2 with 'bubblewrap' + 'python3' (and use '--sandbox wsl-bwrap'), "
            "or pass '--allow-unsandboxed' to run with partial Windows Job Object containment "
            "(process-tree kill/timeout/memory limit only — no network or filesystem isolation)."
        )
    return "Pass '--allow-unsandboxed' to run without strict OS sandbox isolation."


def _probe_wsl_bwrap() -> bool:
    """Return True if Windows WSL2 is installed and has both ``bwrap`` and ``python3``."""
    if sys.platform != "win32" or not shutil.which("wsl"):
        return False
    try:
        proc = subprocess.run(
            ["wsl", "--", "sh", "-c", "command -v bwrap >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def resolve_sandbox_plan(
    mode: str = "auto",
    *,
    allow_unsandboxed: bool = False,
    os_name: str | None = None,
    which_fn: Any = None,
    wsl_bwrap_available: bool | None = None,
) -> SandboxPlan:
    """Choose the sandbox backend and enforce fail-closed semantics."""
    normalized = (mode or "auto").strip().lower()
    if normalized not in VALID_SANDBOX_MODES:
        raise ValueError(f"Unsupported sandbox mode '{mode}'. Expected one of: {', '.join(VALID_SANDBOX_MODES)}")

    platform_name = (os_name or sys.platform).lower()
    which = which_fn or shutil.which

    if normalized == "none":
        if not allow_unsandboxed:
            raise SandboxUnavailableError(
                "Refusing to run evaluator unsandboxed ('--sandbox none'). "
                "Pass '--allow-unsandboxed' explicitly to continue."
            )
        return SandboxPlan(
            backend="none",
            isolation_level="none",
            network_blocked=False,
            readonly_mounts=False,
            reason="explicit --sandbox none with --allow-unsandboxed",
        )

    if normalized == "job":
        if platform_name != "win32":
            raise SandboxUnavailableError("Sandbox backend 'job' (Win32 Job Object) is only available on Windows.")
        if not allow_unsandboxed:
            raise SandboxUnavailableError(
                "Windows Job Object ('--sandbox job') provides PARTIAL containment only "
                "(no network or filesystem isolation). Pass '--allow-unsandboxed' explicitly to continue."
            )
        return SandboxPlan(
            backend="job",
            isolation_level="partial",
            network_blocked=False,
            readonly_mounts=False,
            reason="Win32 Job Object (process-tree/timeout/memory limit only; no network/FS isolation)",
        )

    if normalized == "bwrap":
        if not which("bwrap"):
            raise SandboxUnavailableError(f"Bubblewrap ('bwrap') not found. {_install_hint(platform_name)}")
        return SandboxPlan(
            backend="bwrap",
            isolation_level="strict",
            network_blocked=True,
            readonly_mounts=True,
            reason="bubblewrap (--unshare-net, read-only allowlist, --clearenv)",
        )

    if normalized == "sandbox-exec":
        if not which("sandbox-exec"):
            raise SandboxUnavailableError(f"macOS 'sandbox-exec' not found. {_install_hint(platform_name)}")
        return SandboxPlan(
            backend="sandbox-exec",
            isolation_level="strict",
            network_blocked=True,
            readonly_mounts=True,
            reason="macOS Seatbelt sandbox-exec ((deny network*), read-only allowlist)",
        )

    if normalized == "wsl-bwrap":
        has_wsl_bwrap = _probe_wsl_bwrap() if wsl_bwrap_available is None else wsl_bwrap_available
        if not has_wsl_bwrap:
            raise SandboxUnavailableError(
                f"WSL2 with 'bwrap' and 'python3' was not found. {_install_hint(platform_name)}"
            )
        return SandboxPlan(
            backend="wsl-bwrap",
            isolation_level="strict",
            network_blocked=True,
            readonly_mounts=True,
            reason="WSL2 bubblewrap (--unshare-net, read-only allowlist, --clearenv)",
        )

    # auto mode: pick strongest native backend for the current OS.
    if platform_name.startswith("linux"):
        if which("bwrap"):
            return SandboxPlan(
                backend="bwrap",
                isolation_level="strict",
                network_blocked=True,
                readonly_mounts=True,
                reason="bubblewrap (--unshare-net, read-only allowlist, --clearenv)",
            )
        if allow_unsandboxed:
            return SandboxPlan(
                backend="none",
                isolation_level="none",
                network_blocked=False,
                readonly_mounts=False,
                reason="bwrap unavailable; allowed unsandboxed via --allow-unsandboxed",
            )
        raise SandboxUnavailableError(f"Strict sandbox 'bwrap' is not available. {_install_hint(platform_name)}")

    if platform_name == "darwin":
        if which("sandbox-exec"):
            return SandboxPlan(
                backend="sandbox-exec",
                isolation_level="strict",
                network_blocked=True,
                readonly_mounts=True,
                reason="macOS Seatbelt sandbox-exec ((deny network*), read-only allowlist)",
            )
        if allow_unsandboxed:
            return SandboxPlan(
                backend="none",
                isolation_level="none",
                network_blocked=False,
                readonly_mounts=False,
                reason="sandbox-exec unavailable; allowed unsandboxed via --allow-unsandboxed",
            )
        raise SandboxUnavailableError(f"Strict sandbox 'sandbox-exec' is not available. {_install_hint(platform_name)}")

    if platform_name == "win32":
        # Note: Do NOT silently auto-jump into WSL2 bwrap because the user's torch/numpy venv
        # lives on Windows and cannot execute inside WSL2 Linux namespaces; WSL2 bwrap is opt-in
        # via --sandbox wsl-bwrap. Fail closed unless --allow-unsandboxed is given.
        if allow_unsandboxed:
            return SandboxPlan(
                backend="job",
                isolation_level="partial",
                network_blocked=False,
                readonly_mounts=False,
                reason="Win32 Job Object (partial containment only; no network/FS isolation; use --sandbox wsl-bwrap for strict WSL2 isolation)",
            )
        raise SandboxUnavailableError(f"No native strict sandbox is available on Windows. {_install_hint(platform_name)}")

    if allow_unsandboxed:
        return SandboxPlan(
            backend="none",
            isolation_level="none",
            network_blocked=False,
            readonly_mounts=False,
            reason=f"unsupported OS '{platform_name}'; allowed unsandboxed via --allow-unsandboxed",
        )
    raise SandboxUnavailableError(f"No strict sandbox available for platform '{platform_name}'. {_install_hint(platform_name)}")


def _collect_python_ro_roots() -> list[str]:
    """Collect unique read-only Python runtime roots needed to import installed packages (e.g. torch)."""
    candidates = [sys.prefix, sys.base_prefix, sys.exec_prefix]
    exe_dir = str(Path(sys.executable).resolve().parent)
    candidates.append(exe_dir)

    roots: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if not raw:
            continue
        resolved = str(Path(raw).resolve())
        # Never bind root filesystem, home dir, or repo dirs accidentally.
        if resolved in ("/", "") or resolved in seen:
            continue
        if Path(resolved).exists():
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _quote_seatbelt_path(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def build_bwrap_command(
    *,
    bwrap_bin: str,
    python_exe: str,
    bootstrap_code: str,
    script_path: Path,
    model_path: Path,
    dataset_path: Path,
    seed: int,
    scratch_dir: Path,
    python_ro_roots: list[str] | None = None,
    system_ro_dirs: list[str] | None = None,
    max_memory_mb: int | None = None,
    max_cpu_seconds: int | None = None,
) -> list[str]:
    """Build a strict, daemonless ``bwrap`` argv list with minimal read-only allowlist."""
    script_res = str(script_path.resolve())
    model_res = str(model_path.resolve())
    dataset_res = str(dataset_path.resolve())
    scratch_res = str(scratch_dir.resolve())

    cmd: list[str] = [
        bwrap_bin,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--unshare-net",
        "--clearenv",
        "--setenv", "HOME", "/tmp",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "TEMP", "/tmp",
        "--setenv", "TMP", "/tmp",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "PYTHONNOUSERSITE", "1",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "OMP_NUM_THREADS", "1",
        "--setenv", "OPENBLAS_NUM_THREADS", "1",
        "--setenv", "MKL_NUM_THREADS", "1",
        "--setenv", "FLAIR_SANDBOX_MAX_MEMORY_MB", str(max_memory_mb or 0),
        "--setenv", "FLAIR_SANDBOX_MAX_CPU_SECONDS", str(max_cpu_seconds or 0),
        "--proc", "/proc",
        "--dev", "/dev",
        "--bind", scratch_res, "/tmp",
        "--chdir", "/tmp",
    ]

    sys_dirs = system_ro_dirs if system_ro_dirs is not None else [d for d in _POSIX_SYSTEM_RO_DIRS if Path(d).exists()]
    mounted: set[str] = set()
    for path_str in sys_dirs:
        if path_str not in mounted:
            cmd.extend(["--ro-bind", path_str, path_str])
            mounted.add(path_str)

    py_roots = python_ro_roots if python_ro_roots is not None else _collect_python_ro_roots()
    for root in py_roots:
        # Avoid redundant binds if already strictly inside a mounted system dir (e.g. /usr/bin)
        if any(root == m or root.startswith(m.rstrip("/") + "/") for m in mounted):
            continue
        cmd.extend(["--ro-bind", root, root])
        mounted.add(root)

    # Mount only the three explicit evaluator inputs read-only at fixed paths inside /sandbox.
    ext = model_path.suffix or ".pt"
    in_script = "/sandbox/evaluator.py"
    in_model = f"/sandbox/model{ext}"
    in_dataset = f"/sandbox/dataset/{dataset_path.name}" if dataset_path.is_file() else "/sandbox/dataset"

    cmd.extend([
        "--dir", "/sandbox",
        "--ro-bind", script_res, in_script,
        "--ro-bind", model_res, in_model,
        "--ro-bind", dataset_res, in_dataset,
    ])

    cmd.extend([
        python_exe,
        "-S" if False else "-B",
        "-c",
        bootstrap_code,
        in_script,
        in_model,
        in_dataset,
        str(seed),
    ])
    return cmd


def build_seatbelt_profile(
    *,
    script_path: Path,
    model_path: Path,
    dataset_path: Path,
    scratch_dir: Path,
    python_ro_roots: list[str] | None = None,
) -> str:
    """Build a macOS Seatbelt (``sandbox-exec``) SBPL profile blocking network and writes outside scratch."""
    py_roots = python_ro_roots if python_ro_roots is not None else _collect_python_ro_roots()
    read_subpaths = [
        "/usr",
        "/bin",
        "/sbin",
        "/System",
        "/Library",
        "/dev",
        "/private/etc",
        *py_roots,
        str(dataset_path.resolve()),
    ]
    read_literals = [
        str(script_path.resolve()),
        str(model_path.resolve()),
    ]

    lines = [
        "(version 1)",
        "(deny default)",
        "(deny network*)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
    ]
    for p in read_subpaths:
        lines.append(f'(allow file-read* (subpath "{_quote_seatbelt_path(p)}"))')
    for p in read_literals:
        lines.append(f'(allow file-read* (literal "{_quote_seatbelt_path(p)}"))')

    scratch_q = _quote_seatbelt_path(str(scratch_dir.resolve()))
    lines.append(f'(allow file-read* file-write* (subpath "{scratch_q}"))')
    lines.append('(allow file-write* (literal "/dev/null"))')
    return "\n".join(lines) + "\n"


def to_wsl_path(win_path: Path) -> str:
    """Convert a Windows path like ``C:\\Users\\a\\b`` to ``/mnt/c/Users/a/b``."""
    raw = str(win_path.resolve())
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"
    return raw.replace("\\", "/")


def _read_stream_capped(stream: Any, chunks: list[bytes], limit: int) -> None:
    total = 0
    try:
        while True:
            buf = stream.read(8192)
            if not buf:
                break
            if total < limit:
                remaining = limit - total
                chunks.append(buf[:remaining])
            total += len(buf)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _run_popen_capped(
    cmd: list[str],
    *,
    env: dict[str, str] | None,
    cwd: str | None,
    timeout: float | None,
    max_memory_mb: int | None = None,
    use_windows_job: bool = False,
) -> tuple[int, str, str]:
    """Run ``cmd`` with capped stdout/stderr buffers, timeout, and optional Win32 Job Object."""
    creationflags = 0
    job_handle = None

    if use_windows_job and sys.platform == "win32":
        job_handle = _create_windows_job(max_memory_mb=max_memory_mb)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        creationflags=creationflags,
    )

    if job_handle is not None:
        _assign_process_to_windows_job(job_handle, proc)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    t_out = threading.Thread(target=_read_stream_capped, args=(proc.stdout, out_chunks, MAX_CAPTURE_BYTES), daemon=True)
    t_err = threading.Thread(target=_read_stream_capped, args=(proc.stderr, err_chunks, MAX_CAPTURE_BYTES), daemon=True)
    t_out.start()
    t_err.start()

    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if job_handle is not None:
            _terminate_windows_job(job_handle)
        else:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        raise RuntimeError(f"Evaluator timed out after {timeout}s.") from exc
    finally:
        if job_handle is not None:
            _close_windows_job(job_handle)

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    return returncode, stdout, stderr


# ---------------------------------------------------------------------------
# Minimal Win32 Job Object helpers (stdlib ctypes only, zero dependencies)
# ---------------------------------------------------------------------------

def _create_windows_job(*, max_memory_mb: int | None = None) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
        JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
        JobObjectExtendedLimitInformation = 9

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if max_memory_mb and max_memory_mb > 0:
            byte_limit = int(max_memory_mb) * 1024 * 1024
            flags |= JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = byte_limit
            info.JobMemoryLimit = byte_limit
        info.BasicLimitInformation.LimitFlags = flags

        ok = kernel32.SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:
        return None


def _assign_process_to_windows_job(job_handle: int, proc: subprocess.Popen) -> None:
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        proc_handle = int(proc._handle)  # type: ignore[attr-defined]
        kernel32.AssignProcessToJobObject(job_handle, proc_handle)
    except Exception:
        pass


def _terminate_windows_job(job_handle: int) -> None:
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject(job_handle, 1)
    except Exception:
        pass


def _close_windows_job(job_handle: int) -> None:
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle(job_handle)
    except Exception:
        pass


def run_python_in_sandbox(
    *,
    plan: SandboxPlan,
    bootstrap_code: str,
    script_path: Path,
    model_path: Path,
    dataset_path: Path,
    seed: int,
    timeout: float | None = DEFAULT_TIMEOUT_SECONDS,
    max_memory_mb: int | None = None,
    max_cpu_seconds: int | None = None,
) -> tuple[int, str, str, float]:
    """Execute evaluator bootstrap inside the selected ``SandboxPlan``.

    Returns ``(returncode, stdout, stderr, duration_seconds)``.
    """
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="flair_eval_scratch_") as scratch:
        scratch_dir = Path(scratch)

        if plan.backend == "bwrap":
            bwrap_bin = shutil.which("bwrap")
            if not bwrap_bin:
                raise SandboxUnavailableError(f"Bubblewrap ('bwrap') not found. {_install_hint()}")
            cmd = build_bwrap_command(
                bwrap_bin=bwrap_bin,
                python_exe=sys.executable,
                bootstrap_code=bootstrap_code,
                script_path=script_path,
                model_path=model_path,
                dataset_path=dataset_path,
                seed=seed,
                scratch_dir=scratch_dir,
                max_memory_mb=max_memory_mb,
                max_cpu_seconds=max_cpu_seconds,
            )
            rc, out, err = _run_popen_capped(cmd, env={}, cwd=None, timeout=timeout)

        elif plan.backend == "wsl-bwrap":
            in_script = "/sandbox/evaluator.py"
            ext = model_path.suffix or ".pt"
            in_model = f"/sandbox/model{ext}"
            in_dataset = f"/sandbox/dataset/{dataset_path.name}" if dataset_path.is_file() else "/sandbox/dataset"
            wsl_cmd = [
                "wsl", "--", "bwrap",
                "--die-with-parent",
                "--new-session",
                "--unshare-all",
                "--unshare-net",
                "--clearenv",
                "--setenv", "HOME", "/tmp",
                "--setenv", "TMPDIR", "/tmp",
                "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
                "--setenv", "PYTHONNOUSERSITE", "1",
                "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "FLAIR_SANDBOX_MAX_MEMORY_MB", str(max_memory_mb or 0),
                "--setenv", "FLAIR_SANDBOX_MAX_CPU_SECONDS", str(max_cpu_seconds or 0),
                "--proc", "/proc",
                "--dev", "/dev",
                "--bind", to_wsl_path(scratch_dir), "/tmp",
                "--chdir", "/tmp",
                "--ro-bind", "/usr", "/usr",
                "--ro-bind", "/bin", "/bin",
                "--ro-bind", "/lib", "/lib",
                "--dir", "/sandbox",
                "--ro-bind", to_wsl_path(script_path), in_script,
                "--ro-bind", to_wsl_path(model_path), in_model,
                "--ro-bind", to_wsl_path(dataset_path), in_dataset,
                "python3", "-B", "-c", bootstrap_code, in_script, in_model, in_dataset, str(seed),
            ]
            rc, out, err = _run_popen_capped(wsl_cmd, env=None, cwd=None, timeout=timeout)

        elif plan.backend == "sandbox-exec":
            sb_bin = shutil.which("sandbox-exec")
            if not sb_bin:
                raise SandboxUnavailableError(f"macOS 'sandbox-exec' not found. {_install_hint()}")
            profile = build_seatbelt_profile(
                script_path=script_path,
                model_path=model_path,
                dataset_path=dataset_path,
                scratch_dir=scratch_dir,
            )
            clean_env = {
                "HOME": str(scratch_dir),
                "TMPDIR": str(scratch_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "PATH": "/usr/bin:/bin",
                "FLAIR_SANDBOX_MAX_MEMORY_MB": str(max_memory_mb or 0),
                "FLAIR_SANDBOX_MAX_CPU_SECONDS": str(max_cpu_seconds or 0),
            }
            cmd = [
                sb_bin,
                "-p", profile,
                sys.executable,
                "-B",
                "-c", bootstrap_code,
                str(script_path.resolve()),
                str(model_path.resolve()),
                str(dataset_path.resolve()),
                str(seed),
            ]
            rc, out, err = _run_popen_capped(cmd, env=clean_env, cwd=str(scratch_dir), timeout=timeout)

        elif plan.backend == "job":
            minimal_env = {
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
                "TEMP": str(scratch_dir),
                "TMP": str(scratch_dir),
                "USERPROFILE": str(scratch_dir),
                "HOME": str(scratch_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "PATH": os.environ.get("PATH", ""),
                "FLAIR_SANDBOX_MAX_MEMORY_MB": str(max_memory_mb or 0),
                "FLAIR_SANDBOX_MAX_CPU_SECONDS": str(max_cpu_seconds or 0),
            }
            cmd = [
                sys.executable,
                "-B",
                "-c", bootstrap_code,
                str(script_path.resolve()),
                str(model_path.resolve()),
                str(dataset_path.resolve()),
                str(seed),
            ]
            rc, out, err = _run_popen_capped(
                cmd,
                env=minimal_env,
                cwd=str(scratch_dir),
                timeout=timeout,
                max_memory_mb=max_memory_mb,
                use_windows_job=True,
            )

        else:  # "none"
            minimal_env = {
                "HOME": str(scratch_dir),
                "TMPDIR": str(scratch_dir),
                "TEMP": str(scratch_dir),
                "TMP": str(scratch_dir),
                "PATH": os.environ.get("PATH", ""),
                "PYTHONDONTWRITEBYTECODE": "1",
                "FLAIR_SANDBOX_MAX_MEMORY_MB": str(max_memory_mb or 0),
                "FLAIR_SANDBOX_MAX_CPU_SECONDS": str(max_cpu_seconds or 0),
            }
            cmd = [
                sys.executable,
                "-B",
                "-c", bootstrap_code,
                str(script_path.resolve()),
                str(model_path.resolve()),
                str(dataset_path.resolve()),
                str(seed),
            ]
            rc, out, err = _run_popen_capped(
                cmd,
                env=minimal_env,
                cwd=str(scratch_dir),
                timeout=timeout,
            )

    duration = time.monotonic() - start
    return rc, out, err, duration
