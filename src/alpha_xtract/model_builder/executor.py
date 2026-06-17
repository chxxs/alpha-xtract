"""Sandboxed notebook executor.

Wraps `jupyter nbconvert --to notebook --execute --inplace` in a bubblewrap
sandbox with a narrow filesystem view: only system libraries, the venv, and
the analysis folder are visible — the project root, `$HOME`, `.env`, and
all other user directories are hidden. Network is intentionally on so the
notebook can fetch market data, but nothing outside the whitelisted binds
is readable.

`executor: sandbox-exec` selects a lighter, install-free **macOS** backend
(Apple Seatbelt) for non-Linux dev. It reaches the same goal by the inverse
idiom — a deny-default SBPL profile that grants reads only to the system
runtime, the venv, and the analysis folder, so secrets are unreadable by
omission — and defaults network OFF (no egress ⇒ nothing to exfiltrate). The
default backend remains `bwrap`; `docker`/`nsjail` are still reserved.

Memory is capped out-of-band by `modeling.memory_limit_mb`: bwrap cannot
limit RAM itself, so the whole sandbox is wrapped in a `systemd-run` cgroup
scope (`MemoryMax`). Enforcement is best-effort — if no usable systemd scope
exists the notebook runs uncapped with a logged warning. A runaway notebook
is a DoS, not a secrets-exfiltration risk, so a missing memory cap never
hard-skips the modeling stage (unlike a missing filesystem sandbox).

The executor never raises on notebook errors — it returns an
`ExecutionResult` so the builder can decide whether to retry, accept, or
surface a partial workbook + log. It DOES return a failed result (instead
of silently running unsandboxed) when `modeling.require_sandbox` is on and
the sandbox binary is missing: silent fallback to host-level privileges
would let a prompt-injected notebook exfiltrate secrets from the real FS.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from alpha_xtract.config import ModelingConfig
from alpha_xtract.utils.dates import iso_utc

log = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    ok: bool
    stdout: str
    stderr: str
    timed_out: bool = False
    returncode: int | None = None
    # Run metadata (timestamp, sandbox backend, network, duration, ...) prepended
    # to model.log so a build leaves an at-a-glance record of how it ran.
    header: str = ""
    # The executed notebook's cell outputs (prints, results, tracebacks).
    # `nbconvert --execute` writes these into the .ipynb, not the process stdout,
    # so without this they reach neither model.log nor the reviewer.
    cell_outputs: str = ""

    @property
    def log_text(self) -> str:
        parts: list[str] = []
        if self.header:
            parts.append(self.header)
        if self.stdout:
            parts.append("=== stdout ===\n" + self.stdout)
        if self.cell_outputs:
            parts.append("=== notebook cell outputs ===\n" + self.cell_outputs)
        if self.stderr:
            parts.append("=== stderr ===\n" + self.stderr)
        if self.timed_out:
            parts.append("=== exec ===\nTIMED OUT")
        if self.returncode is not None:
            parts.append(f"=== exec ===\nreturncode: {self.returncode}")
        return "\n\n".join(parts) if parts else "(no output)"


class SandboxUnavailable(RuntimeError):
    """Raised when the configured sandbox binary is missing and strict mode is on."""


class Executor:
    def __init__(self, cfg: ModelingConfig):
        self.cfg = cfg
        # Probed once on first use, then cached (None = no usable scope).
        self._mem_runner: list[str] | None = None
        self._mem_runner_probed: bool = False

    # ---------- public -------------------------------------------------------

    def execute(self, notebook_path: Path, analysis_dir: Path) -> ExecutionResult:
        """Run the notebook in place. Returns ExecutionResult.ok on success.

        If the sandbox is required but unavailable, returns a failed result
        with a clear error in stderr — callers (the builder) surface this as
        a build failure and skip to the reviewer / next post.
        """
        try:
            cmd = self._build_command(notebook_path, analysis_dir)
        except SandboxUnavailable as e:
            return ExecutionResult(
                ok=False, stdout="", stderr=f"sandbox unavailable: {e}"
            )
        log.info("Executing notebook: %s", " ".join(cmd))
        # The bwrap backend inherits the parent env (it rewrites HOME via
        # --setenv). The Seatbelt backend cannot rewrite env via the profile and
        # denies the real $HOME, so it needs a minimal env with HOME pointed at a
        # throwaway temp dir; the minimal env also keeps inherited secrets out of
        # the notebook process.
        env, tmp_home = self._subprocess_env()
        t0 = time.monotonic()
        try:
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(analysis_dir),
                    capture_output=True,
                    text=True,
                    timeout=self.cfg.execution_timeout_s,
                    check=False,
                    env=env,
                )
            except subprocess.TimeoutExpired as e:
                return ExecutionResult(
                    ok=False,
                    stdout=(e.stdout or b"").decode("utf-8", errors="replace")
                    if isinstance(e.stdout, (bytes, bytearray))
                    else (e.stdout or ""),
                    stderr=(e.stderr or b"").decode("utf-8", errors="replace")
                    if isinstance(e.stderr, (bytes, bytearray))
                    else (e.stderr or ""),
                    timed_out=True,
                    header=self._exec_header(notebook_path, time.monotonic() - t0),
                )
            except OSError as e:
                # The command itself failed to launch — e.g. modeling.python_path
                # names a missing interpreter on an unsandboxed run. (A sandboxed
                # run surfaces the same misconfig as a bwrap bind failure with a
                # nonzero returncode.) Same soft failure as any execution error.
                return ExecutionResult(
                    ok=False,
                    stdout="",
                    stderr=f"failed to launch notebook process: {e}",
                    header=self._exec_header(notebook_path, time.monotonic() - t0),
                )
            return ExecutionResult(
                ok=proc.returncode == 0,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                returncode=proc.returncode,
                header=self._exec_header(notebook_path, time.monotonic() - t0),
                cell_outputs=_extract_cell_outputs(notebook_path),
            )
        finally:
            if tmp_home is not None:
                shutil.rmtree(tmp_home, ignore_errors=True)

    def _exec_header(self, notebook_path: Path, duration_s: float) -> str:
        """Build the run-metadata header prepended to model.log.

        Records how the notebook ran — sandbox backend, network posture, the
        interpreter, and wall-clock — so a `returncode: 0` is no longer the
        only signal in the log.
        """
        # The configured backend is authoritative: scanning the command would
        # mis-read it as the outer `systemd-run` wrapper (the memory cgroup),
        # not the bwrap/sandbox-exec it wraps.
        backend = self.cfg.executor
        lines = [
            "=== run ===",
            f"timestamp:  {iso_utc()}",
            f"notebook:   {notebook_path.name}",
            f"sandbox:    {backend}",
            f"network:    {'on' if self._network_enabled() else 'off'}",
            f"python:     {self._python_path()}",
            f"timeout_s:  {self.cfg.execution_timeout_s}",
            f"duration_s: {duration_s:.1f}",
        ]
        return "\n".join(lines)

    # ---------- command build ------------------------------------------------

    def _build_command(self, notebook_path: Path, analysis_dir: Path) -> list[str]:
        """Assemble `[sandbox prefix...] python -m jupyter nbconvert ...`.

        Raises `SandboxUnavailable` when the binary is missing and
        `require_sandbox` is True.
        """
        python = self._python_path()
        inner = [
            str(python),
            "-m",
            "jupyter",
            "nbconvert",
            "--to",
            "notebook",
            "--execute",
            "--inplace",
            str(notebook_path),
        ]
        network = self._network_enabled()
        if self.cfg.executor == "bwrap":
            sandbox = self._sandbox_prefix(
                analysis_dir, python=python, network_access=network
            )
        elif self.cfg.executor == "sandbox-exec":
            sandbox = self._sandbox_exec_prefix(
                analysis_dir, python=python, network_access=network
            )
        else:  # docker / nsjail — reserved, not implemented
            raise SandboxUnavailable(
                f"modeling.executor={self.cfg.executor!r} is not implemented yet; "
                "use 'bwrap' (Linux) or 'sandbox-exec' (macOS)."
            )
        # The memory cgroup wraps OUTSIDE the sandbox so it contains the sandbox
        # and every child (the python kernel). Order: systemd-run -> sandbox ->
        # python. systemd-run is Linux-only; on macOS it resolves to [].
        memory = self._memory_prefix()
        return [*memory, *sandbox, *inner]

    def _network_enabled(self) -> bool:
        """Resolve the effective network policy for the active backend.

        `network_access=None` (the default) means "use the backend default":
        bwrap keeps network on (notebooks fetch market data), the lighter
        sandbox-exec backend defaults OFF (no egress ⇒ a prompt-injected
        notebook can't exfiltrate what it reads). An explicit True/False wins.
        """
        if self.cfg.network_access is not None:
            return self.cfg.network_access
        return self.cfg.executor != "sandbox-exec"

    def _subprocess_env(self) -> tuple[dict[str, str] | None, Path | None]:
        """Env for the notebook process, plus an optional temp dir to clean up.

        Returns `(None, None)` for bwrap — it inherits the parent env and sets
        HOME itself. For sandbox-exec it returns a minimal env (no inherited
        secrets) with HOME pointed at a throwaway temp dir, since the Seatbelt
        profile denies the real $HOME but libraries still write dotfiles.
        """
        if self.cfg.executor != "sandbox-exec":
            return None, None
        tmp_home = Path(tempfile.mkdtemp(prefix="axtract-sbx-"))
        env = {
            "HOME": str(tmp_home),
            "TMPDIR": str(tmp_home),
            "JUPYTER_RUNTIME_DIR": str(tmp_home / "jupyter-runtime"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        }
        # Preserve TLS trust config if the host set it, so https fetches work.
        for passthrough in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            val = os.environ.get(passthrough)
            if val:
                env[passthrough] = val
        return env, tmp_home

    def _python_path(self) -> Path:
        """Configured notebook-execution interpreter path.

        `load_config` already resolves python_path against the project root,
        so the cwd fallback below only applies to a directly-constructed
        ModelingConfig (tests).
        """
        python = Path(self.cfg.python_path).expanduser()
        if not python.is_absolute():
            python = Path.cwd() / python
        # Keep venv symlinks intact. Executing ".venv/bin/python" is what makes
        # Python discover pyvenv.cfg and load packages from that environment.
        return python.absolute()

    def _sandbox_prefix(
        self,
        analysis_dir: Path,
        *,
        python: Path | None = None,
        network_access: bool = True,
    ) -> list[str]:
        binary = (self.cfg.sandbox_binary or "").strip()
        if not binary:
            # Explicit opt-out — operator cleared the binary; trust them.
            return []
        resolved = shutil.which(binary)
        if resolved is None:
            msg = (
                f"Sandbox binary {binary!r} not found on PATH. Install it "
                "(e.g. `sudo apt install bubblewrap`), clear "
                "modeling.sandbox_binary, or set modeling.require_sandbox=false."
            )
            if self.cfg.require_sandbox:
                raise SandboxUnavailable(msg)
            log.warning("%s Running notebook unsandboxed.", msg)
            return []
        return _bwrap_prefix(
            resolved,
            analysis_dir,
            self.cfg.sandbox_extra_args,
            python_path=python or self._python_path(),
            network_access=network_access,
        )

    def _sandbox_exec_prefix(
        self,
        analysis_dir: Path,
        *,
        python: Path | None = None,
        network_access: bool = False,
    ) -> list[str]:
        """Apple Seatbelt (`sandbox-exec`) prefix for the macOS backend.

        Mirrors `_sandbox_prefix`'s availability contract: a blank binary is an
        opt-out; a non-macOS host or a missing binary is a hard failure under
        require_sandbox, else a warned unsandboxed run.
        """
        binary = (self.cfg.sandbox_exec_binary or "").strip()
        if not binary:
            # Explicit opt-out — operator cleared the binary; trust them.
            return []
        if platform.system() != "Darwin":
            msg = (
                "modeling.executor='sandbox-exec' is macOS-only (Apple "
                "Seatbelt); use 'bwrap' on Linux, or set "
                "modeling.require_sandbox=false to run unsandboxed."
            )
            if self.cfg.require_sandbox:
                raise SandboxUnavailable(msg)
            log.warning("%s Running notebook unsandboxed.", msg)
            return []
        resolved = shutil.which(binary)
        if resolved is None:
            msg = (
                f"Sandbox binary {binary!r} not found on PATH (expected the "
                "system sandbox-exec). Clear modeling.sandbox_exec_binary or set "
                "modeling.require_sandbox=false."
            )
            if self.cfg.require_sandbox:
                raise SandboxUnavailable(msg)
            log.warning("%s Running notebook unsandboxed.", msg)
            return []
        profile = _seatbelt_profile(
            analysis_dir,
            python or self._python_path(),
            network_access=network_access,
        )
        return [resolved, "-p", profile, *self.cfg.sandbox_extra_args]

    # ---------- memory limit -------------------------------------------------

    def _memory_prefix(self) -> list[str]:
        """systemd-run cgroup prefix that caps the notebook's RAM, or `[]`.

        Empty when the limit is disabled (`<= 0`) or no usable systemd-run
        scope exists. bwrap cannot limit memory itself, so a cgroup
        (`MemoryMax`) is the only way to actually bound RSS — `RLIMIT_AS` would
        over-count numpy/BLAS virtual address space and spuriously kill healthy
        runs at this size.
        """
        mb = self.cfg.memory_limit_mb
        if mb <= 0:
            return []
        base = self._resolve_memory_runner()
        if base is None:
            return []
        return [
            *base,
            "--property", f"MemoryMax={mb}M",
            # No swap escape hatch — make MemoryMax a hard RAM ceiling.
            "--property", "MemorySwapMax=0",
            "--",
        ]

    def _resolve_memory_runner(self) -> list[str] | None:
        """Find a working `systemd-run` scope form once, then cache it.

        Tries a `--user` scope first for non-root users, and a system scope
        first for root. Each candidate is probed with `/bin/true` so we only
        ever emit a form the host actually accepts. `--no-ask-password` keeps
        both the probe and the real execution non-interactive. Caches the
        result (including `None`) so retries don't re-probe.
        """
        if self._mem_runner_probed:
            return self._mem_runner
        self._mem_runner_probed = True
        runner = shutil.which("systemd-run")
        if runner is None:
            log.warning(
                "memory_limit_mb=%d set but systemd-run is not on PATH; the "
                "notebook will run WITHOUT a memory cap.",
                self.cfg.memory_limit_mb,
            )
            return None
        system_scope = [runner, "--scope", "--quiet", "--no-ask-password"]
        user_scope = [
            runner, "--user", "--scope", "--quiet", "--no-ask-password"
        ]
        is_root = getattr(os, "geteuid", lambda: None)() == 0
        candidates = (
            ((system_scope, "system"), (user_scope, "user"))
            if is_root
            else ((user_scope, "user"), (system_scope, "system"))
        )
        for base, scope_name in candidates:
            if self._probe_runner(base):
                self._mem_runner = base
                log.info(
                    "memory_limit_mb=%d: using systemd-run %s scope.",
                    self.cfg.memory_limit_mb,
                    scope_name,
                )
                return base
        log.warning(
            "systemd-run is present but no usable system/user scope is "
            "available (no manager access); the notebook will run WITHOUT a "
            "memory cap."
        )
        return None

    @staticmethod
    def _probe_runner(base: list[str]) -> bool:
        """True if `base` can create a transient memory-capped scope here."""
        probe = [*base, "--property", "MemoryMax=64M", "--", "/bin/true"]
        try:
            proc = subprocess.run(
                probe, capture_output=True, timeout=10, check=False
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        return proc.returncode == 0


def _extract_cell_outputs(notebook_path: Path) -> str:
    """Dump an executed notebook's cell outputs as readable text.

    `nbconvert --execute --inplace` writes each cell's stdout / results /
    errors INTO the .ipynb, not to the process stdout — so without this they
    reach neither model.log nor the reviewer (which only see process
    stdout/stderr and the cell *source*). Returns "" if the notebook can't be
    read (e.g. a cell error left it unwritten).
    """
    try:
        data = json.loads(notebook_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""

    def _text(v: object) -> str:
        return "".join(v) if isinstance(v, list) else str(v or "")

    blocks: list[str] = []
    for idx, cell in enumerate(data.get("cells", [])):
        if cell.get("cell_type") != "code":
            continue
        lines: list[str] = []
        for out in cell.get("outputs", []):
            otype = out.get("output_type")
            if otype == "stream":
                lines.append(_text(out.get("text")))
            elif otype in ("execute_result", "display_data"):
                lines.append(_text((out.get("data") or {}).get("text/plain")))
            elif otype == "error":
                lines.append(f"{out.get('ename')}: {out.get('evalue')}")
        text = "".join(lines).strip()
        if text:
            blocks.append(f"[cell {idx}]\n{text}")
    return "\n\n".join(blocks)


def _python_env_root(python_path: Path) -> Path:
    """Return the environment root for a venv-style Python path."""
    return Path(python_path).parent.parent


def _bwrap_prefix(
    binary: str,
    analysis_dir: Path,
    extra_args: list[str],
    *,
    python_path: Path | None = None,
    network_access: bool = True,
) -> list[str]:
    """Build a bubblewrap prefix command with a narrow filesystem view.

    Only the directories the Python runtime actually needs are bind-mounted.
    The project root, `$HOME`, `.env`, `data/`, `~/.ssh`, `~/.aws`, etc. are
    NOT visible to the sandboxed process. `analysis_dir` is the only
    writable location. Network is shared only when `network_access` is True
    (`--unshare-all` already drops the net namespace; `--share-net` re-adds it).

    `--ro-bind-try` is used for paths that may not exist on every distro
    (e.g. `/lib64` on 32-bit systems) so the sandbox still builds.
    """
    home = os.environ.get("HOME", str(Path.home()))
    python = Path(python_path or shutil.which("python3") or "/usr/bin/python3")
    python = python.expanduser()
    if not python.is_absolute():
        python = Path.cwd() / python
    python = python.absolute()
    python_env = _python_env_root(python)
    resolved_python_env = _python_env_root(python.resolve())
    jupyter_data = Path(home) / ".local" / "share" / "jupyter"
    jupyter_runtime = "/tmp/jupyter-runtime"
    python_binds = ["--ro-bind", str(python_env), str(python_env)]
    if resolved_python_env != python_env:
        python_binds.extend(
            ["--ro-bind", str(resolved_python_env), str(resolved_python_env)]
        )
    # DNS: /etc/resolv.conf is commonly a symlink into /run (systemd-resolved ->
    # /run/systemd/resolve/stub-resolv.conf; resolvconf -> /run/resolvconf/...).
    # We bind /etc (so the symlink is visible) but NOT /run, so the link dangles
    # inside the sandbox and name resolution fails even with --share-net. When
    # network is on, bind the resolved target read-only so DNS works.
    dns_binds: list[str] = []
    if network_access:
        try:
            resolv_target = Path("/etc/resolv.conf").resolve()
        except OSError:
            resolv_target = Path("/etc/resolv.conf")
        if resolv_target.exists() and not str(resolv_target).startswith("/etc/"):
            dns_binds = ["--ro-bind-try", str(resolv_target), str(resolv_target)]
    return [
        binary,
        # System directories needed for libc + linker + python stdlib on disk.
        "--ro-bind", "/usr", "/usr",
        "--ro-bind-try", "/lib", "/lib",
        "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind-try", "/bin", "/bin",
        "--ro-bind-try", "/sbin", "/sbin",
        # /etc is needed for /etc/ssl certs, /etc/alternatives, DNS config.
        # Note: /etc may contain machine-local config, but not user secrets —
        # those live in $HOME which is NOT bound.
        "--ro-bind-try", "/etc", "/etc",
        # DNS resolver config when /etc/resolv.conf symlinks into /run (which is
        # not bound) — without this, lookups fail despite --share-net.
        *dns_binds,
        # The configured Python environment carries the interpreter and
        # installed modeling packages.
        *python_binds,
        # Jupyter kernelspec lookup (`jupyter kernelspec list`). If the user
        # installed Jupyter into the venv, this is redundant; if they used
        # `python -m ipykernel install --user`, the kernel JSON lives here.
        "--ro-bind-try", str(jupyter_data), str(jupyter_data),
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        # Runtime-only: kernel connection files want a writable target.
        "--dir", jupyter_runtime,
        # The analysis folder — writable so the notebook can save model.xlsx.
        "--bind", str(analysis_dir), str(analysis_dir),
        # HOME inside the sandbox is /tmp so libraries that write dotfiles
        # (matplotlib cache, yfinance cookies) don't ENOENT on a ro mount.
        "--setenv", "HOME", "/tmp",
        "--setenv", "JUPYTER_RUNTIME_DIR", jupyter_runtime,
        "--unshare-all",
        *(["--share-net"] if network_access else []),
        "--die-with-parent",
        "--new-session",
        *extra_args,
    ]


def _sb_escape(path: Path | str) -> str:
    """Escape a path for safe embedding in an SBPL (Seatbelt) string literal."""
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def _seatbelt_profile(
    analysis_dir: Path,
    python_path: Path,
    *,
    network_access: bool,
) -> str:
    """Build a deny-default Apple Seatbelt (SBPL) profile string.

    Deny-by-default: the high-value secret stores — the project root, `.env`,
    `data/x_tokens.json`, `$HOME`, `~/.ssh`, `~/.aws` — are unreadable by
    omission. Writable locations are only the analysis folder and the OS temp
    dirs. `(allow network*)` is emitted only when `network_access` is True.

    This is NOT full read-parity with the bwrap backend: to reliably boot a
    Homebrew- or framework-installed Python, the system read grants (`/Library`,
    `/usr/local`, `/opt/homebrew`) are broader than bwrap's, so a secret placed
    *under* those trees would be readable. See the read-policy note in
    docs/sandboxing.md.

    `/tmp` and `/var/folders` each have a `/private` symlink twin on macOS, and
    the analysis dir is granted in both literal and resolved form, because
    Seatbelt enforces against the canonical (symlink-resolved) path.
    """
    python = Path(python_path).expanduser()
    if not python.is_absolute():
        python = Path.cwd() / python
    python = python.absolute()
    python_env = _python_env_root(python)
    resolved_python_env = _python_env_root(python.resolve())

    # Seatbelt matches the canonical path: grant the resolved analysis dir too,
    # else a symlinked path component denies the notebook its own output dir.
    analysis = (
        analysis_dir if analysis_dir.is_absolute() else (Path.cwd() / analysis_dir)
    )
    analysis_paths = [str(analysis)]
    resolved_analysis = str(analysis.resolve())
    if resolved_analysis != str(analysis):
        analysis_paths.append(resolved_analysis)

    temp_paths = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders"]
    # Broader than bwrap: /Library, /usr/local, /opt/homebrew are granted so a
    # Homebrew/framework Python boots (secrets under those trees are readable; the
    # stores $HOME/.env/tokens/.ssh/.aws stay denied). See docs/sandboxing.md.
    read_paths = [
        "/usr",
        "/System",
        "/Library",
        "/private/var/db/dyld",
        "/private/etc",
        "/opt/homebrew",
        "/usr/local",
        str(python_env),
    ]
    if resolved_python_env != python_env:
        read_paths.append(str(resolved_python_env))
    read_paths.extend(analysis_paths)
    read_paths.extend(temp_paths)
    write_paths = [*analysis_paths, *temp_paths]

    read_block = "\n  ".join(f'(subpath "{_sb_escape(p)}")' for p in read_paths)
    write_block = "\n  ".join(f'(subpath "{_sb_escape(p)}")' for p in write_paths)
    network_rule = "(allow network*)\n" if network_access else ""
    # process-exec* is unscoped but exec still needs deny-default file-read on the
    # binary; file-read-metadata is global stat (existence/size, never contents).
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(allow process-exec*)\n"
        "(allow process-fork)\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup)\n"
        "(allow file-read-metadata)\n"
        f"(allow file-read*\n  {read_block})\n"
        f"(allow file-write*\n  {write_block})\n"
        "(allow file-read-data file-write-data\n"
        '  (literal "/dev/null") (literal "/dev/zero")\n'
        '  (literal "/dev/random") (literal "/dev/urandom")'
        ' (literal "/dev/dtracehelper"))\n'
        f"{network_rule}"
    )
