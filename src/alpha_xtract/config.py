"""Configuration loader + schema.

Loads a YAML config file, validates it with Pydantic, and resolves all paths
relative to a `root` (usually the project root). `.env` is loaded on import so
API keys are available via `os.environ`.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

load_dotenv()

log = logging.getLogger(__name__)


# ---------- nested schemas ----------------------------------------------------


class ProjectConfig(BaseModel):
    name: str = "x-bookmarks-research"


class XConfig(BaseModel):
    use_bookmarks: bool = True
    use_folders: bool = False
    folder_ids: list[str] = Field(default_factory=list)
    folder_names: list[str] = Field(default_factory=list)
    max_pages: int = 10
    token_cache_path: str = "data/x_tokens.json"

    @model_validator(mode="after")
    def _must_pick_a_source(self) -> XConfig:
        if not self.use_bookmarks and not self.use_folders:
            raise ValueError("x: must enable at least one of use_bookmarks / use_folders")
        if self.use_folders and not (self.folder_ids or self.folder_names):
            raise ValueError("x.use_folders is true but folder_ids/folder_names are empty")
        return self


class StorageConfig(BaseModel):
    backend: Literal["sqlite", "json"] = "sqlite"
    sqlite_path: str = "data/state.db"
    json_dir: str = "data/json_state"


class OutputConfig(BaseModel):
    reports_dir: str = "reports"
    companies_dir: str = "reports/companies"
    industries_dir: str = "reports/industries"
    macro_dir: str = "reports/macro"
    events_dir: str = "reports/events"
    index_file: str = "reports/index.md"
    analysis_folder_format: str = "{date}__{slug}__{post_id}"
    report_filename: str = "report.md"


class ModelPricing(BaseModel):
    """USD prices per **million** tokens for one model, used for cost tracking.

    Lives here (not in `llm/`) so the llm package keeps importing *from*
    config without a cycle. Built-in defaults are in `llm/pricing.py`;
    `LLMConfig.pricing` overrides/extends them per model id.
    """

    input_usd_per_mtok: float
    output_usd_per_mtok: float
    cache_read_usd_per_mtok: float = 0.0
    cache_write_usd_per_mtok: float = 0.0


class LLMConfig(BaseModel):
    provider: Literal["openai", "anthropic", "gemini", "claude_code"] = "anthropic"
    model: str = "claude-opus-4-8"
    api_key_env: str = "ANTHROPIC_API_KEY"
    # Required, no schema default: the sampling temperature lives in the config
    # file, not duplicated as a code default. Ignored by claude_code (the CLI
    # manages its own sampling).
    temperature: float
    max_tokens: int = 4000
    max_retries: int = 2
    # claude_code only: adaptive-thinking effort for every CLI call. None ⇒
    # the CLI's default. Lower levels cut extended thinking dramatically
    # (measured on opus-4-8: default ≈ 5.6k thinking tokens on a planning
    # prompt, medium ≈ 0.8k, low ≈ 0.35k) — the unbounded default was the
    # cause of 15-20+ minute model-builder calls. Ignored by API providers,
    # which never enable thinking.
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    # Per-model price overrides for usage/cost tracking, keyed by model id.
    # Merged over the built-in table in llm/pricing.py (overrides win). Models
    # found in neither report cost as unknown — tokens are still tracked.
    pricing: dict[str, ModelPricing] = Field(default_factory=dict)


class MediaConfig(BaseModel):
    """Image-attachment handling for the LLM stages.

    When `analyze_images` is true, the pipeline requests photo attachments from
    the X API and passes them (base64-encoded, in-memory only) into the
    classifier and reporter calls alongside the tweet text. Photos are fetched
    fresh from X's public CDN on each run and never written to disk.

    Videos and animated GIFs are deliberately NOT downloaded or analyzed — they
    are only tracked as present so the model knows non-text content existed.
    See CLAUDE.md "Media handling" for the rationale. Only the bookmarked post's
    own photos are analyzed; parent/quoted posts (reloaded from storage) and
    `--skip-fetch` resumes carry no images since media is never persisted.
    """

    analyze_images: bool = False
    # X allows at most 4 photos per post; cap defensively so a malformed payload
    # can't fan out into an unbounded number of image downloads.
    max_images_per_post: int = 4


class PromptSet(BaseModel):
    default: str
    company_specific: str | None = None
    industry_focused: str | None = None
    global_macro: str | None = None
    event_driven: str | None = None

    def for_category(self, category: str) -> str:
        return getattr(self, category, None) or self.default


class PromptsConfig(BaseModel):
    classify_system: str
    classify_user: str
    report_system: PromptSet
    report_user: PromptSet
    # Optional — only required when modeling.build_excel_model is true.
    # Load-time checks validate existence conditionally in load_config.
    model_system: PromptSet | None = None
    model_user: PromptSet | None = None
    review_system: str | None = None
    review_user: str | None = None
    # Optional — only required when the summarize workflow is reachable
    # (mode=summarize, or the `summarize` CLI command). Validated conditionally
    # via require_summarize_prompts. The two topic_filter prompts are needed
    # only when a topic/keyword filter is active.
    summarize_system: str | None = None
    summarize_user_all: str | None = None
    summarize_user_each: str | None = None
    topic_filter_system: str | None = None
    topic_filter_user: str | None = None


class ClassificationConfig(BaseModel):
    allowed_categories: list[str] = Field(
        default_factory=lambda: [
            "company_specific",
            "industry_focused",
            "global_macro",
            "event_driven",
            "ignore",
        ]
    )
    user_guidance: str = ""

    @field_validator("user_guidance", mode="before")
    @classmethod
    def _blank_to_empty(cls, v: object) -> object:
        # A blank YAML value (`user_guidance:`) parses to None. Treat it as
        # "no guidance" rather than letting the str field reject it; the
        # classifier already falls back to "(none)" for an empty string.
        return "" if v is None else v


class ReportingConfig(BaseModel):
    include_front_matter: bool = True
    include_thread_context: bool = True
    custom_research_instructions: str = ""
    include_model_section: bool = True
    custom_model_instructions: str = ""


class SummarizeConfig(BaseModel):
    """Settings for the `summarize` workflow — a lighter sibling of the markets
    pipeline that turns bookmarks into a digest instead of per-post reports.

    Reachable two ways: `mode: summarize` (so `xresearch run` dispatches here) or
    the explicit `xresearch summarize` command. It reuses the same `llm` config,
    bookmark fetch, filters, and thread expansion as the markets pipeline, but
    writes plain markdown digests under `output_dir` and tracks per-bookmark
    state in a standalone JSON file (`state_path`) — it never writes to the
    markets store or `reports/index.md`.
    """

    # "all" -> one combined digest over every selected bookmark (default);
    # "each" -> one summary per bookmark.
    granularity: Literal["all", "each"] = "all"
    # Blank -> no filter (summarize everything selected). Non-empty -> run a
    # lightweight yes/no relevance pass (TopicFilter) on each bookmark's own
    # text and keep only the matches before summarizing.
    topic: str = ""
    output_dir: str = "reports/summaries"
    # Standalone JSON state tracker (NOT the markets store): records which
    # bookmarks have been read into a summary and whether a topic check ran.
    state_path: str = "data/summary_state.json"
    # When true (default), already-summarized bookmarks are skipped on later
    # runs ("don't read in duplicates"); with a topic, same-topic known
    # non-matches are skipped too. See SummaryState for the exact rules.
    remove_dupes: bool = True
    # Expand and include upstream thread context (parent + ancestors) in the
    # summary prompt, mirroring reporting.include_thread_context.
    include_threads: bool = True
    # Hard cap on bookmarks summarized in one run (newest first). The combined
    # "all" call cannot fit an unbounded batch; the runner logs a loud
    # truncation note when the selection exceeds this. Pair with topic/date
    # filters to keep the batch small.
    max_posts: int = Field(default=50, ge=1)
    # Optional cheaper model for the yes/no topic pass. Unset -> reuse the main
    # `llm`. A full provider/model/key block so the filter can run on e.g.
    # Haiku while summaries use Opus.
    filter_llm: LLMConfig | None = None

    @field_validator("topic", mode="before")
    @classmethod
    def _blank_topic_to_empty(cls, v: object) -> object:
        # A blank YAML value (`topic:`) parses to None — treat it as "no filter".
        return "" if v is None else v


class ModelingConfig(BaseModel):
    """Excel-model builder + reviewer stage settings.

    When `build_excel_model` is true AND the classifier flags
    `needs_model=true`, the pipeline invokes the notebook builder after the
    markdown report. The builder emits a Jupyter notebook; the sandbox
    executes it to produce an .xlsx workbook. The reviewer then critiques
    the result; while it flags `needs_rework` (and runs remain), the builder
    reruns with the repair guidance. Every build is reviewed — including the
    last — so `model_review.md` always describes the workbook on disk.
    """

    @model_validator(mode="before")
    @classmethod
    def _reject_renamed_keys(cls, data: object) -> object:
        # Pydantic ignores unknown keys, so an old config carrying the
        # pre-rename knob would silently lose its repair setting — fail
        # loudly with the mapping instead.
        if isinstance(data, dict) and "review_repair_attempts" in data:
            raise ValueError(
                "modeling.review_repair_attempts has been replaced by "
                "modeling.max_model_runs (= repair attempts + 1; every build "
                "is now reviewed, including the last). Update your config: "
                "review_repair_attempts: N  ->  max_model_runs: N+1."
            )
        return data

    build_excel_model: bool = False
    # Libraries the notebook is allowed to import. The validator AST-scans
    # every generated notebook and rejects any top-level import not in this
    # set. Start narrow; expand deliberately.
    allowed_libraries: list[str] = Field(
        default_factory=lambda: [
            "pandas",
            "numpy",
            "openpyxl",
            "xlsxwriter",
            "matplotlib",
            "yfinance",
            "requests",
            "bs4",
            "datetime",
            "math",
            "json",
            "pathlib",
        ]
    )
    # Wall-clock timeout (s) for the notebook process, enforced via
    # subprocess.run(timeout=...).
    execution_timeout_s: int = 120
    # Runtime RAM ceiling (MB) for the sandboxed notebook PROCESS — not the
    # artifact size. Enforced best-effort by wrapping the sandbox in a
    # systemd-run cgroup scope (MemoryMax); see Executor._memory_prefix. A
    # pandas/numpy kernel needs several hundred MB just to import, so keep this
    # generous. 0 disables the cap.
    memory_limit_mb: int = 2048
    # Retries on execution failure (notebook errored) — bounded to keep a
    # bad post from chewing budget. "1" means up to two attempts total.
    execution_retries: int = 1
    # Total builder runs per post, each followed by a review. 1 = build +
    # review, never iterate. 2 (default) = one repair pass guided by the
    # review, then a final review of the repaired workbook. Each extra run
    # costs a full build (~12-15 min at effort=high) plus a review call —
    # set this no higher than 2-3; returns diminish fast.
    max_model_runs: int = Field(default=2, ge=1)
    # Whether to enable provider-native web search on the builder / reviewer
    # LLM calls. Off-by-default for the reviewer so spot-checks stay opt-in.
    enable_web_search_for_builder: bool = True
    enable_web_search_for_reviewer: bool = False
    # Artefact names inside each analysis folder.
    notebook_filename: str = "model.ipynb"
    xlsx_filename: str = "model.xlsx"
    log_filename: str = "model.log"
    review_filename: str = "model_review.md"
    # Categories that get a model when flagged. Empty ⇒ all four report
    # categories (company_specific, industry_focused, global_macro,
    # event_driven) are eligible.
    eligible_categories: list[str] = Field(default_factory=list)
    # Sandbox backend selector. Only `bwrap` is implemented today; the other
    # values reserve the config contract for future executor backends.
    executor: Literal["bwrap", "docker", "nsjail", "sandbox-exec"] = "bwrap"
    # Python interpreter used for notebook execution. Prefer a dedicated
    # modeling venv with Jupyter + data libraries installed.
    python_path: str = ".venv/bin/python"
    # Sandbox binary for the bwrap backend. The resolved binary must exist at
    # runtime or the builder raises.
    sandbox_binary: str = "bwrap"
    # When true, a missing sandbox binary is a hard failure for the modeling
    # stage (the build is skipped with a clear error). When false, the
    # executor runs the notebook WITHOUT isolation — full host access. That
    # is only safe for local dev, so the default is strict.
    require_sandbox: bool = True
    # Extra CLI args appended verbatim after the sandbox binary. Useful for
    # tightening in prod without redeploying code.
    sandbox_extra_args: list[str] = Field(default_factory=list)
    # Binary for the macOS-only Seatbelt backend (executor: sandbox-exec). Blank
    # = opt-out (run without a sandbox prefix), mirroring sandbox_binary. This is
    # a lighter, install-free alternative to bwrap for local macOS dev — see
    # docs/sandboxing.md and the security note in the README before enabling.
    sandbox_exec_binary: str = "sandbox-exec"
    # Whether the sandboxed notebook may reach the network. None (default) =
    # "use the backend default": bwrap keeps network ON (notebooks fetch market
    # data), while the lighter sandbox-exec backend defaults OFF — with no egress
    # a prompt-injected notebook can't exfiltrate anything it manages to read.
    # An explicit true/false always wins (e.g. set true under sandbox-exec when a
    # model genuinely needs live data, accepting the documented risk).
    network_access: bool | None = None


class IndexConfig(BaseModel):
    rebuild_on_each_run: bool = True
    group_by_category: bool = True
    group_by_primary_topic: bool = True
    include_summary: bool = True


class RuntimeConfig(BaseModel):
    log_level: str = "INFO"
    fail_fast: bool = False
    dry_run: bool = False
    skip_fetch: bool = False
    # Runtime-only filters driven by CLI flags. Empty / None = no filter.
    # `usernames` are compared case-insensitively against Post.author.username
    # (with any leading `@` stripped). `since` / `until` are inclusive UTC
    # calendar-day bounds on Post.created_at. `dates` is a whitelist of UTC
    # calendar days and is mutually exclusive with since/until.
    filter_usernames: list[str] = Field(default_factory=list)
    filter_since: str | None = None
    filter_until: str | None = None
    filter_dates: list[str] = Field(default_factory=list)


# ---------- top-level config --------------------------------------------------


class Config(BaseModel):
    # Which workflow `xresearch run` drives. "markets" is the default per-post
    # classify+report pipeline; "summarize" routes `run` to the digest
    # workflow. The explicit `xresearch summarize` command runs the digest
    # regardless of this value.
    mode: Literal["markets", "summarize"] = "markets"
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    x: XConfig
    storage: StorageConfig = Field(default_factory=StorageConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    llm: LLMConfig
    media: MediaConfig = Field(default_factory=MediaConfig)
    prompts: PromptsConfig
    classification: ClassificationConfig = Field(default_factory=ClassificationConfig)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)
    summarize: SummarizeConfig = Field(default_factory=SummarizeConfig)
    modeling: ModelingConfig = Field(default_factory=ModelingConfig)
    index: IndexConfig = Field(default_factory=IndexConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)

    # Not serialized — set after load() so the rest of the app has a root to join against.
    root: Path = Field(default_factory=lambda: Path.cwd(), exclude=True)

    @field_validator("root", mode="before")
    @classmethod
    def _coerce_root(cls, v: str | Path) -> Path:
        return Path(v).resolve()

    # ---------- path helpers -------------------------------------------------

    def abs_path(self, rel: str) -> Path:
        """Resolve a config-relative path to an absolute Path under `root`."""
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p).resolve()

    def reports_root(self) -> Path:
        return self.abs_path(self.output.reports_dir)

    def category_dir(self, category: str) -> Path:
        mapping = {
            "company_specific": self.output.companies_dir,
            "industry_focused": self.output.industries_dir,
            "global_macro": self.output.macro_dir,
            "event_driven": self.output.events_dir,
        }
        rel = mapping.get(category)
        if rel is None:
            raise ValueError(f"No output directory configured for category {category!r}")
        return self.abs_path(rel)

    def resolve_api_key(self) -> str:
        """Resolve the main LLM's API key from its configured env var."""
        return self.resolve_api_key_for(self.llm)

    def resolve_api_key_for(self, llm: LLMConfig) -> str:
        """Resolve the API key for any LLM block (e.g. summarize.filter_llm).

        Mirrors resolve_api_key but works for any LLMConfig, so a separate
        filter model can resolve its own env var. Raises if the env var is
        unset; returns "" for the key-less claude_code provider.
        """
        if llm.provider == "claude_code":
            # Authenticated by the local `claude` CLI login; no key involved.
            return ""
        key = os.environ.get(llm.api_key_env, "")
        if not key:
            raise RuntimeError(
                f"LLM API key env var {llm.api_key_env} is not set. "
                "Add it to your .env and re-run."
            )
        return key


