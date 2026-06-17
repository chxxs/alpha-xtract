# Sandboxing

How alpha-xtract should execute LLM-authored notebooks for optional Excel
modeling.

The modeling stage runs only when `modeling.build_excel_model=true` and a
classification returns `needs_model=true`. Two executors are implemented:
`bwrap` (Linux, the default) and `sandbox-exec` (macOS — a lighter, install-free
backend, see [its section](#current-backend-macos-sandbox-exec)). `docker` and
`nsjail` remain reserved config values that fail clearly if selected today.

> **Security note.** The notebook is LLM-authored from bookmark content you do
> not control, so it is an untrusted, prompt-injectable artifact. The sandbox is
> what stops a malicious notebook from reading `.env` / `data/x_tokens.json` and
> phoning them home. Keep `require_sandbox: true` on any host that holds secrets,
> never run unsandboxed (`require_sandbox: false`) outside a throwaway machine,
> and prefer leaving network access at the backend default. See the README's
> "Excel modeling sandbox" security callout before enabling a lighter backend.

## Current Backend: `bwrap`

Current config shape:

```yaml
modeling:
  build_excel_model: true
  executor: bwrap
  python_path: .venv-modeling/bin/python
  sandbox_binary: bwrap
  require_sandbox: true
  sandbox_extra_args: []
  # network_access: leave unset for the backend default (bwrap = on).
```

### Network Access

`modeling.network_access` controls whether the sandboxed notebook can reach the
network. Left unset (`None`), it resolves to the **backend default**: `bwrap`
keeps network **on** (notebooks fetch market data via yfinance/requests), while
the lighter `sandbox-exec` backend defaults network **off**. An explicit
`true`/`false` overrides either.

With network off, `bwrap` simply omits `--share-net` (so `--unshare-all` leaves
the net namespace isolated to loopback) and the Seatbelt profile omits
`(allow network*)`. This is the strictly-safer posture — a prompt-injected
notebook with no egress cannot exfiltrate anything it manages to read — but a
model that needs live data will error and produce no workbook, so it only suits
offline / pre-fed models.

`Executor` builds a command equivalent to:

```bash
bwrap [mount rules...] \
  {python_path} -m jupyter nbconvert --to notebook --execute --inplace model.ipynb
```

The `bwrap` backend is intended to:

- expose only the system runtime directories needed by Python,
- expose the Python environment,
- expose the report analysis folder as the only writable project path,
- hide the project root, `.env`, `data/x_tokens.json`, `$HOME`, and common secret paths,
- keep network available for market-data fetches,
- attempt a best-effort memory cap by wrapping the sandbox in `systemd-run`.

Host setup:

```bash
sudo apt update
sudo apt install bubblewrap
```

### Memory Cap Behavior

`bwrap` controls the filesystem view, but it does not cap RAM. When
`modeling.memory_limit_mb > 0`, the executor probes `systemd-run` once and
wraps the sandbox in a transient cgroup scope with `MemoryMax` and
`MemorySwapMax=0` if the host supports it.

The probe is deliberately non-interactive:

- `--no-ask-password` is passed to every `systemd-run` probe and execution
  command, so the CLI never opens a polkit password prompt.
- Non-root processes try `systemd-run --user --scope` first.
- Root processes try the system scope first.

If no usable scope exists, the notebook still runs inside the `bwrap`
filesystem sandbox and logs that the memory cap is unavailable. Modern Linux
hosts with systemd and cgroup v2 are the intended target. macOS, WSL1,
non-systemd Linux distributions, and some containerized hosts may run uncapped.
For cron or other headless non-root runs, the user manager may need to be kept
available with:

```bash
sudo loginctl enable-linger "$USER"
```

## Dedicated Modeling Environment

The `.venv-modeling` environment is persistent; it is not the temporary
sandbox. It holds Jupyter and the modeling libraries used by generated
notebooks. Each notebook execution then creates a fresh `bwrap` sandbox around
that interpreter.

Inside the sandbox, `.venv-modeling` is mounted read-only. If the venv's Python
binary is a symlink to a base interpreter, that resolved interpreter directory
is also mounted read-only so the venv can start correctly. The report analysis
folder is the only writable project path, and Jupyter connection files are
redirected to `JUPYTER_RUNTIME_DIR=/tmp/jupyter-runtime`.

The Python environment named by `modeling.python_path` must also have Jupyter
and the modeling libraries installed:

```bash
python -m pip install jupyter nbconvert ipykernel pandas numpy openpyxl \
  xlsxwriter matplotlib yfinance beautifulsoup4 requests
```

Prefer a dedicated modeling environment rather than the app runtime `.venv`:

```bash
python -m venv .venv-modeling
.venv-modeling/bin/pip install jupyter nbconvert ipykernel pandas numpy openpyxl \
  xlsxwriter matplotlib yfinance beautifulsoup4 requests
```

Set `modeling.python_path: .venv-modeling/bin/python` so the executor uses this
environment instead of the app runtime `.venv`.

## Future Backend: Docker / Podman

Docker or rootless Podman is the best fit for open-source reproducibility. The
project can ship a fixed image with notebook tooling and modeling libraries
preinstalled, instead of asking every user to reproduce the Python environment
by hand.

Docker is not implemented as an executor yet. The notes below are the intended
shape for that backend, not setup steps for today's `executor: bwrap` path.

### Host Setup

Use the official Docker docs for current install commands:

- Docker Engine on Linux servers:
  <https://docs.docker.com/engine/install/>
- Linux post-install steps, including non-root CLI access:
  <https://docs.docker.com/engine/install/linux-postinstall/>
- Docker Desktop on macOS / Windows / Linux workstations:
  <https://docs.docker.com/desktop/>

Verify the install with:

```bash
docker run --rm hello-world
```

On Linux, rootless Podman is also a reasonable target for this backend because
it avoids granting the user access to a rootful Docker daemon. The executor
should treat `docker` and `podman` as command-compatible only where their flags
actually match.

### Config Additions

Likely fields:

```yaml
modeling:
  executor: docker
  docker_image: alpha-xtract-modeling:latest
  docker_binary: docker        # or podman
  container_workdir: /analysis
  network_enabled: true
  cpu_limit: "1"
  memory_limit_mb: 2048
```

### Image

Add a small image definition, for example `docker/modeling.Dockerfile`:

```dockerfile
FROM python:3.11-slim

RUN pip install --no-cache-dir \
    jupyter nbconvert ipykernel \
    pandas numpy openpyxl xlsxwriter matplotlib yfinance beautifulsoup4 requests

WORKDIR /analysis
```

Build command:

```bash
docker build -f docker/modeling.Dockerfile -t alpha-xtract-modeling:latest .
```

### Command Builder

Add a backend branch in `Executor._build_command()`:

```python
if self.cfg.executor == "docker":
    return self._build_docker_command(notebook_path, analysis_dir)
```

The command should mount only the analysis folder:

```bash
docker run --rm \
  --network=bridge \
  --memory=2048m \
  --cpus=1 \
  --read-only \
  --tmpfs /tmp \
  --volume /host/report/leaf:/analysis:rw \
  --workdir /analysis \
  alpha-xtract-modeling:latest \
  python -m jupyter nbconvert --to notebook --execute --inplace /analysis/model.ipynb
```

If `network_enabled=false`, use `--network=none`.

### Path Handling

The notebook currently receives host paths such as
`/path/to/alpha-xtract/reports/.../model.xlsx`. Inside Docker, the
notebook should use container paths like `/analysis/model.xlsx`.

Required change:

- pass an executor-specific `analysis_dir_for_prompt` and `xlsx_path_for_prompt`
  into `ModelBuilder._render_user_prompt()`,
- for Docker, render `/analysis` and `/analysis/model.xlsx`,
- keep `ReportMetadata.file_path` and host artifact paths unchanged outside the container.

### Security Notes

Use:

- `--read-only`,
- a writable `/tmp` tmpfs,
- only one writable bind mount for the analysis folder,
- memory/CPU limits,
- non-root container user if practical,
- no project-root bind.

Do not mount `.env`, `data/`, `$HOME`, Docker socket, SSH keys, or the app `.venv`.

## Current Backend (macOS): `sandbox-exec`

`sandbox-exec` is a **macOS-only**, lighter alternative to `bwrap`: it uses Apple
Seatbelt, which ships with the OS, so there is **nothing to install** (no
`apt install bubblewrap`, no Docker daemon). It exists so Mac users — who cannot
run `bwrap` — get a real sandbox for local dev instead of being forced to
`require_sandbox: false`. `bwrap` remains the recommended backend for Linux /
production.

```yaml
modeling:
  build_excel_model: true
  executor: sandbox-exec
  python_path: .venv-modeling/bin/python
  sandbox_exec_binary: sandbox-exec   # blank = opt out of the sandbox prefix
  require_sandbox: true
  # network_access: leave unset for the backend default (sandbox-exec = OFF).
```

`Executor` builds a command equivalent to:

```bash
sandbox-exec -p '<generated profile>' \
  {python_path} -m jupyter nbconvert --to notebook --execute --inplace model.ipynb
```

The profile is passed inline via `-p` (no temp `.sb` file to manage), so it is a
deterministic function of `(analysis_dir, python_env, network_access)` and is
unit-tested the same way as the bwrap prefix.

### How it isolates

Where `bwrap` hides secrets by **not mounting** them, Seatbelt uses the
**inverse idiom**: a `(deny default)` profile that then grants reads to the
system runtime, the Python environment, and the analysis folder. The
**high-value secret stores — the project root, `.env`, `data/x_tokens.json`,
`$HOME`, `~/.ssh`, `~/.aws` — are unreadable by omission.** The analysis folder
(plus the OS temp dirs) is the only writable location. Generated profile shape:

```scheme
(version 1)
(deny default)
(allow process-exec*)
(allow process-fork)
(allow sysctl-read)
(allow mach-lookup)
(allow file-read-metadata)
(allow file-read*
  (subpath "/usr") (subpath "/System") (subpath "/Library")
  (subpath "/private/var/db/dyld") (subpath "/private/etc")
  (subpath "/opt/homebrew") (subpath "/usr/local")
  (subpath "<PYTHON_ENV>") (subpath "<ANALYSIS_DIR>")
  (subpath "/tmp") (subpath "/private/tmp")
  (subpath "/var/folders") (subpath "/private/var/folders"))
(allow file-write*
  (subpath "<ANALYSIS_DIR>")
  (subpath "/tmp") (subpath "/private/tmp")
  (subpath "/var/folders") (subpath "/private/var/folders"))
(allow file-read-data file-write-data
  (literal "/dev/null") (literal "/dev/urandom") ...)
(allow network*)        ;; emitted ONLY when network_access resolves true
```

A symlinked venv interpreter also grants the resolved base-interpreter directory
so the venv can start. `/tmp` and `/var/folders` each get their `/private` twin,
and the analysis dir is granted in both literal and resolved form, because
Seatbelt enforces against the canonical (symlink-resolved) path. Paths are
escaped before interpolation.

> **Caveats.** The system read grants (`/Library`, `/usr/local`, `/opt/homebrew`)
> are broader than bwrap's so a Homebrew/framework Python boots — a secret kept
> *under* those trees is readable, so keep credentials in `$HOME` or use `bwrap`.
> If a kernel fails to start, add the **specific** missing `subpath`; never
> broaden to `(subpath "/")`, which re-exposes `$HOME` and the project.

### Network default

`sandbox-exec` defaults network **off** (`network_access` unset). With no egress
a prompt-injected notebook cannot exfiltrate anything it reads — a strong default
for a lighter sandbox. A model that needs live market data must set
`network_access: true` explicitly, which adds `(allow network*)` to the profile.
That is a deliberate, documented risk widening: read the README security note.

### HOME / environment

Because the real `$HOME` is denied, the notebook runs with a **minimal
environment** (no inherited secrets) and `HOME` pointed at a throwaway
`tempfile.mkdtemp()` directory under the OS temp dir (already write-allowed),
cleaned up after the run. This is also why env-var secrets cannot leak into the
Seatbelt-backed notebook.

> **Custom `$TMPDIR`:** the temp `HOME` lives under `$TMPDIR` (default
> `/var/folders/…`, which is granted). Pointing it outside the granted temp trees
> makes the build fail closed — leave it at the default or under `/tmp`.

### Limits

`sandbox-exec` provides no Docker-like memory/CPU cap; `systemd-run` is
Linux-only, so the memory cgroup resolves to a no-op on macOS. The
`execution_timeout_s` wall-clock timeout remains the only resource bound.

### Path handling

Unlike Docker, `sandbox-exec` uses host paths, so the notebook prompt paths
(`analysis_dir`, `xlsx_path`) stay as host paths — no translation needed. It
still benefits from a dedicated `.venv-modeling` so the app runtime stays light.

## Future Backend: `nsjail`

`nsjail` is a strong Linux option when the project needs stricter untrusted-code
execution than `bwrap`. It supports namespaces, cgroups/rlimits, and seccomp.

Implementation would be similar to Docker in spirit:

- create a dedicated modeling Python environment,
- mount it read-only,
- mount the analysis folder writable,
- hide project root and home,
- configure memory/CPU/time limits through `nsjail`,
- optionally disable network.

This backend is more complex than `bwrap`, but is a good candidate if generated
code execution becomes a core project feature.

## Implementation Checklist

For any new executor backend:

1. Add backend-specific config fields with conservative defaults.
2. Add a branch in `Executor._build_command()`.
3. Keep one writable path: the analysis folder.
4. Keep `.env`, `data/x_tokens.json`, project root, `$HOME`, SSH keys, and cloud credentials out of the sandbox.
5. Decide whether network is allowed and make it explicit.
6. Render notebook prompt paths that match the executor's filesystem view.
7. Add tests for command construction, forbidden mounts, missing binary behavior, and prompt path rendering.
8. Add setup docs before enabling the backend in `pipeline_config.example.yaml`.
