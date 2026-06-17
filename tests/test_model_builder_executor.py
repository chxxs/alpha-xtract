"""Tests for the notebook executor's sandbox plumbing.

These tests exercise the command-building layer — they do NOT spawn a real
`jupyter nbconvert`, so they can run on any host (CI or laptop) regardless of
whether bubblewrap is installed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from alpha_xtract.config import ModelingConfig
from alpha_xtract.model_builder import executor as executor_mod
from alpha_xtract.model_builder.executor import (
    Executor,
    SandboxUnavailable,
    _bwrap_prefix,
    _sb_escape,
    _seatbelt_profile,
)


def _cfg(**overrides) -> ModelingConfig:
    return ModelingConfig(**overrides)


# ---------- _sandbox_prefix --------------------------------------------------


def test_sandbox_prefix_raises_when_binary_missing_and_strict(monkeypatch, tmp_path):
    """Missing sandbox + require_sandbox=True must raise, not silently fall back.

    Silent fallback to host-level privileges would let a prompt-injected
    notebook read `.env` / `data/x_tokens.json` — which is exactly what we
    added the sandbox to prevent.
    """
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which", lambda _: None
    )
    ex = Executor(_cfg(sandbox_binary="bwrap", require_sandbox=True))
    with pytest.raises(SandboxUnavailable):
        ex._sandbox_prefix(tmp_path, python=Path("/tmp/modeling/bin/python"))


def test_sandbox_prefix_falls_back_unsandboxed_when_not_strict(monkeypatch, tmp_path):
    """require_sandbox=False is a deliberate opt-in for dev — no prefix, just a warn."""
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which", lambda _: None
    )
    ex = Executor(_cfg(sandbox_binary="bwrap", require_sandbox=False))
    assert ex._sandbox_prefix(tmp_path, python=Path("/tmp/modeling/bin/python")) == []


def test_sandbox_prefix_empty_when_operator_clears_binary(tmp_path):
    """An explicitly blank sandbox_binary is an opt-out — trust the operator."""
    ex = Executor(_cfg(sandbox_binary="", require_sandbox=True))
    assert ex._sandbox_prefix(tmp_path, python=Path("/tmp/modeling/bin/python")) == []


# ---------- execute() behaviour on missing sandbox ---------------------------


def test_execute_returns_failed_result_when_sandbox_unavailable(
    monkeypatch, tmp_path
):
    """A missing sandbox under strict mode surfaces as a failed ExecutionResult.

    The runner inspects `result.ok` and skips the reviewer — the builder does
    NOT kill the markdown report pipeline.
    """
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which", lambda _: None
    )
    ex = Executor(_cfg(sandbox_binary="bwrap", require_sandbox=True))
    result = ex.execute(tmp_path / "model.ipynb", tmp_path)
    assert result.ok is False
    assert "sandbox unavailable" in result.stderr


def test_non_bwrap_executor_is_not_silently_ignored(tmp_path):
    """Reserved executor values must fail clearly until their backends exist."""
    ex = Executor(_cfg(executor="docker"))
    result = ex.execute(tmp_path / "model.ipynb", tmp_path)
    assert result.ok is False
    assert "modeling.executor='docker' is not implemented yet" in result.stderr


def test_execute_soft_fails_when_python_missing_unsandboxed(tmp_path):
    """An unsandboxed run with a missing interpreter returns a failed result.

    Without the sandbox, the inner command starts with the (nonexistent)
    python executable, so subprocess.run raises FileNotFoundError instead of
    returning a nonzero exit. That must be caught and reported like any other
    execution failure — modeling can never regress a reported post.
    """
    analysis = tmp_path / "reports" / "foo"
    analysis.mkdir(parents=True)
    notebook = analysis / "model.ipynb"
    notebook.write_text("{}")
    ex = Executor(
        _cfg(
            sandbox_binary="",  # operator opt-out — no bwrap prefix
            python_path=str(tmp_path / "missing" / "bin" / "python"),
            memory_limit_mb=0,
        )
    )
    result = ex.execute(notebook, analysis)
    assert result.ok is False
    assert "failed to launch notebook process" in result.stderr


# ---------- _bwrap_prefix narrow-bind contract --------------------------------


def test_bwrap_prefix_hides_project_root_and_secrets(tmp_path):
    """The sandbox prefix must NOT mount the project root or common secret paths.

    This is the whole reason the sandbox exists — a prompt-injected notebook
    that tries to read `.env` / `data/x_tokens.json` / `~/.ssh` / `~/.aws`
    should hit ENOENT.
    """
    analysis = tmp_path / "reports" / "foo"
    python_env = tmp_path / "modeling-venv"
    python = python_env / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, [], python_path=python)

    targets = [prefix[i + 2] for i, arg in enumerate(prefix) if arg in {
        "--ro-bind", "--ro-bind-try", "--bind",
    }]
    # The analysis folder is the only writable project path.
    assert str(analysis) in targets
    assert str(python_env) in targets
    # The actual project root (the repo we're editing) must not be bound.
    project_root = Path(__file__).resolve().parent.parent
    forbidden = [
        str(project_root),
        str(project_root / ".env"),
        str(project_root / "data"),
        str(Path.home() / ".ssh"),
        str(Path.home() / ".aws"),
    ]
    for bad in forbidden:
        assert bad not in targets, f"unexpected bind exposes secrets: {bad}"


def test_bwrap_prefix_sets_home_to_tmpfs(tmp_path):
    """HOME is rewritten to /tmp so libraries writing dotfiles don't ENOENT."""
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "modeling-venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, [], python_path=python)
    # --setenv HOME /tmp appears as three consecutive args.
    pairs = list(zip(prefix, prefix[1:], prefix[2:], strict=False))
    assert ("--setenv", "HOME", "/tmp") in pairs