# ---------- loader ------------------------------------------------------------


def _read_yaml(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into `base`, returning a new dict.

    Nested dicts are merged key-by-key; any other value (scalars, lists) is
    replaced wholesale. Used to stitch the split config files together so a
    section like `modeling` can have its on/off switch in run_config.yaml and
    its detail knobs in pipeline_config.yaml.

    Note the wholesale-replace rule means a `null`/`None` override clobbers a
    base section — e.g. a bare `modeling:` line (empty body) in the entry file
    would erase an included `modeling:` block rather than merge into it. That's
    intentional (override wins), but write `modeling:` blocks with content.
    """
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _load_with_includes(path: Path) -> dict:
    """Read a config file and deep-merge any files it `include:`s.

    The config is split across files: a main entry file (run_config.yaml)
    carries an `include:` list of sibling files (e.g. pipeline_config.yaml)
    resolved relative to the entry file's directory. Included files provide the
    base; the entry file's own keys override them.
    """
    data = _read_yaml(path)
    includes = data.pop("include", []) or []
    if isinstance(includes, str):
        includes = [includes]

    merged: dict = {}
    for rel in includes:
        inc_path = (path.parent / rel).resolve()
        if not inc_path.exists():
            raise FileNotFoundError(
                f"Config include not found: {inc_path} (referenced by {path.name})"
            )
        merged = _deep_merge(merged, _read_yaml(inc_path))
    return _deep_merge(merged, data)


def load_config(path: str | Path, root: Path | None = None) -> Config:
    """Load, validate, and return a Config.

    `path` is the main entry file (run_config.yaml); any files it `include:`s
    are deep-merged in. `root` defaults to the parent of the config file's
    parent (i.e. the project directory that contains config/). All relative
    paths in the config are resolved against `root`.
    """
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    data = _load_with_includes(path)

    if root is None:
        # config/run_config.yaml -> project root is two parents up
        root = path.parent.parent

    cfg = Config.model_validate({**data, "root": root})

    # modeling.python_path follows the same root-relative convention as every
    # other config path. Resolve it once here so the notebook executor never
    # depends on the process cwd (cron cd's into the project root; manual runs
    # may launch from anywhere). Deliberately NOT .resolve() — executing the
    # venv's bin/python symlink is what makes Python activate that env.
    python = Path(cfg.modeling.python_path).expanduser()
    if not python.is_absolute():
        python = cfg.root / python
    cfg.modeling.python_path = str(python)

    # Light existence checks for prompt files so we fail fast if the user mis-configures.
    _check_exists(cfg.abs_path(cfg.prompts.classify_system), "prompts.classify_system")
    _check_exists(cfg.abs_path(cfg.prompts.classify_user), "prompts.classify_user")
    _check_exists(cfg.abs_path(cfg.prompts.report_system.default), "prompts.report_system.default")
    _check_exists(cfg.abs_path(cfg.prompts.report_user.default), "prompts.report_user.default")
    # Modeling prompts are only required when the feature is enabled — a
    # config that keeps build_excel_model=false shouldn't need them at all.
    if cfg.modeling.build_excel_model:
        _require_modeling_prompts(cfg)
        _check_modeling_python(cfg)
    # Summarize prompts are required only when `run` would dispatch to the
    # digest workflow. The explicit `summarize` command validates separately
    # (it can enable a topic filter via --topic), so check the topic prompts
    # here only when the config itself sets a topic.
    if cfg.mode == "summarize":
        require_summarize_prompts(cfg, need_topic=bool(cfg.summarize.topic.strip()))
    return cfg


def require_summarize_prompts(cfg: Config, *, need_topic: bool) -> None:
    """Fail fast if the summarize prompts the run needs are missing.

    Called from load_config when mode=summarize, and from the `summarize`
    command (which may turn on the topic filter via --topic). The three summary
    prompts are always required; the two topic_filter prompts only when a
    keyword/topic check will run.
    """
    summary_prompts = {
        "prompts.summarize_system": cfg.prompts.summarize_system,
        "prompts.summarize_user_all": cfg.prompts.summarize_user_all,
        "prompts.summarize_user_each": cfg.prompts.summarize_user_each,
    }
    _require_set_and_exists(cfg, summary_prompts, "the summarize workflow")
    if need_topic:
        topic_prompts = {
            "prompts.topic_filter_system": cfg.prompts.topic_filter_system,
            "prompts.topic_filter_user": cfg.prompts.topic_filter_user,
        }
        _require_set_and_exists(cfg, topic_prompts, "a topic/keyword filter")


def _require_set_and_exists(cfg: Config, named: dict[str, str | None], why: str) -> None:
    unset = [name for name, value in named.items() if value is None]
    if unset:
        raise ValueError(f"{why} requires {', '.join(unset)} to be set in config")
    for name, value in named.items():
        _check_exists(cfg.abs_path(value), name)


def _require_modeling_prompts(cfg: Config) -> None:
    if cfg.prompts.model_system is None:
        raise ValueError("modeling.build_excel_model is true but prompts.model_system is unset")
    if cfg.prompts.model_user is None:
        raise ValueError("modeling.build_excel_model is true but prompts.model_user is unset")
    if cfg.prompts.review_system is None:
        raise ValueError("modeling.build_excel_model is true but prompts.review_system is unset")
    if cfg.prompts.review_user is None:
        raise ValueError("modeling.build_excel_model is true but prompts.review_user is unset")
    _check_exists(cfg.abs_path(cfg.prompts.model_system.default), "prompts.model_system.default")
    _check_exists(cfg.abs_path(cfg.prompts.model_user.default), "prompts.model_user.default")
    _check_exists(cfg.abs_path(cfg.prompts.review_system), "prompts.review_system")
    _check_exists(cfg.abs_path(cfg.prompts.review_user), "prompts.review_user")


def _check_modeling_python(cfg: Config) -> None:
    """Fail fast on a missing modeling interpreter; warn if it's the app venv.

    Called only when build_excel_model is true, after `load_config` has
    resolved python_path to an absolute path. A missing interpreter would
    otherwise surface late as an opaque notebook-execution failure.
    """
    python = Path(cfg.modeling.python_path)
    if not python.exists():
        raise FileNotFoundError(
            f"modeling.python_path interpreter not found: {python}. "
            "Create the modeling environment (see SETUP.md) or fix the path."
        )
    app_venv = cfg.root / ".venv"
    if python == app_venv or app_venv in python.parents:
        log.warning(
            "modeling.python_path points at the app venv (%s); prefer a "
            "dedicated .venv-modeling so modeling dependencies stay out of "
            "the app runtime (see docs/sandboxing.md).",
            python,
        )


def _check_exists(p: Path, label: str) -> None:
    if not p.exists():
        raise FileNotFoundError(f"{label} file not found: {p}")
