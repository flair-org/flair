# ADR 0015: Lightweight Zero-Docker Evaluator Sandbox (`bwrap`, `sandbox-exec`, Windows Job Object)

## Status
Accepted (supersedes Decision 5's "unsandboxed-only evaluators" clause in [ADR 0014](./0014-immutable-chain-hash-local-signatures-and-signed-sidecars.md))

## Context
ADR 0014 omitted evaluator sandboxing in v1 to avoid requiring Docker or heavy container runtimes. However, running third-party `evaluate(model_path, dataset_path, seed)` scripts directly on the host exposes user credentials (`~/.ssh`, `~/.flair/session.json`), the local filesystem, and the network. Flair's core constraint remains **zero Docker and minimal weight**.

## Decisions

1. **Zero-Docker OS-Native Sandbox Backends (Stdlib Only)**:
   - **Linux (`bwrap`)**: Bubblewrap (~100 KB binary, no daemon, unprivileged namespaces) with `--unshare-net`, `--clearenv`, `--die-with-parent`, `--new-session`, minimal `--ro-bind` allowlist (temp model, dataset, evaluator script, Python executable/runtime/site-packages, system shared libs), and an ephemeral scratch dir mounted as `/tmp`. Leaves `~/.ssh`, `~/.flair`, and the user's home directory inaccessible.
   - **macOS (`sandbox-exec`)**: Built-in Seatbelt profile (zero install) with `(deny network*)`, read-only input/runtime allowlist, and writes restricted to an ephemeral scratch dir. *(Note: Apple marks `sandbox-exec` deprecated in manpages, though it remains built-in on macOS.)*
   - **Windows (`wsl-bwrap` when usable, else `job`)**: Windows has no built-in daemonless equivalent to `bwrap`. When WSL2 has both `bwrap` and `python3` available, `wsl-bwrap` can be used for strict isolation (note: it runs WSL2's Linux Python environment, not the host Windows `.venv`). Otherwise, a zero-install Win32 Job Object via `ctypes` (`job`) provides process-tree kill-on-timeout/close and optional commit memory limits — honestly labeled `isolationLevel: "partial"` because Job Objects do **not** isolate network or filesystem reads.

2. **Fail Closed by Default**:
   - All four evaluator execution paths (`flair eval run`, `flair eval verify --rerun`, `flair bisect run`, `flair audit --reproduce`) default to `--sandbox auto` and **refuse to run** (exit code `2`) if no `strict` backend (`bwrap` / `sandbox-exec`) is available, printing an install hint unless `--allow-unsandboxed` is passed.
   - Direct unsandboxed execution (`none`) and Windows Job Object execution (`partial`) are never silently masqueraded as strict isolation.

3. **Always Offline Inside Strict Sandboxes**:
   - Strict sandboxes always disable network access with no `--allow-network` escape hatch in v1.

4. **ML-Friendly Resource Limits**:
   - Defaults: `300s` wall-clock timeout and `1 MiB` stdout/stderr capture cap (prevents print-spam OOM).
   - `--max-cpu-seconds` (`RLIMIT_CPU` on POSIX) and `--max-memory-mb` (real commit limit via Windows Job Object; opt-in `RLIMIT_AS` on POSIX) are opt-in so `import torch` virtual address reservations never crash by default.

5. **Signed Provenance & Policy Gate**:
   - Every **Evaluation Record** hashes and signs a `sandbox` block (`backend`, `isolationLevel`, `networkBlocked`, `readonlyMounts`, `limits`).
   - `.flair/policy.yaml` gains optional `require_sandbox: false` (default). `flair audit` dynamically checks actual `isolationLevel` (emitting `WARN` on non-strict runs, `FAIL` if `require_sandbox: true`) and updates `limitations.md` accordingly. `flair push` enforces `require_sandbox: true` when set.

## Considered Options
- **Docker / Podman containers**: Rejected due to multi-hundred-MB install, daemon requirement, and poor fit for Flair's lightweight offline-first design.
- **Python-only monkeypatching (`socket`, `open`)**: Rejected because in-process Python hooks are trivially bypassed via `ctypes`, C extensions, or subprocesses and create false security.
- **Low default `RLIMIT_AS` on Linux**: Rejected because PyTorch/OpenMP reserves gigabytes of virtual address space even for tiny tensors, causing false crashes on `import torch`.

## Consequences
- Linux and macOS users gain genuine daemonless network + filesystem isolation with zero Docker overhead.
- Windows users without WSL2+`bwrap` must pass `--allow-unsandboxed` explicitly (getting Job Object containment labeled `partial`), and Audit Packs honestly surface non-strict runs.
- Existing automated tests executing `flair eval` / `flair bisect` on Windows must pass `--allow-unsandboxed`.