def test_bwrap_prefix_sets_jupyter_runtime_to_tmp(tmp_path):
    """Jupyter connection files must be writable even when kernelspecs are read-only."""
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "modeling-venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, [], python_path=python)
    pairs = list(zip(prefix, prefix[1:], prefix[2:], strict=False))
    assert ("--setenv", "JUPYTER_RUNTIME_DIR", "/tmp/jupyter-runtime") in pairs
    assert ("--dir", "/tmp/jupyter-runtime") in list(
        zip(prefix, prefix[1:], strict=False)
    )


def test_bwrap_prefix_uses_unshare_all_and_share_net(tmp_path):
    """Network stays on (LLM asked for it), everything else is unshared."""
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "modeling-venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, [], python_path=python)
    assert "--unshare-all" in prefix
    assert "--share-net" in prefix
    assert "--die-with-parent" in prefix


def test_bwrap_prefix_appends_extra_args(tmp_path):
    """`sandbox_extra_args` lets the operator tighten without redeploying."""
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "modeling-venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    extra = ["--ro-bind-try", "/opt/extra", "/opt/extra"]
    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, extra, python_path=python)
    assert prefix[-len(extra):] == extra


def test_bwrap_prefix_omits_share_net_when_network_disabled(tmp_path):
    """network_access=False drops --share-net so --unshare-all isolates the net."""
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "modeling-venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    prefix = _bwrap_prefix(
        "/usr/bin/bwrap", analysis, [], python_path=python, network_access=False
    )
    assert "--unshare-all" in prefix
    assert "--share-net" not in prefix


# ---------- network policy resolution ----------------------------------------


def test_network_enabled_backend_defaults():
    """bwrap defaults network ON; the lighter sandbox-exec defaults OFF."""
    assert Executor(_cfg(executor="bwrap"))._network_enabled() is True
    assert Executor(_cfg(executor="sandbox-exec"))._network_enabled() is False


def test_network_enabled_explicit_override_wins():
    """An explicit network_access beats the backend default either way."""
    assert (
        Executor(_cfg(executor="sandbox-exec", network_access=True))._network_enabled()
        is True
    )
    assert (
        Executor(_cfg(executor="bwrap", network_access=False))._network_enabled()
        is False
    )


# ---------- sandbox-exec (macOS Seatbelt) profile ----------------------------


def test_seatbelt_profile_denies_default_and_scopes_paths(tmp_path):
    """Deny-default profile: analysis + venv readable, secrets/home unreadable."""
    analysis = tmp_path / "reports" / "foo"
    python_env = tmp_path / "modeling-venv"
    python = python_env / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    profile = _seatbelt_profile(analysis, python, network_access=False)
    assert "(deny default)" in profile
    assert f'(subpath "{analysis}")' in profile
    assert f'(subpath "{python_env}")' in profile
    # Secrets / home / project root are NOT granted (denied by omission).
    assert str(Path.home() / ".ssh") not in profile
    assert str(Path.home() / ".aws") not in profile
    project_root = Path(__file__).resolve().parent.parent
    assert f'(subpath "{project_root / ".env"}")' not in profile
    # Network off by default ⇒ no allow-network rule.
    assert "(allow network*)" not in profile


def test_seatbelt_profile_allows_network_when_enabled(tmp_path):
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    profile = _seatbelt_profile(analysis, python, network_access=True)
    assert "(allow network*)" in profile


