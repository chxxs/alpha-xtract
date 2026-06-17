# Setup Guide

Everything you need to get alpha-xtract running from scratch on your local machine.

> **Audience**: first-time user with no X developer account, no API keys, and no prior setup.
> **Time required**: ~20–30 minutes end-to-end. Most of it is waiting for X developer access and clicking through forms.

**Contents**

- [Prerequisites](#prerequisites)
- [Part 1 — X API setup](#part-1--x-api-setup)
- [Part 2 — LLM provider setup](#part-2--llm-provider-setup)
- [Optional — Excel modeling sandbox](#optional--excel-modeling-sandbox)
- [Part 3 — Scheduling](#part-3--scheduling)

---

## Prerequisites

- **A personal X (Twitter) account** — the one whose bookmarks you want to ingest. The pipeline reads *your* private bookmarks, so you must authorize with the account that curates them.
- **Python 3.10 or newer** (`python --version` to check).
- **A web browser** on the same machine where you'll run the pipeline. The OAuth handshake binds to `127.0.0.1` (localhost); the browser redirect must hit that same machine. Running on a remote VPS works but requires an SSH tunnel — see [Optional: running on a VPS](#optional-running-on-a-vps).
- **~10 minutes of free time** for the X developer portal steps. The portal is straightforward once you know the path, but hides a few non-obvious details called out below.

---

## Part 1 — X API setup

Bookmarks are **private** on X, so reading them requires **OAuth 2.0 PKCE user-context authentication**. That's a different type of credential from the app-only "Bearer Token" or OAuth 1.0a "API Key" you may have seen in other X projects — those can't read bookmarks at all. The end goal of this section is a single `X_CLIENT_ID` string in your `.env` plus a browser-based handshake that saves an access + refresh token pair to `data/x_tokens.json`.

### Step 1 — Create (or sign in to) an X developer account

1. Go to <https://developer.x.com/>.
2. Sign in with the **same personal X account whose bookmarks you want to read**. This is important — the tokens you generate later will only be able to read that account's bookmarks.
3. If this is your first visit, X will walk you through a short signup flow:
   - Confirm your email and phone number are verified on the underlying X account.
   - Pick a use case (something like "Exploring the API" or "Building tools" is fine).
   - Fill in a short description of what you plan to do.
   - Agree to the Developer Agreement and Policy.
4. You'll land on the developer dashboard.

**Tier choice**: the Free tier is sufficient for personal bookmark polling at normal volume. The Basic tier ($100/mo as of this writing) has higher rate limits but isn't required. This pipeline caps itself at 10 paginated pages (~1000 bookmarks) per run and backs off politely when rate-limited.

### Step 2 — Create a Project

X's v2 API requires apps to live inside a **Project**. A standalone app (created outside a Project) will not expose the v2 endpoints the pipeline uses, and bookmarks won't work.

1. In the dashboard, click **Projects & Apps** → **Overview** → **Add Project** (or use the "Create Project" prompt if this is your first).
2. Name it anything (e.g., `alpha-xtract`).
3. Pick a use case and write a one-line description.
4. Save.

### Step 3 — Create an App inside the Project

1. Inside your new Project, click **Add App** → **Create new**.
2. Name it (e.g., `alpha-xtract-app`).
3. X will show you a one-time screen with the OAuth 1.0a **API Key**, **API Key Secret**, and **Bearer Token**. You don't need these for this pipeline — you can ignore or copy them for safekeeping. This pipeline uses **OAuth 2.0**, which is generated separately in the next step.
4. Continue to the app's settings.

### Step 4 — Configure OAuth 2.0 user-context

**This is the step most people get stuck on.** There is **no "Enable OAuth 2.0" toggle**. OAuth 2.0 becomes active implicitly once you fill out the **User authentication settings** form.

1. On the app's **Settings** tab, find the section **User authentication settings** and click **Set up** (or **Edit** if you've visited before).
2. Fill in the form:
   - **App permissions**: `Read` — sufficient for reading bookmarks. (Read+Write is fine too, but unnecessary here.)
   - **Type of App**: **Native App**. This makes the app a **public OAuth 2.0 client** — meaning PKCE is used and no client secret is required. If you pick *Confidential client* instead, you'll also need to paste the generated `X_CLIENT_SECRET` into `.env`; there's no functional benefit for this use case, so stick with Native.
   - **Callback URI / Redirect URL**: `http://127.0.0.1:8765/callback` — **exact match required, including port**. The pipeline's auth command binds this port on localhost and waits for X's redirect.
   - **Website URL**: any valid URL — your GitHub profile works, or the repo URL.
   - Leave everything else at defaults.
3. Click **Save**.

Once saved, OAuth 2.0 is active and the **Keys and tokens** tab will now expose an OAuth 2.0 Client ID.

### Step 5 — Copy the OAuth 2.0 Client ID

1. Go to the **Keys and tokens** tab on your app.
2. Find the **OAuth 2.0 Client ID and Client Secret** section. This is distinct from the OAuth 1.0a "API Key and Secret" section at the top — make sure you're looking at the right one.
3. Copy the **Client ID**. It looks like a short base64-ish string (e.g., `XzhtMi1tekxTWk5VeExBemdtNEs6MTpjaQ`).
4. If you picked *Confidential client* in Step 4, also copy the **Client Secret**. For *Native App* you can ignore the secret.

Keep these values handy for Step 7.

### Step 6 — Clone the repo and set up the environment

On your local machine:

```bash
git clone <repo-url> alpha-xtract
cd alpha-xtract
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
cp config/run_config.example.yaml config/run_config.yaml
cp config/pipeline_config.example.yaml config/pipeline_config.yaml
```

### Step 7 — Fill in `.env`

Open `.env` in your editor and set the X credentials:

```ini
X_CLIENT_ID=<paste the OAuth 2.0 Client ID from Step 5>
X_CLIENT_SECRET=                    # leave blank for Native App; paste secret only if Confidential
X_REDIRECT_URI=http://127.0.0.1:8765/callback
```

The access + refresh tokens aren't set here — `xresearch auth` (Step 9) obtains them and writes them to `data/x_tokens.json`.

Don't commit `.env` — it's already in `.gitignore`.

### Step 8 — Validate the config

```bash
xresearch validate-config --config config/run_config.yaml
```

Expected output:

```
Config OK. Project root: /path/to/alpha-xtract
Storage backend: sqlite
LLM: anthropic/claude-opus-4-8
```

If you see an error here, it's almost always a typo or missing path in your config files. Fix and re-run.

### Step 9 — Run the OAuth handshake

```bash
xresearch auth --config config/run_config.yaml
```

What happens:

1. A local HTTP server starts on `127.0.0.1:8765` — this is what will catch X's redirect.
2. The terminal prints an authorize URL and **auto-opens it in your browser**.
3. You click **Authorize app** on X's authorize page.
4. X redirects your browser to `http://127.0.0.1:8765/callback?code=...&state=...`.
5. The local server captures the code, exchanges it for an access + refresh token pair, writes them to `data/x_tokens.json` (chmod 600), and exits.
6. Your browser tab shows **"alpha-xtract: auth complete — You can close this tab and return to the terminal."**

Expected terminal output:

```
Saved tokens to /path/to/alpha-xtract/data/x_tokens.json
Scope: users.read tweet.read offline.access bookmark.read
```

The `offline.access` scope is what enables the pipeline to refresh your access token silently in the background on subsequent runs. You should not need to run `xresearch auth` again unless you revoke access from X's settings or the refresh token is invalidated for other reasons.

### Step 10 — Verify with a dry-run

```bash
xresearch run --config config/run_config.yaml --dry-run
```

This fetches your recent bookmarks, persists them to `data/state.db`, but **skips all LLM calls** — so it costs nothing and is the right first smoke test after auth.

Expected:

```
Run complete: fetched=N new=N classified=0 reported=0 skipped=0 failed=0
```

Where `N` is the number of bookmarks returned (the pipeline polls the most recent 100 per page, up to 10 pages). If `N` is much lower than your actual bookmark count, that's normal on the first run — X's API returns the most recent page first and you can widen the window with `xresearch backfill --days 30`.

If all of that worked: **X API setup is complete.** Keep reading for LLM setup (Part 2) and the first real run.

---

### Troubleshooting

**`X_CLIENT_ID env var not set`** — `.env` didn't load. Confirm the file exists at the repo root (not inside `config/`), has no typos in the variable name, and that you're running the command from the repo root or a shell that can read `.env`.

**`OSError: Cannot bind 127.0.0.1:8765`** — something else is already listening on port 8765. Free it up:
```bash
lsof -i :8765           # see what's using it
# then stop that process
```
Alternatively, change `X_REDIRECT_URI` to a free port (e.g., `http://127.0.0.1:9090/callback`) **and** update the Callback URI in your X developer app settings to match exactly. Both sides must agree.

**`OAuth state mismatch — possible CSRF or browser replay`** — you clicked an *older* authorize URL (maybe from a previous `xresearch auth` attempt) and its callback arrived with stale state. Fix:
1. Close every browser tab with `x.com/i/oauth2/authorize...` or `127.0.0.1:8765/callback...` open.
2. Re-run `xresearch auth --config config/run_config.yaml`.
3. Click **only** the freshly printed URL from the terminal.

**Browser shows "This site can't be reached" after you click Authorize** — the local callback server exited before the browser could reach it. Usually means `xresearch auth` crashed or was killed between printing the URL and receiving the redirect. Re-run `xresearch auth` and click the newly printed URL promptly.

**X authorize page shows "Something went wrong" / "Invalid client"** — the `X_CLIENT_ID` in `.env` doesn't match the one in your X app's **Keys and tokens** tab, or you pasted the OAuth 1.0a "API Key" instead of the OAuth 2.0 "Client ID". Re-check Step 5.

**X authorize page shows "Callback URL mismatch"** — `X_REDIRECT_URI` in `.env` and the **Callback URI** configured on the X app don't match exactly. They must be byte-for-byte identical, including scheme (`http://`), host, port, and path.

**Auth succeeds but `xresearch run --dry-run` returns `fetched=0`** — possibilities:
- The account you authorized with has no bookmarks.
- Scope is missing `bookmark.read` — open `data/x_tokens.json` and check the `scope` field.
- Your app isn't inside a Project. Create a Project (Step 2) and move the app into it, then re-run `xresearch auth`.

**`401 Unauthorized` on a later run** — the access token expired and the refresh attempt was rejected (e.g., you revoked app access on X). Re-run `xresearch auth` to get a fresh token pair.

---

### Optional: running on a VPS

If you want to run alpha-xtract on a remote server rather than your desktop, the one-time `xresearch auth` handshake still needs a browser on your local machine to reach the callback server on the remote machine. The cleanest way is an **SSH port forward**.

1. On your **local machine**, open an SSH session with port forwarding:
   ```bash
   ssh -L 8765:127.0.0.1:8765 youruser@your-vps-host
   ```
   The `-L 8765:127.0.0.1:8765` flag means: "any traffic hitting port 8765 on my local machine, forward it through this SSH session to 127.0.0.1:8765 on the VPS." Your browser on the local machine will still see the redirect to `127.0.0.1:8765` — the tunnel carries it to the VPS callback server transparently.
2. **Keep that SSH session open.** Closing it kills the tunnel.
3. In a second terminal (either the same SSH session or a separate one), on the VPS, run `xresearch auth --config config/run_config.yaml`.
4. Copy the authorize URL from the VPS terminal and paste it into your **local** browser. Click Authorize.
5. The redirect hits port 8765 locally → SSH tunnels it to the VPS → the callback server captures the code → tokens are saved to `data/x_tokens.json` **on the VPS**.
6. After this one-time auth, the tunnel is no longer needed — token refresh calls go to X's HTTPS API directly from the VPS.

Common VPS-only gotchas:
- **"channel N: open failed: connect failed: Connection refused"** in the SSH tunnel session means nothing is listening on port 8765 on the VPS side. Usually the `xresearch auth` process exited before the browser reached the callback. Re-run `xresearch auth`, confirm the `Listening for the OAuth callback on ...` line is printed, then click the new URL.
- Don't click an old authorize URL while a new `xresearch auth` is running — you'll hit the `OAuth state mismatch` error.

---

## Part 2 — LLM provider setup

The pipeline calls an LLM twice per new bookmark:

1. **Classifier** — a short JSON call that buckets each post into `company_specific | industry_focused | global_macro | event_driven | ignore`. All three providers use **native structured outputs** to constrain the response to the classifier schema — OpenAI via the Responses API (`responses.parse` / `json_schema`), Anthropic via `output_config` (`json_schema`), and Gemini via `response_schema`. A tolerant parser (`parse_json_loose`) stays in place as a safety net.
2. **Reporter** — a longer free-form markdown call that produces the body of `report.md`. `Reporter._render_template` wraps it with front matter and the raw-context appendix.

You configure **one** provider at a time in `pipeline_config.yaml`. Swapping providers is a two-line change — no code edits.

### Step 1 — Pick a provider

Either provider works end-to-end. Pick based on what you already have an account with.

| | **OpenAI** | **Anthropic** | **Gemini** |
|---|---|---|---|
| Default model in the example config | `gpt-4o` | `claude-opus-4-8` / `claude-sonnet-4-6` (default) | `gemini-2.5-pro` / `gemini-2.5-flash` |
| JSON mode for the classifier | Native structured outputs (`json_schema`) | Native structured outputs (`output_config`) | Native structured outputs (`response_schema`) |
| Signup | <https://platform.openai.com> | <https://console.anthropic.com> | <https://aistudio.google.com/apikey> |
| Billing | Prepaid credits **or** monthly invoice | Prepaid credits | Monthly invoice (Google Cloud) |
| Rough cost for a typical daily run (a few dozen posts, ~10 reports) | ~$0.10–$0.50 | ~$0.10–$0.80 | ~$0.05–$0.40 |

If you don't have a preference, the example config defaults to **Anthropic + `claude-opus-4-8`** — the strongest option for the report-writing step. Swap to `claude-sonnet-4-6` for a cheaper/faster run, or to another provider, once the pipeline is writing reports you like.

> **Note on OpenAI reasoning-family models (`o1`, `o3`, `o4`)**: these models ignore `temperature` (only the default value 1 is accepted) and budget *hidden reasoning tokens* against `max_tokens`. Our `OpenAIClient` handles the parameter rename (`max_completion_tokens`) automatically and drops the configured `temperature` on these models. You still need `max_tokens` to be generous: if reasoning consumes the whole budget there will be nothing left for the visible answer and you'll see `ValueError: Empty LLM response` in the logs. The example config's `max_tokens: 4000` is sufficient for these models; if you lower it, stay above ~1500.

> **Note on Gemini 2.5 thinking models**: `gemini-2.5-pro` and `gemini-2.5-flash` bill internal "thinking tokens" against `max_output_tokens`. Keep `max_tokens` at or above 4000 (the example default); lowering it can leave nothing for the visible answer and surface as `ValueError: Empty LLM response`. If you see blocked responses (`response.text` raises inside the SDK), the client converts them to the same empty-response ValueError so the retry loop engages — check your logs for repeated retries on the same post before blaming the token budget.

### Step 2 — Create an API key

**OpenAI**

1. Go to <https://platform.openai.com/api-keys>.
2. Click **Create new secret key**. Name it (e.g., `alpha-xtract`) and copy the `sk-...` string — you won't be able to view it again.
3. Paste it into `.env` as `OPENAI_API_KEY=sk-...`.

**Anthropic**

1. Go to <https://console.anthropic.com/settings/keys>.
2. Click **Create Key**. Copy the `sk-ant-...` string.
3. Paste it into `.env` as `ANTHROPIC_API_KEY=sk-ant-...`.

**Gemini**

1. Go to <https://aistudio.google.com/apikey>.
2. Click **Create API key** (you may need to attach it to a Google Cloud project). Copy the `AIza...` string.
3. Paste it into `.env` as `GEMINI_API_KEY=AIza...`.

### Step 3 — Fund the account

**This is the step most people skip.** Creating an API key is free, but hitting the API is not — both providers will return an error on your first call until the account is funded.

If you skip this, you'll see:
- OpenAI: `429 insufficient_quota` ("You exceeded your current quota, please check your plan and billing details.")
- Anthropic: `400 credit balance is too low`

**OpenAI**

1. Go to <https://platform.openai.com/settings/organization/billing/overview>.
2. Add a payment method.
3. Buy prepaid credits (minimum is typically $5) **or** enable monthly billing if your org supports it.
4. Confirm credit balance is > $0 on the billing page before moving on.

**Anthropic**

1. Go to <https://console.anthropic.com/settings/billing>.
2. Add a payment method and buy prepaid credits.
3. Confirm balance is > $0.

**Gemini**

Keys created in AI Studio default to the free tier (rate-limited, with prompt/response logging used for training). For daily-run stability and data privacy, attach the key to a billed Google Cloud project:

1. Go to <https://console.cloud.google.com/billing> and make sure your project has billing enabled.
2. In AI Studio, open your key's settings and set it to the billed project.
3. Confirm the key shows "Paid tier" — free-tier keys will hit `429 RESOURCE_EXHAUSTED` on a normal workload.

### Step 4 — Wire the provider into `pipeline_config.yaml` and `.env`

Open `config/pipeline_config.yaml` and edit the `llm:` block. There are only four fields that matter:

**OpenAI example**

```yaml
llm:
  provider: openai
  model: gpt-4o              # or gpt-4o-mini, etc.
  api_key_env: OPENAI_API_KEY
  temperature: 0.2
  max_tokens: 4000
  max_retries: 2
```

**Anthropic example**

```yaml
llm:
  provider: anthropic
  model: claude-opus-4-8     # or claude-sonnet-4-6, claude-haiku-4-5-20251001
  api_key_env: ANTHROPIC_API_KEY
  temperature: 0.2
  max_tokens: 4000
  max_retries: 2
```

**Gemini example**

```yaml
llm:
  provider: gemini
  model: gemini-2.5-pro      # or gemini-2.5-flash for a cheaper/faster run
  api_key_env: GEMINI_API_KEY
  temperature: 0.2
  max_tokens: 4000
  max_retries: 2
```

Then confirm `.env` has the matching key set (step 2 already covered this):

```ini
OPENAI_API_KEY=sk-...          # only if provider: openai
ANTHROPIC_API_KEY=sk-ant-...   # only if provider: anthropic
GEMINI_API_KEY=AIza...         # only if provider: gemini
```

`api_key_env` names the variable; the code reads the value from `os.environ`. You can point it at any variable you like — e.g., `api_key_env: OPENAI_API_KEY_PROD` — as long as that variable is set in `.env`.

### Step 5 — Validate and smoke-test

First, re-run the config validator. The output's last line tells you which provider/model the pipeline will use:

```bash
xresearch validate-config --config config/run_config.yaml
```

Expected:

```
Config OK. Project root: /path/to/alpha-xtract
Storage backend: sqlite
LLM: openai/gpt-4o
```

Then the cheapest live-call smoke test: a single `xresearch run` after you have a few bookmarks stored (Part 1, Step 10 dropped some in `data/state.db`). This will cost a few cents at most.

```bash
xresearch run --config config/run_config.yaml
```

Expected tail:

```
Run complete: fetched=N new=N classified=M reported=K skipped=... failed=0
```

`classified > 0` means the classifier round-tripped JSON successfully; `reported > 0` means the reporter produced a markdown report and it was written under `reports/<category>/...`. If `failed > 0`, the log line above will name the post_id and the exception — skip ahead to Troubleshooting.

### Troubleshooting

**`LLM API key env var OPENAI_API_KEY is not set`** — `.env` didn't load or the variable name in `.env` doesn't match `llm.api_key_env` in `pipeline_config.yaml`. Both sides must use the same name (case-sensitive). Also check you're invoking `xresearch` from the repo root — `python-dotenv` discovers `.env` by walking up from the current working directory.

**`429 insufficient_quota` (OpenAI)** — the account has no credit. See Step 3. A brand-new OpenAI key always hits this on its first call; buying any credit unblocks it within a minute.

**`400 credit balance is too low` (Anthropic)** — same problem on the Anthropic side. Top up at <https://console.anthropic.com/settings/billing>.

**`401 Unauthorized` / `invalid_api_key`** — the key is wrong, revoked, or belongs to a different org than the one that has credits. Regenerate it from the provider's console and paste the new value into `.env`. Remember: OpenAI keys start with `sk-`, Anthropic keys start with `sk-ant-` — if you pasted the wrong one into the wrong variable you'll get this.

**Classifier keeps returning `failed` with `Malformed JSON in LLM response`** — native structured outputs make this rare, but it can still happen if a provider returns an empty or refused response. Options, in order of preference: (1) bump `llm.model` to a stronger model (`claude-opus-4-8` or `claude-sonnet-4-6`); (2) raise `llm.max_retries` from 2 to 3–4; (3) raise `llm.max_tokens` if the response is being truncated before the JSON closes.

**`rate_limit_exceeded` / `429` even with credit** — you're hitting the provider's per-minute token or request cap. The classifier + reporter both issue independent calls per post, so a large backfill can spike usage. Either lower `x.max_pages` in `pipeline_config.yaml`, request a rate-limit increase from the provider, or let the backoff retry (`max_retries`) ride.

**Reports are empty or truncated** — the model ran out of `max_tokens`. Bump `llm.max_tokens` to 6000–8000 (the default 4000 is conservative for long reports). The reporter writes whatever the model returns, so truncation shows up as an abruptly cut-off markdown section.

**`ValueError: Empty LLM response` with OpenAI `o1` / `o3` / `o4`** — reasoning-family variant of the previous item. These models spend tokens on hidden internal reasoning *before* emitting visible output, and the whole budget is shared. If `max_tokens` is too tight, reasoning consumes it all and the visible answer comes back empty. Raise `llm.max_tokens` to at least 4000 (the example-config default). In our testing, 400 reliably produced empty responses and 4000 was comfortable.

**Bill seems too high** — check how many reports per run you're generating. Each new bookmark that classifies as non-`ignore` triggers a reporter call. If classification is too permissive, tighten the rubric in `config/prompts/markets/classify/classify_system.md` or add guidance in `classification.user_guidance` inside `run_config.yaml` to push more posts into `ignore`.

---

## Optional — Excel modeling sandbox

Excel workbook generation is off by default. When you set
`modeling.build_excel_model: true`, an LLM authors a Jupyter notebook that the
executor runs inside a sandbox to produce `model.xlsx`.

> **⚠️ Security.** That notebook is generated from your bookmark content, which
> you do not control — treat it as untrusted, prompt-injectable code. The sandbox
> is the only thing preventing a malicious notebook from reading `.env` /
> `data/x_tokens.json` and exfiltrating them over the network. **Keep
> `require_sandbox: true`** on any host that holds secrets; `require_sandbox:
> false` runs the notebook with full host access and is only acceptable on a
> throwaway machine. Leave `network_access` at the backend default unless a model
> genuinely needs live data.

Two backends are implemented: **`bwrap`** (Linux, the default) and
**`sandbox-exec`** (macOS, lighter / install-free — see below).

### Linux: `bwrap` (default)

```yaml
modeling:
  build_excel_model: true
  executor: bwrap
  python_path: .venv-modeling/bin/python
  sandbox_binary: bwrap
  require_sandbox: true
```

Behavior:

- `require_sandbox: true` means a missing `bwrap` binary skips/fails the modeling stage rather than running LLM-written notebooks with full host filesystem access.
- The executor runs `{python_path} -m jupyter nbconvert --execute --inplace ...` inside the sandbox.
- The sandbox exposes only system runtime directories, the Python environment, Jupyter runtime metadata, and the report's analysis folder. It does not expose the project root, `.env`, `data/x_tokens.json`, or `$HOME`.
- Network is shared by default so generated notebooks can fetch market data — set `modeling.network_access: false` to isolate it (offline models only).
- `docker` and `nsjail` are reserved config values for future backends; selecting one while modeling is enabled fails clearly instead of silently running through `bwrap`.
- Memory limiting is attempted with `systemd-run` and `MemoryMax`; the probe is non-interactive and prefers the user scope for non-root runs. If no usable systemd scope exists, execution continues without the memory cap but still uses the filesystem sandbox.

On Ubuntu/Debian hosts, install Bubblewrap before enabling modeling:

```bash
sudo apt update
sudo apt install bubblewrap
```

Create a dedicated modeling environment with Jupyter plus the libraries listed
under `modeling.allowed_libraries`:

```bash
python -m venv .venv-modeling
.venv-modeling/bin/pip install jupyter nbconvert ipykernel pandas numpy openpyxl \
  xlsxwriter matplotlib yfinance beautifulsoup4 requests
```

Verify the modeling environment can import the expected packages:

```bash
.venv-modeling/bin/python -c "import pandas, numpy, openpyxl, xlsxwriter, yfinance; print('ok')"
```

If those packages are missing from `modeling.python_path`, the model stage will
fail at notebook execution time. If you point `modeling.python_path` at
`.venv/bin/python` instead, the app environment must also have these modeling
packages installed.

### macOS: `sandbox-exec` (lighter, install-free)

On a Mac you cannot run `bwrap`. Instead of disabling the sandbox, use the
`sandbox-exec` backend — it uses Apple Seatbelt, which ships with macOS, so there
is nothing to install:

```yaml
modeling:
  build_excel_model: true
  executor: sandbox-exec
  python_path: .venv-modeling/bin/python
  sandbox_exec_binary: sandbox-exec
  require_sandbox: true
  # network_access: leave unset → defaults OFF for sandbox-exec.
```

What to know:

- It reaches the same "secrets hidden" guarantee as `bwrap` via a deny-default
  Seatbelt profile: only the system runtime, the modeling venv, and the report's
  analysis folder are readable; the project root, `.env`, `data/x_tokens.json`,
  and `$HOME` are not.
- **Network defaults OFF** here (the safer default for a lighter sandbox). A model
  that fetches live market data will produce no workbook unless you set
  `network_access: true` — which widens the exfiltration risk for a
  prompt-injected notebook, so enable it deliberately.
- There is **no memory cap** on macOS (`systemd-run` is Linux-only); the
  `execution_timeout_s` wall-clock limit still applies.
- `require_sandbox: true` on a non-macOS host with `executor: sandbox-exec` fails
  the modeling stage clearly rather than running unsandboxed.

Create the same `.venv-modeling` as above, then verify the sandbox launches:

```bash
sandbox-exec -p '(version 1)(allow default)' .venv-modeling/bin/python -c "print('ok')"
```

See [docs/sandboxing.md](docs/sandboxing.md) for the full profile and the read-policy caveat.

### Docker / Podman notes

Docker and rootless Podman are good candidates for a future easier modeling
backend because they can package Jupyter and the modeling libraries in one
image, then apply memory limits with container flags. They are not implemented
as an executor in this release; keep `executor: bwrap` until Docker support is
added.

For local Docker setup, follow Docker's official install docs for your
platform:

- Linux servers: install Docker Engine, then complete the Linux post-install
  steps if you want to run `docker` without `sudo`.
- macOS / Windows workstations: install Docker Desktop.
- Linux workstations: either Docker Engine or Docker Desktop can work; Docker
  Engine is the simpler server-style match for this project.

After installation, verify Docker is available:

```bash
docker run --rm hello-world
```

The future Docker executor should mount only the report leaf folder, not the
project root, `.env`, `data/`, `$HOME`, SSH keys, cloud credentials, or the
Docker socket.

---

## Part 3 — Scheduling

Once the pipeline runs cleanly end-to-end (Part 2 Step 5), the last piece is **running it every week without thinking about it**.

### Scheduling with cron

`scripts/run_weekly.sh` is the cron entry point. It `cd`s into the project, loads `.env` (so X + LLM credentials are available inside the cron shell), makes sure `logs/` exists, and calls `xresearch run`. You point cron at this wrapper, not at `xresearch` directly.

A typical crontab entry (10 PM ET every Sunday):

```cron
# If your crontab doesn't already set a timezone, add this at the top:
CRON_TZ=America/New_York

0 22 * * 0 /path/to/alpha-xtract/scripts/run_weekly.sh >> /path/to/alpha-xtract/logs/weekly.log 2>&1
```

Install it with `crontab -e` (prepend any existing entries; `crontab -e` replaces the whole crontab every time you save). Verify with `crontab -l`.

Pick a day and time based on your bookmarking habit, not the markets:
- **Weekend run** (e.g., Sunday 7 AM local) — good if you want the week's reports waiting when you start the week.
- **End-of-week run** (e.g., Friday 10 PM local) — lets you bookmark *through* the trading week and reads everything after Friday's close.

Log inspection:

```bash
tail -f /path/to/alpha-xtract/logs/weekly.log     # live follow
ls -la /path/to/alpha-xtract/logs/               # confirm cron is writing
```

The log grows unbounded — add a `logrotate` rule if you care (or just `: > logs/weekly.log` periodically).

### Troubleshooting

**Cron fires but no log appears** — the shebang or the script path is wrong. Test it by hand first:
```bash
/path/to/alpha-xtract/scripts/run_weekly.sh >> /path/to/alpha-xtract/logs/weekly.log 2>&1; echo $?
```
If that works but cron doesn't, your cron daemon's `PATH` is shorter than your shell's — absolute paths everywhere fix it (the shipped script already uses absolute paths for the venv binary).

**Cron log shows `LLM API key env var OPENAI_API_KEY is not set`** — your cron environment didn't source `.env`. `run_weekly.sh` sources it automatically at line ~30, so either `.env` has a different path, you're calling a different wrapper, or the variable is missing in `.env` itself.

**Runs succeed but the "Reported" count is always 0** — that means the classifier is putting everything into `ignore` or `markets_related=false`. See the classifier troubleshooting in Part 2, or run a single post through `xresearch run` with `log_level: DEBUG` in `pipeline_config.yaml` to see the raw classifier output.
