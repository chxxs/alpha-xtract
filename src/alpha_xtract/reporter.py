"""LLM report generator + markdown writer.

For each bookmark where `classification.write_report` is True:
  1. Load default + category-specific system prompt files and the user prompt.
  2. Render the user prompt with post text, expanded context, classification,
     and user-configured research / model instructions.
  3. Call the LLM for a markdown body.
  4. Wrap it in a markdown shell that adds front matter + consistent section
     headings, and write to the per-analysis folder.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from alpha_xtract.config import Config
from alpha_xtract.llm.base import BaseLLM
from alpha_xtract.models import Classification, ContextPackage, ReportMetadata
from alpha_xtract.utils.dates import date_stamp, iso_utc
from alpha_xtract.utils.files import atomic_write_text, ensure_dir, read_text, slugify
from alpha_xtract.utils.hashing import report_id_for
from alpha_xtract.utils.markdown import front_matter
from alpha_xtract.utils.retries import max_attempts_from, with_retries

log = logging.getLogger(__name__)


class ReportError(RuntimeError):
    ...


class Reporter:
    # Categories routed through the reporter. "ignore" is excluded — the runner
    # skips those before they reach `generate_report`.
    _REPORT_CATEGORIES = ("company_specific", "industry_focused", "global_macro", "event_driven")

    def __init__(self, llm: BaseLLM, cfg: Config):
        self.llm = llm
        self.cfg = cfg
        # Cache prompt contents once so retries don't re-read from disk. System
        # prompts layer category-specific guidance on top of the default rules.
        self._system_prompts: dict[str, str] = {}
        self._user_templates: dict[str, str] = {}
        default_system_path = cfg.abs_path(cfg.prompts.report_system.default)
        default_system = read_text(default_system_path).strip()
        for category in self._REPORT_CATEGORIES:
            category_system_path = cfg.abs_path(
                cfg.prompts.report_system.for_category(category)
            )
            if category_system_path == default_system_path:
                self._system_prompts[category] = default_system
            else:
                category_system = read_text(category_system_path).strip()
                self._system_prompts[category] = f"{default_system}\n\n{category_system}"
            self._user_templates[category] = read_text(
                cfg.abs_path(cfg.prompts.report_user.for_category(category))
            )

    # ---------- public API ------------------------------------------------

    def generate_report(
        self,
        ctx: ContextPackage,
        classification: Classification,
    ) -> ReportMetadata:
        """Generate the markdown file on disk and return its metadata."""
        max_attempts = max_attempts_from(self.cfg.llm.max_retries)
        try:
            # Reporter retries on any Exception — transport errors from the LLM
            # provider SDKs aren't always Value/RuntimeError subclasses. The
            # except clause must match this scope, otherwise provider-specific
            # errors (e.g. openai.APIError) bypass ReportError wrapping and
            # propagate up the stack, killing the whole run.
            llm_body = with_retries(
                lambda: self._invoke_llm(ctx, classification),
                max_attempts=max_attempts,
                exc_types=(Exception,),
            )
        except Exception as e:
            raise ReportError(
                f"Report generation failed after {max_attempts} attempts: {e}"
            ) from e

        return self._write_to_disk(ctx, classification, llm_body)

    # ---------- LLM -------------------------------------------------------

    def _invoke_llm(self, ctx: ContextPackage, cls: Classification) -> str:
        # Fall back to company_specific (a report category) if a classifier ever
        # hands us an unexpected value — the runner already filters "ignore".
        system = self._system_prompts.get(cls.category, self._system_prompts["company_specific"])
        user_tmpl = self._user_templates.get(cls.category, self._user_templates["company_specific"])
        user = user_tmpl.format(
            context_block=ctx.to_prompt_block(
                include_thread=self.cfg.reporting.include_thread_context
            ),
            category=cls.category,
            primary_topic=cls.primary_topic(),
            tickers=", ".join(cls.tickers) or "(none)",
            industries=", ".join(cls.industries) or "(none)",
            macro_topics=", ".join(cls.macro_topics) or "(none)",
            event_type=cls.event_type or "(none)",
            tweet_summary=cls.tweet_summary,
            report_title=cls.report_title,
            custom_research_instructions=self.cfg.reporting.custom_research_instructions or "(none)",
            custom_model_instructions=self.cfg.reporting.custom_model_instructions or "(none)",
            include_model_section="yes" if self.cfg.reporting.include_model_section else "no",
        )
        body = self.llm.generate(system, user, images=ctx.images or None).strip()
        if not body:
            raise RuntimeError("LLM returned an empty report body")
        return body

    # ---------- disk ------------------------------------------------------

    def _write_to_disk(
        self,
        ctx: ContextPackage,
        cls: Classification,
        llm_body: str,
    ) -> ReportMetadata:
        # Folder structure: <category_dir>/<primary_topic>/<date>__<slug>__<postid>/
        slug = cls.report_slug or slugify(cls.report_title or ctx.post.post_id)
        date = date_stamp()
        primary_topic = cls.primary_topic()
        category_dir = self.cfg.category_dir(cls.category)
        topic_dir = ensure_dir(category_dir / slugify(primary_topic, max_len=40))
        # Slugify post_id so an unusual id (e.g. with punctuation from a future
        # API change) can never produce a path-traversal or invalid folder name.
        analysis_folder_name = self.cfg.output.analysis_folder_format.format(
            date=date, slug=slug, post_id=slugify(ctx.post.post_id, max_len=32)
        )
        analysis_dir = ensure_dir(topic_dir / analysis_folder_name)
        file_path = analysis_dir / self.cfg.output.report_filename

        rendered = self._render_template(ctx, cls, llm_body)
        atomic_write_text(file_path, rendered)

        rel_path = file_path.relative_to(self.cfg.root).as_posix()
        log.info("Wrote report: %s", rel_path)

        return ReportMetadata(
            report_id=report_id_for(ctx.post.post_id, slug),
            post_id=ctx.post.post_id,
            category=cls.category,
            primary_topic=primary_topic,
            title=cls.report_title or "Untitled",
            summary=cls.index_summary or cls.tweet_summary,
            file_path=rel_path,
            source_folder=ctx.post.source_folder,
        )

    def _render_template(
        self,
        ctx: ContextPackage,
        cls: Classification,
        llm_body: str,
    ) -> str:
        """Wrap the LLM body in the report shell: front matter, title, appendix, footer."""
        thread_context = ctx.to_prompt_block(
            include_thread=self.cfg.reporting.include_thread_context
        )
        out = ""
        if self.cfg.reporting.include_front_matter:
            out += front_matter(_front_matter_for(ctx, cls, self.cfg)) + "\n"
        out += f"# {cls.report_title or 'Untitled'}\n\n"
        out += llm_body.rstrip("\n") + "\n"
        if thread_context and thread_context.strip():
            # A raw post that contains ``` would prematurely close a fixed
            # triple-backtick appendix fence; size the fence to escape it.
            fence = _backtick_fence_for(thread_context)
            out += (
                "\n---\n\n"
                "## Appendix: Raw Source Context\n\n"
                "<details>\n"
                "<summary>Expand raw post and thread text (verbatim)</summary>\n\n"
                f"{fence}\n{thread_context}\n{fence}\n\n"
                "</details>\n"
            )
        out += f"\n---\n_Generated by alpha-xtract on {iso_utc(datetime.now(timezone.utc))}._\n"
        return out


def _backtick_fence_for(text: str) -> str:
    """Return a backtick fence longer than the longest backtick run in `text`.

    CommonMark requires the closing fence to have at least as many backticks
    as the opening one; choosing `max_run + 1` guarantees an embedded fence
    can't close ours prematurely. Minimum of 3 for readability.
    """
    longest = 0
    current = 0
    for ch in text or "":
        if ch == "`":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return "`" * max(3, longest + 1)


def _front_matter_for(
    ctx: ContextPackage, cls: Classification, cfg: Config
) -> dict[str, Any]:
    return {
        "post_id": ctx.post.post_id,
        "category": cls.category,
        "primary_topic": cls.primary_topic(),
        "tickers": cls.tickers,
        "industries": cls.industries,
        "macro_topics": cls.macro_topics,
        "event_type": cls.event_type,
        "source_folder": ctx.post.source_folder,
        "author_username": ctx.post.author.username,
        "created_at": ctx.post.created_at,
        "report_generated_at": iso_utc(),
    }
