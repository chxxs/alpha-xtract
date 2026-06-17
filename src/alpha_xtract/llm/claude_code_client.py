"""Claude Code provider — headless `claude -p` on the operator's subscription.

Instead of hitting api.anthropic.com with a metered API key, each call shells
out to the locally-installed, already-authenticated `claude` CLI in print
mode. Usage is billed against the operator's Claude subscription (Pro/Max),
so no API credits are required — `Config.resolve_api_key` returns "" for this
provider.

Mapping onto the BaseLLM contract:
  - structured outputs: `--json-schema` constrains the response; the validated
    object arrives in the result payload's `structured_output` field.
  - images: switch to `--input-format stream-json` and send the user turn as a
    single stream-json message with base64 image blocks (in-memory, matching
    the media pipeline's nothing-on-disk rule).
  - web_search: expose ONLY the WebSearch tool (`--tools` + `--allowedTools`);
    otherwise `--tools ""` disables all tools so a call is pure generation.

Hygiene flags on every call: `--no-session-persistence` (no resumable
transcript of private bookmark content lands on disk) and
`--strict-mcp-config` (never spin up the operator's MCP servers). The
subprocess runs from the system temp dir so no project CLAUDE.md is folded
into the context, and ANTHROPIC_API_KEY is stripped from its environment so
the CLI can't silently fall back to metered billing.

`temperature` / `max_tokens` from LLMConfig do not apply — the CLI manages
sampling and output budget itself.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any

from alpha_xtract.llm.base import BaseLLM, parse_json_loose, to_strict_schema
from alpha_xtract.llm.usage import TokenUsage
from alpha_xtract.models import ImageData

log = logging.getLogger(__name__)

# Wall-clock cap per CLI call. The notebook builder is the long pole: measured
# ~12 min at effort=high (~4.5 min at medium) including web search. 15 minutes
# bounds a wedged call without cutting healthy high-effort builds short.
_TIMEOUT_S = 900

# Credential / routing env vars the CLI honors. All are stripped from the
# subprocess env so a call can neither fall back to metered billing
# (API_KEY / AUTH_TOKEN) nor be redirected to a proxy (BASE_URL).
_STRIPPED_ENV = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}
)

_URL_RE = re.compile(r"https?://[^\s\"'<>\)\]]+")

# Healthy terminal stop reasons for a completed turn. A `success` envelope that
# stopped for any other reason (max_tokens truncation, refusal, …) wraps a
# partial/unreliable `result`, so we treat it as a failed call and retry.
_TERMINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})


class ClaudeCodeClient(BaseLLM):
    def __init__(self, model: str, effort: str | None = None, binary: str = "claude"):
        resolved = shutil.which(binary)
        if resolved is None:
            raise RuntimeError(
                f"Claude Code CLI {binary!r} not found on PATH. Install it and "
                "log in (`claude` then /login) to use provider=claude_code."
            )
        self._binary = resolved
        self.model = model
        # Adaptive-thinking effort (--effort low|medium|high|xhigh|max). None
        # leaves the CLI default, whose unbounded thinking made single builder
        # calls run 15-20+ minutes. (MAX_THINKING_TOKENS is ignored by current
        # CLI versions — verified empirically; --effort is the working lever.)
        self.effort = effort

    # ---------- request assembly ----------------------------------------------

    def _build_cmd(
        self,
        system: str,
        *,
        web_search: bool,
        schema: dict[str, Any] | None,
        stream_in: bool,
        stream_out: bool,
    ) -> list[str]:
        cmd = [
            self._binary,
            "-p",
            "--model",
            self.model,
            "--system-prompt",
            system,
            "--no-session-persistence",
            "--strict-mcp-config",
        ]
        if self.effort is not None:
            cmd += ["--effort", self.effort]
        if web_search:
            cmd += ["--tools", "WebSearch", "--allowedTools", "WebSearch"]
        else:
            cmd += ["--tools", ""]
        if schema is not None:
            cmd += ["--json-schema", json.dumps(schema)]
        if stream_in:
            # stream-json input (image blocks) requires stream-json output.
            cmd += ["--input-format", "stream-json"]
        if stream_out:
            cmd += ["--output-format", "stream-json", "--verbose"]
        else:
            cmd += ["--output-format", "json"]
        return cmd

    @staticmethod
    def _stdin_payload(user: str, images: list[ImageData] | None) -> str:
        """The user turn: plain text, or one stream-json message with images."""
        if not images:
            return user
        content: list[dict[str, Any]] = [{"type": "text", "text": user}]
        for img in images:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.media_type,
                        "data": img.base64,
                    },
                }
            )
        return json.dumps({"type": "user", "message": {"role": "user", "content": content}})

    # ---------- transport ------------------------------------------------------

    def _send(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        schema: dict[str, Any] | None = None,
        images: list[ImageData] | None = None,
    ) -> dict[str, Any]:
        if not user.strip():
            # A contentless user turn — only the system prompt would reach the
            # model, which then confabulates to fill the void. That is a caller /
            # prompt-assembly bug, not a model answer: fail before spending a CLI
            # call rather than persisting a hallucinated response.
            raise RuntimeError("refusing to call claude CLI with empty user content")
        stream_in = bool(images)
        # Web-search calls use stream-json output so the per-event transcript is
        # available to log what was searched and which links came back.
        stream_out = stream_in or web_search
        cmd = self._build_cmd(
            system,
            web_search=web_search,
            schema=schema,
            stream_in=stream_in,
            stream_out=stream_out,
        )
        # load_dotenv() puts ANTHROPIC_API_KEY in our env; if the CLI saw it
        # (or an AUTH_TOKEN / BASE_URL override), it could bill the metered API
        # or route elsewhere instead of using the subscription login.
        env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
        try:
            proc = subprocess.run(
                cmd,
                input=self._stdin_payload(user, images),
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_S,
                env=env,
                cwd=tempfile.gettempdir(),  # neutral cwd: no CLAUDE.md pickup
            )
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"claude CLI timed out after {_TIMEOUT_S}s") from e
        if proc.returncode != 0:
            raise RuntimeError(
                f"claude CLI exited {proc.returncode}: {proc.stderr.strip()[-2000:]}"
            )
        if web_search:
            self._log_web_activity(proc.stdout)
        result = self._result_object(proc.stdout, streaming=stream_out)
        # Record usage before the error check — a failed call burned tokens too.
        extracted = self._usage_from_result(result)
        if extracted is not None:
            tokens, cost = extracted
            self.usage.record(tokens, model=self.model, provider_cost_usd=cost)
        else:
            log.debug("claude CLI result carried no usage block")
        if result.get("is_error") or result.get("subtype") != "success":
            raise RuntimeError(
                "claude CLI returned an error result "
                f"(subtype={result.get('subtype')!r}): {str(result.get('result'))[:500]}"
            )
        # A `success` envelope can still wrap an incomplete or refused turn — the
        # CLI signals that via stop_reason / api_error_status, not is_error. A
        # non-terminal stop (max_tokens truncation, refusal, …) means the result
        # text is partial/unreliable, so raise and let the caller's retry re-roll
        # instead of persisting it. stop_reason is absent on older CLI builds, so
        # only act when it is present and not a clean terminal value.
        stop_reason = result.get("stop_reason")
        if stop_reason is not None and stop_reason not in _TERMINAL_STOP_REASONS:
            raise RuntimeError(
                f"claude CLI stopped with stop_reason={stop_reason!r} "
                f"(result likely incomplete): {str(result.get('result'))[:300]}"
            )
        if result.get("api_error_status"):
            raise RuntimeError(
                "claude CLI reported "
                f"api_error_status={result.get('api_error_status')!r}"
            )
        return result

    @staticmethod
    def _result_object(stdout: str, *, streaming: bool) -> dict[str, Any]:
        """The terminal `type: result` payload from CLI stdout.

        Plain `--output-format json` prints exactly one JSON object; stream-json
        prints one event per line with the result event last (scanned
        defensively rather than assumed).
        """
        if not streaming:
            try:
                return json.loads(stdout)
            except json.JSONDecodeError as e:
                raise RuntimeError(
                    f"claude CLI emitted unparseable output: {stdout[:500]!r}"
                ) from e
        # Noise tolerance is deliberate: stream-json interleaves event types
        # and --verbose may add non-JSON lines; only the result event matters.
        for line in reversed(stdout.splitlines()):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "result":
                return obj
        raise RuntimeError("claude CLI stream output contained no result event")

    @staticmethod
    def _usage_from_result(
        result: dict[str, Any],
    ) -> tuple[TokenUsage, float | None] | None:
        """Standardized usage + CLI-reported cost from a result envelope.

        Returns None when the CLI emitted no usage block (older versions).
        `total_cost_usd` is the CLI's API-equivalent figure — actual billing
        is the operator's subscription, so it's notional, but it beats
        recomputing from the price table (it covers web-search surcharges and
        any sub-model usage in `modelUsage`). A missing cost falls back to the
        pricing table inside the tracker.
        """
        u = result.get("usage")
        if not isinstance(u, dict):
            return None

        def _count(key: str) -> int:
            v = u.get(key)
            return v if isinstance(v, int) else 0

        tokens = TokenUsage(
            input_tokens=_count("input_tokens"),
            output_tokens=_count("output_tokens"),
            cache_read_tokens=_count("cache_read_input_tokens"),
            cache_write_tokens=_count("cache_creation_input_tokens"),
        )
        cost = result.get("total_cost_usd")
        return tokens, (float(cost) if isinstance(cost, (int, float)) else None)

    @staticmethod
    def _log_web_activity(stdout: str) -> None:
        """INFO-log every WebSearch query and the links each search returned.

        Walks the stream-json event transcript: a `tool_use` block named
        WebSearch/WebFetch carries the query; the following `tool_result`
        block carries the results, from which URLs are extracted. Purely
        observational — parse failures here must never affect the call.
        """
        for line in stdout.splitlines():
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            message = obj.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") in (
                    "WebSearch",
                    "WebFetch",
                ):
                    args = block.get("input") or {}
                    log.info(
                        "web search: %s",
                        args.get("query") or args.get("url") or "?",
                    )
                elif block.get("type") == "tool_result":
                    raw = block.get("content")
                    texts: list[str] = []
                    if isinstance(raw, str):
                        texts.append(raw)
                    elif isinstance(raw, list):
                        texts.extend(
                            t.get("text", "") for t in raw if isinstance(t, dict)
                        )
                    urls: list[str] = []
                    for t in texts:
                        for u in _URL_RE.findall(t):
                            if u not in urls:
                                urls.append(u)
                    if urls:
                        shown = "; ".join(urls[:10])
                        more = f" (+{len(urls) - 10} more)" if len(urls) > 10 else ""
                        log.info(
                            "web search returned %d link(s): %s%s",
                            len(urls),
                            shown,
                            more,
                        )

    @staticmethod
    def _result_text(result: dict[str, Any]) -> str:
        """The result payload's text body, fail-loud on a non-string shape.

        The CLI emits `result` as a string today; if that ever changes, a
        silent str() coercion would write a dict-repr into a report body.
        Raise instead so the caller's retry/error path handles it.
        """
        text = result.get("result")
        if not isinstance(text, str):
            raise RuntimeError(
                f"claude CLI result field is {type(text).__name__}, expected str: "
                f"{str(text)[:200]!r}"
            )
        return text

    # ---------- BaseLLM --------------------------------------------------------

    def complete_json(
        self,
        system: str,
        user: str,
        *,
        response_model: type | None = None,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> dict[str, Any]:
        schema = (
            to_strict_schema(response_model.model_json_schema())
            if response_model is not None
            else None
        )
        result = self._send(
            system, user, web_search=web_search, schema=schema, images=images
        )
        if schema is not None:
            structured = result.get("structured_output")
            if isinstance(structured, dict):
                return structured
            # A requested schema that came back unpopulated means the CLI's
            # structured-output path regressed — recoverable via the text
            # fallback below, but surface it rather than masking it.
            log.warning(
                "claude CLI did not return structured_output for a schema'd "
                "call (got %s); falling back to parsing the text result",
                type(structured).__name__,
            )
        # Schema-less call, or a CLI that didn't populate structured_output:
        # fall back to parsing the text result (caller retries on ValueError).
        return parse_json_loose(self._result_text(result))

    def generate(
        self,
        system: str,
        user: str,
        *,
        web_search: bool = False,
        images: list[ImageData] | None = None,
    ) -> str:
        result = self._send(system, user, web_search=web_search, images=images)
        return self._result_text(result)
