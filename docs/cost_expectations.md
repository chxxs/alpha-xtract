# Cost expectations

What a run actually costs, split by source. Two independent meters:

1. **X API** — paid per post pulled (or against a tier's monthly read cap). Covered here in full.
2. **LLM** — paid per token (classify + report + model build/review + summarize). Stubbed at the bottom for now.

> **Pricing changes.** The X figures below were checked June 2026; the canonical, account-specific rates live in your [X Developer Console](https://developer.x.com). Treat the console usage meter as ground truth, not this doc.

---

## 1. X API

### Billing model

X moved to **pay-per-use** as the default in Feb 2026. Which regime you're on depends on when the developer account was created:

| Regime | Who | Read cost | Cap |
|--------|-----|-----------|-----|
| **Pay-per-use** (default for new accounts) | Anyone signing up now | ~**$0.005 / post read** ($0.01 / post created) | 2M reads / month |
| **Legacy Basic** | Existing subscribers only | flat **$200 / mo** | ~15k reads / month |
| **Legacy Pro** | Existing subscribers only | flat **$5,000 / mo** | ~1M reads / month |
| **Enterprise** | Contract | custom | custom |

On pay-per-use the meter is literally **per post object returned**. On the legacy flat tiers the dollar cost is fixed and the meter is your monthly read cap — but the *unit consumed per post* is identical, so everything below about "what counts as a read" applies to both.

### Which endpoints have a nonzero cost

The pipeline's read calls live in `x_client.py`. Only calls that return **post objects** consume reads:

| Endpoint | Code | Billable? | What it costs |
|----------|------|-----------|---------------|
| `GET /2/users/me` | `XClient.me()` | **No** | User lookup, returns no posts |
| `GET /2/users/:id/bookmarks` | `list_bookmarks()` | **Yes** | 1 read per bookmarked post returned |
| `GET /2/users/:id/bookmarks/folders` | `list_folders()` | **No** | Folder metadata only, no posts |
| `GET /2/users/:id/bookmarks/folders/:id` | `list_folder()` | **Yes** | 1 read per post in the folder |
| `GET /2/tweets?ids=…` | `get_tweets()` | **Yes** | 1 read per post returned — **this is the context expander** (see §1.4) |

Writes (`POST` / `DELETE /bookmarks`) are not used by this pipeline today; they'd bill as post-creates, not reads.

> **Unverified:** whether posts that ride back in a response's `includes` block (the inline `expansions=author_id,referenced_tweets.id` on every bookmark fetch — i.e. the quoted/replied-to parent delivered alongside the bookmark) bill as *separate* reads, or are bundled with the parent call. The console meter is the only authority. Assume they count until you've confirmed otherwise.

### Rate limits (a separate concern from cost)

Rate limits throttle *how fast* you can call; they are **not** a dollar cost. The client backs off on 429 using `x-rate-limit-reset` (`x_client._request`). Per authenticated user:

| Endpoint | Limit | Window |
|----------|-------|--------|
| `GET /2/users/:id/bookmarks` | 180 | 15 min |
| `GET /2/users/:id/bookmarks/folders` | 180 | 15 min |
| `GET /2/users/:id/bookmarks/folders/:id` | 180 | 15 min |
| `POST /2/users/:id/bookmarks` | 50 | 15 min |
| `DELETE /2/users/:id/bookmarks/:tweet_id` | 50 | 15 min |
| `GET /2/tweets?ids=…` | tier-dependent — **verify in console** | 15 min |
| `GET /2/users/me` | tier-dependent — **verify in console** | 15 min |

Note the expander's ancestor walk (§1.4) issues **one `/tweets` call per hop**, so a deep thread burns rate-limit budget faster than it burns dollars.

### The context expander → cost grows with thread depth

This is the part to watch. A single bookmark is rarely a single read. `ContextExpander` (`context_expander.py`) pulls the surrounding content, and three things drive extra `/tweets` reads **per bookmark**:

1. **Parent / quoted fetch** — `expand()` fetches any parent or quoted post not already on disk. Batched (`get_tweets` takes up to 100 ids/call), so cheap per-call but still 1 read per post.
2. **Ancestor walk** — `_walk_ancestors()` climbs the reply chain hop by hop (`replied_to` → next ancestor), **one `/tweets` call returning one post per hop**, bounded by `MAX_THREAD_DEPTH = 10`. A bookmark buried mid-thread can pull up to **10 ancestor reads** on its own.
3. **Retweet resolution** — `resolve_retweet()` fetches the original post behind a pure-RT wrapper (1 read).

So a worst-case first sighting of one deeply-nested, quoting, mid-thread bookmark ≈ `1 (bookmark) + 1 (quoted) + 1 (parent) + up to 10 (ancestors)` ≈ **~13 reads for one bookmark**. A flat top-level bookmark with no thread is just 1.

**What keeps it bounded:**

- **Store-first / idempotent.** Every fetched post is persisted (`save_raw_post`). `expand()`, `_walk_ancestors()`, and `resolve_retweet()` all check the store before the network, so expansion cost is a **first-sight, one-time** charge — re-runs over the same bookmark pull nothing new for its context.
- **Depth cap.** `MAX_THREAD_DEPTH = 10` hard-stops pathological chains; a `seen` guard ends the walk on cyclic data.
- **Fails soft, doesn't retry-storm.** Any expansion fetch failure drops to on-disk context and continues — it never loops or re-bills.

### Baseline recurring cost (the full-scan tax)

Bookmarks have **no `since_id`**, so the pipeline re-scans the *entire* bookmark library every run (the "full scan + diff" strategy). Downstream dedupe (`post_id` / `has_processed_post`) stops re-*processing* and re-*expanding*, but the **bookmark list itself is re-pulled in full each run**. So the recurring floor is:

```
per run ≈ (total bookmarks) reads          # the unavoidable full scan
        + (context reads for NEW bookmarks only)   # first-sight expansion, §1.4
```

Multiply the real bookmark count by your per-read rate (or against your tier's monthly cap) to size the recurring floor.

### Cost-neutral knobs

- **Image analysis** (`cfg.media.analyze_images`) adds `media.fields` + the media-key expansion to requests, but media objects are **not** billable post reads — it changes payload size, not the read count. (LLM-side cost is a different story; see §2.)

### Monitoring

There is **no in-app spend instrumentation today.** The X API exposes `GET /2/usage/tweets` for month-to-date read consumption, but `x_client.py` does not call it. If you're on pay-per-use, wiring that probe (and logging it per run) is the cheapest way to avoid a surprise bill — currently the only visibility is the Developer Console.

---

## 2. LLM costs

The LLM meter runs per token, not per bookmark. How it bills depends on the provider in `llm.provider`.

### claude_code — billed to your subscription

The default setup here uses `provider: claude_code`, which routes every call through the locally-authenticated Claude Code CLI. There is **no per-token API charge** — usage counts against your Claude subscription's windows, the same pool as interactive Claude Code sessions. The `cost_usd` recorded on each run is the CLI's API-equivalent figure (what it *would* have cost on the metered API), not money actually billed. Treat it as a relative gauge of how token-heavy a run was, and watch your subscription usage windows for the real constraint.

### API providers — per token

On `openai` / `anthropic` / `gemini`, you pay per token at the provider's rates. The built-in table in [`llm/pricing.py`](../src/alpha_xtract/llm/pricing.py) is the source of truth the run-cost tracker uses (USD per **1M** tokens):

| Model | Input | Output | Cache read | Cache write |
|---|---|---|---|---|
| `claude-opus-4-8` | $5.00 | $25.00 | $0.50 | $6.25 |
| `claude-sonnet-4-6` | $3.00 | $15.00 | $0.30 | $3.75 |
| `claude-haiku-4-5` | $1.00 | $5.00 | $0.10 | $1.25 |
| `gpt-5.4` | $2.50 | $15.00 | $0.25 | — |
| `gpt-5.4-mini` | $0.75 | $4.50 | $0.075 | — |
| `gpt-5.5` | $5.00 | $30.00 | $0.50 | — |

(OpenAI's full current lineup and the rest of the Claude family are in `pricing.py`; Gemini and any delisted OpenAI model must be added via `llm.pricing` in `pipeline_config.yaml` or they report cost as unknown — tokens are still tracked.)

### Where the cost actually lands

- **The bookmark text is ~free.** A tweet is a few hundred tokens, so per-post input is dominated by the static system prompt, not the bookmark itself. The bill is dominated by **output tokens** (the generated report), not the input.
- **X Articles are the input outlier.** A bookmarked long-form X Article rides into the classify *and* report prompts as its **full body** (the in-memory `article_text`) — often 10k+ chars (~2.5k+ tokens). Only the *persisted* excerpt is capped today: `ARTICLE_EXCERPT_CHARS = 400` in [`normalizer.py`](../src/alpha_xtract/normalizer.py) bounds what reloaded/quoted posts contribute, **not** the primary post's prompt. Capping the article body sent to the prompt is the main input-token lever for article-heavy bookmark sets.
- **Classify → report (per reported post):** two LLM calls. Across recent single-post runs on `claude-opus-4-8` (via `claude_code`), each landed at roughly **$0.18–0.26** API-equivalent, dominated by ~5–6K output tokens. A post that classifies as `ignore` is one cheap classify call and no report.
- **Classification can run on a cheaper model.** Every post pays one classify call, and it's a structured label task — not long-form writing. The markets pipeline currently runs it on the same `llm.model` as the report (no per-stage override exists yet; only `summarize.filter_llm` does this, for the digest's topic filter). Pointing classify at a cheaper model (e.g. Haiku/Sonnet) would cut the per-post baseline several-fold.
- **Image analysis** (`media.analyze_images`) adds image tokens to the classify/report calls for posts that carry photos — a few hundred to low-thousands of tokens per image. Modest next to the report's output tokens.
- **Summarize workflow:** the topic filter is one cheap yes/no call per bookmark (point it at Haiku via `summarize.filter_llm` to make it negligible); the digest writer is one larger call (combined `all`) or one per post (`each`).

### Modeling is the expensive stage — budget for it separately

When `modeling.build_excel_model` fires, the cost jumps. The builder call runs at `effort: high` for 10–15 minutes — a large amount of billed thinking + generation (tens of thousands of output-equivalent tokens), and `max_model_runs: 2` means up to two builds plus two reviewer calls per post. A realistic estimate on `claude-opus-4-8` is **~$1–3 per modeled post** in API-equivalent terms — roughly **5–10× a report-only post** — driven almost entirely by the builder's long high-effort runs. This is an estimate, not measured: the recent runs in the store were report-only (no model builds), so treat it as a planning number and confirm against `cost_usd` once you've actually built models. Narrow `modeling.eligible_categories` or drop `effort` to `medium` to pull it down.

- **Model review can run on a cheaper model.** The reviewer call uses the same model as the builder, but grading a finished workbook is a judgment task a mid-tier model (Sonnet/Haiku) handles well — splitting the builder and reviewer models would trim the modeling tail without touching build quality. (Same missing per-stage override as classification above.)