def test_seatbelt_profile_grants_resolved_python_for_symlink(tmp_path):
    """A symlinked venv Python needs both the venv and target interpreter dirs."""
    analysis = tmp_path / "reports" / "foo"
    python_env = tmp_path / "venv"
    base_env = tmp_path / "base-python"
    base = base_env / "bin" / "python3.11"
    python = python_env / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    base.parent.mkdir(parents=True)
    base.touch()
    python.symlink_to(base)
    profile = _seatbelt_profile(analysis, python, network_access=False)
    assert f'(subpath "{python_env}")' in profile
    assert f'(subpath "{base_env}")' in profile


def test_sb_escape_handles_quotes_and_backslashes():
    assert _sb_escape('a"b') == 'a\\"b'
    assert _sb_escape("a\\b") == "a\\\\b"


def test_seatbelt_profile_grants_resolved_analysis_dir_for_symlink(tmp_path):
    """Seatbelt enforces on the canonical path, so the resolved analysis dir
    must also be granted — else a symlinked project-root component denies the
    notebook write to its own output folder."""
    real = tmp_path / "real_root"
    (real / "reports" / "leaf").mkdir(parents=True)
    link = tmp_path / "link_root"
    link.symlink_to(real)
    analysis = link / "reports" / "leaf"  # path THROUGH the symlink
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    profile = _seatbelt_profile(analysis, python, network_access=False)
    assert f'(subpath "{analysis}")' in profile  # literal form
    assert f'(subpath "{real / "reports" / "leaf"}")' in profile  # resolved form


# ---------- sandbox-exec availability + dispatch -----------------------------


def test_sandbox_exec_prefix_raises_on_non_darwin_when_strict(monkeypatch, tmp_path):
    """sandbox-exec on Linux under strict mode must fail, not run unsandboxed."""
    monkeypatch.setattr(executor_mod.platform, "system", lambda: "Linux")
    ex = Executor(_cfg(executor="sandbox-exec", require_sandbox=True))
    with pytest.raises(SandboxUnavailable):
        ex._sandbox_exec_prefix(tmp_path, python=Path("/tmp/v/bin/python"))


def test_sandbox_exec_prefix_unsandboxed_non_darwin_when_not_strict(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(executor_mod.platform, "system", lambda: "Linux")
    ex = Executor(_cfg(executor="sandbox-exec", require_sandbox=False))
    assert ex._sandbox_exec_prefix(tmp_path, python=Path("/tmp/v/bin/python")) == []


def test_sandbox_exec_prefix_empty_when_binary_blank(monkeypatch, tmp_path):
    """A blank sandbox_exec_binary is an opt-out — no platform check needed."""
    ex = Executor(
        _cfg(executor="sandbox-exec", sandbox_exec_binary="", require_sandbox=True)
    )
    assert ex._sandbox_exec_prefix(tmp_path, python=Path("/tmp/v/bin/python")) == []


def test_sandbox_exec_prefix_builds_command_on_darwin(monkeypatch, tmp_path):
    analysis = tmp_path / "reports" / "foo"
    python = tmp_path / "venv" / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    monkeypatch.setattr(executor_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        executor_mod.shutil, "which", lambda _: "/usr/bin/sandbox-exec"
    )
    ex = Executor(_cfg(executor="sandbox-exec"))
    prefix = ex._sandbox_exec_prefix(analysis, python=python, network_access=False)
    assert prefix[0] == "/usr/bin/sandbox-exec"
    assert prefix[1] == "-p"
    assert "(deny default)" in prefix[2]


def test_build_command_dispatches_sandbox_exec_on_darwin(monkeypatch, tmp_path):
    """executor=sandbox-exec routes through Seatbelt; network defaults OFF."""
    analysis = tmp_path / "reports" / "foo"
    analysis.mkdir(parents=True)
    monkeypatch.setattr(executor_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        executor_mod.shutil,
        "which",
        lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
    )
    ex = Executor(_cfg(executor="sandbox-exec", memory_limit_mb=0))
    cmd = ex._build_command(analysis / "model.ipynb", analysis)
    assert cmd[0] == "/usr/bin/sandbox-exec"
    assert "nbconvert" in cmd
    assert "(allow network*)" not in cmd[2]


def test_subprocess_env_is_inherited_for_bwrap():
    """bwrap inherits the parent env (None) and creates no temp HOME."""
    ex = Executor(_cfg(executor="bwrap"))
    env, tmp_home = ex._subprocess_env()
    assert env is None
    assert tmp_home is None


def test_subprocess_env_minimal_for_sandbox_exec():
    """sandbox-exec gets a minimal env with HOME at a throwaway temp dir."""
    ex = Executor(_cfg(executor="sandbox-exec"))
    env, tmp_home = ex._subprocess_env()
    try:
        assert env is not None and tmp_home is not None
        assert env["HOME"] == str(tmp_home)
        assert "ANTHROPIC_API_KEY" not in env  # inherited secrets are dropped
    finally:
        if tmp_home is not None:
            import shutil as _sh

            _sh.rmtree(tmp_home, ignore_errors=True)


def test_execute_cleans_temp_home_on_timeout(monkeypatch, tmp_path):
    """The sandbox-exec temp HOME is removed even when the notebook times out."""
    analysis = tmp_path / "reports" / "foo"
    analysis.mkdir(parents=True)
    notebook = analysis / "model.ipynb"
    notebook.write_text("{}")
    monkeypatch.setattr(executor_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        executor_mod.shutil,
        "which",
        lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
    )
    created: dict[str, str] = {}
    real_mkdtemp = executor_mod.tempfile.mkdtemp

    def _spy_mkdtemp(*a, **k):
        path = real_mkdtemp(*a, **k)
        created["path"] = path
        return path

    monkeypatch.setattr(executor_mod.tempfile, "mkdtemp", _spy_mkdtemp)

    def _timeout(*a, **k):
        raise executor_mod.subprocess.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(executor_mod.subprocess, "run", _timeout)
    ex = Executor(_cfg(executor="sandbox-exec", memory_limit_mb=0))
    result = ex.execute(notebook, analysis)
    assert result.timed_out is True
    assert created.get("path") and not Path(created["path"]).exists()


def test_execute_makes_no_temp_home_when_sandbox_unavailable(monkeypatch, tmp_path):
    """An unavailable sandbox returns before any temp dir is created — no leak."""
    called = {"mkdtemp": False}

    def _spy(*a, **k):
        called["mkdtemp"] = True
        return executor_mod.tempfile.mkdtemp(*a, **k)

    monkeypatch.setattr(executor_mod.tempfile, "mkdtemp", _spy)
    # docker is unimplemented ⇒ SandboxUnavailable raised inside _build_command,
    # before _subprocess_env is ever reached.
    ex = Executor(_cfg(executor="docker"))
    result = ex.execute(tmp_path / "model.ipynb", tmp_path)
    assert result.ok is False
    assert called["mkdtemp"] is False


# ---------- _memory_prefix (systemd-run cgroup cap) --------------------------


def test_memory_prefix_wraps_in_systemd_run_scope(monkeypatch):
    """A positive limit + usable runner yields a MemoryMax=…M scope prefix."""
    ex = Executor(_cfg(memory_limit_mb=2048))
    monkeypatch.setattr(
        ex, "_resolve_memory_runner",
        lambda: ["systemd-run", "--scope", "--quiet", "--no-ask-password"],
    )
    assert ex._memory_prefix() == [
        "systemd-run", "--scope", "--quiet", "--no-ask-password",
        "--property", "MemoryMax=2048M",
        "--property", "MemorySwapMax=0",
        "--",
    ]


def test_memory_prefix_empty_when_limit_non_positive(monkeypatch):
    """`memory_limit_mb<=0` disables the cap — the runner is never probed."""
    ex = Executor(_cfg(memory_limit_mb=0))

    def _boom():
        raise AssertionError("runner should not be probed when cap disabled")

    monkeypatch.setattr(ex, "_resolve_memory_runner", _boom)
    assert ex._memory_prefix() == []


def test_memory_prefix_empty_when_no_usable_runner(monkeypatch):
    """No systemd scope ⇒ no prefix (notebook runs uncapped, by design)."""
    ex = Executor(_cfg(memory_limit_mb=2048))
    monkeypatch.setattr(ex, "_resolve_memory_runner", lambda: None)
    assert ex._memory_prefix() == []


def test_resolve_memory_runner_none_and_cached_when_systemd_missing(monkeypatch):
    """A missing systemd-run binary caches None — no per-retry re-probe."""
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which", lambda _: None
    )
    ex = Executor(_cfg(memory_limit_mb=2048))
    assert ex._resolve_memory_runner() is None
    assert ex._mem_runner_probed is True


def test_resolve_memory_runner_non_root_prefers_user_scope(monkeypatch):
    """Non-root users should not hit system polkit before trying `--user`."""
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which",
        lambda _: "/usr/bin/systemd-run",
    )
    monkeypatch.setattr(executor_mod.os, "geteuid", lambda: 1000, raising=False)
    probed: list[list[str]] = []

    def _probe(base: list[str]) -> bool:
        probed.append(base)
        return "--user" in base

    monkeypatch.setattr(Executor, "_probe_runner", staticmethod(_probe))
    ex = Executor(_cfg(memory_limit_mb=2048))
    assert ex._resolve_memory_runner() == [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--no-ask-password",
    ]
    assert probed == [[
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--no-ask-password",
    ]]


def test_resolve_memory_runner_root_prefers_system_scope(monkeypatch):
    """Root keeps the system-scope path for service-style deployments."""
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which",
        lambda _: "/usr/bin/systemd-run",
    )
    monkeypatch.setattr(executor_mod.os, "geteuid", lambda: 0, raising=False)
    probed: list[list[str]] = []

    def _probe(base: list[str]) -> bool:
        probed.append(base)
        return "--user" not in base

    monkeypatch.setattr(Executor, "_probe_runner", staticmethod(_probe))
    ex = Executor(_cfg(memory_limit_mb=2048))
    assert ex._resolve_memory_runner() == [
        "/usr/bin/systemd-run",
        "--scope",
        "--quiet",
        "--no-ask-password",
    ]
    assert probed == [[
        "/usr/bin/systemd-run",
        "--scope",
        "--quiet",
        "--no-ask-password",
    ]]


def test_resolve_memory_runner_non_root_falls_back_to_system_scope(monkeypatch):
    """A rootless user manager is common, but not guaranteed on every host."""
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which",
        lambda _: "/usr/bin/systemd-run",
    )
    monkeypatch.setattr(executor_mod.os, "geteuid", lambda: 1000, raising=False)

    def _probe(base: list[str]) -> bool:
        return "--user" not in base

    monkeypatch.setattr(Executor, "_probe_runner", staticmethod(_probe))
    ex = Executor(_cfg(memory_limit_mb=2048))
    assert ex._resolve_memory_runner() == [
        "/usr/bin/systemd-run",
        "--scope",
        "--quiet",
        "--no-ask-password",
    ]


def test_build_command_nests_sandbox_inside_memory_cgroup(monkeypatch, tmp_path):
    """Final command is systemd-run → bwrap → python (cgroup wraps the sandbox)."""
    analysis = tmp_path / "reports" / "foo"
    analysis.mkdir(parents=True)
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    ex = Executor(_cfg(sandbox_binary="bwrap", memory_limit_mb=2048))
    monkeypatch.setattr(
        ex, "_resolve_memory_runner",
        lambda: ["systemd-run", "--scope", "--quiet", "--no-ask-password"],
    )
    cmd = ex._build_command(analysis / "model.ipynb", analysis)
    assert cmd[0] == "systemd-run"
    assert "MemoryMax=2048M" in cmd
    # Ordering: cgroup wraps the sandbox, which wraps the kernel.
    assert cmd.index("systemd-run") < cmd.index("/usr/bin/bwrap")
    assert cmd.index("/usr/bin/bwrap") < cmd.index("nbconvert")


def test_build_command_uses_configured_modeling_python(monkeypatch, tmp_path):
    """Notebook execution should use the dedicated modeling interpreter."""
    analysis = tmp_path / "reports" / "foo"
    python_env = tmp_path / "modeling-venv"
    python = python_env / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(
        "alpha_xtract.model_builder.executor.shutil.which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    ex = Executor(_cfg(python_path=str(python), memory_limit_mb=0))
    cmd = ex._build_command(analysis / "model.ipynb", analysis)
    assert str(python.absolute()) in cmd
    bind_targets = [
        cmd[i + 2] for i, arg in enumerate(cmd) if arg in {"--ro-bind", "--ro-bind-try", "--bind"}
    ]
    assert str(python_env.absolute()) in bind_targets


def test_bwrap_prefix_binds_resolved_python_target_for_venv_symlink(tmp_path):
    """A symlinked venv Python needs both the venv and target interpreter visible."""
    analysis = tmp_path / "reports" / "foo"
    python_env = tmp_path / "modeling-venv"
    base_env = tmp_path / "base-python"
    base_python = base_env / "bin" / "python3.11"
    python = python_env / "bin" / "python"
    analysis.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    base_python.parent.mkdir(parents=True)
    base_python.touch()
    python.symlink_to(base_python)

    prefix = _bwrap_prefix("/usr/bin/bwrap", analysis, [], python_path=python)

    bind_targets = [
        prefix[i + 2]
        for i, arg in enumerate(prefix)
        if arg in {"--ro-bind", "--ro-bind-try", "--bind"}
    ]
    assert str(python_env.absolute()) in bind_targets
    assert str(base_env.absolute()) in bind_targets
