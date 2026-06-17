"""Unit tests for the model-building integration inside the runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from alpha_xtract.config import Config
from alpha_xtract.model_builder import BuildResult, ExecutionResult
from alpha_xtract.model_reviewer import ReviewResult
from alpha_xtract.models import (
    Author,
    Classification,
    ContextPackage,
    Post,
    ReportMetadata,
)
from alpha_xtract.runner import (
    RunSummary,
    _maybe_build_model,
    _maybe_build_model_stack,
)

# ---------- stubs ------------------------------------------------------------


@dataclass
class _StubBuilder:
    """Records every build() call and returns canned BuildResult objects."""

    results: list[BuildResult]
    calls: list[dict] = field(default_factory=list)

    def build(
        self,
        *,
        analysis_dir: Path,
        ctx: ContextPackage,
        classification: Classification,
        report_body: str,
        review_feedback: str = "",
        prior_notebook: str = "",
    ) -> BuildResult:
        self.calls.append(
            {
                "analysis_dir": analysis_dir,
                "review_feedback": review_feedback,
                "prior_notebook": prior_notebook,
                "post_id": ctx.post.post_id,
                "category": classification.category,
            }
        )
        return self.results.pop(0)


@dataclass
class _StubReviewer:
    results: list[ReviewResult]
    calls: list[dict] = field(default_factory=list)

    def review(
        self,
        *,
        analysis_dir: Path,
        classification: Classification,
        report_body: str,
        build: BuildResult,
    ) -> ReviewResult:
        self.calls.append(
            {
                "post_id": None,  # unused
                "build_ok": build.ok,
            }
        )
        return self.results.pop(0)


# ---------- fixtures ---------------------------------------------------------


def _make_ctx() -> ContextPackage:
    post = Post(
        post_id="100",
        author=Author(id="u1", username="someone"),
        created_at="2026-04-22T00:00:00Z",
        text="A markets post.",
    )
    return ContextPackage(post=post)


def _classification(needs_model: bool = True, category: str = "company_specific") -> Classification:
    return Classification(
        markets_related=True,
        write_report=True,
        category=category,
        tickers=["NVDA"],
        report_title="Title",
        report_slug="title",
        needs_model=needs_model,
    )


def _make_report(analysis_dir: Path, cfg: Config) -> ReportMetadata:
    """Write a stub report.md and return ReportMetadata pointing at it.

    The `analysis_dir` must live under `cfg.root` so ReportMetadata.file_path
    can be expressed relative to it — that's the invariant the runner relies on.
    """
    analysis_dir.mkdir(parents=True, exist_ok=True)
    report_file = analysis_dir / cfg.output.report_filename
    report_file.write_text("## Thesis\nBuy NVDA.\n", encoding="utf-8")
    return ReportMetadata(
        report_id="r1",
        post_id="100",
        category="company_specific",
        primary_topic="NVDA",
        title="Title",
        summary="Summary",
        file_path=report_file.relative_to(cfg.root).as_posix(),
    )


def _ok_build(analysis_dir: Path) -> BuildResult:
    return BuildResult(
        ok=True,
        notebook_path=analysis_dir / "model.ipynb",
        xlsx_path=analysis_dir / "model.xlsx",
        log_path=None,
        execution=ExecutionResult(ok=True, stdout="ok", stderr=""),
    )


def _failed_build(analysis_dir: Path, error: str = "boom") -> BuildResult:
    return BuildResult(
        ok=False,
        notebook_path=analysis_dir / "model.ipynb",
        xlsx_path=analysis_dir / "model.xlsx",
        log_path=None,
        execution=ExecutionResult(ok=False, stdout="", stderr=error),
        error=error,
    )


def _review(grade: str, needs_rework: bool, repair: str = "") -> ReviewResult:
    return ReviewResult(
        ok=True,
        grade=grade,
        needs_rework=needs_rework,
        summary="s",
        coverage=[],
        smart_points=[],
        design_flaws=[],
        calc_errors=[],
        repair_guidance=repair,
        markdown_body="## Summary\nfine\n",
        review_path=Path("/tmp/review.md"),
    )


# ---------- _maybe_build_model_stack ----------------------------------------


def test_stack_returns_none_when_disabled(cfg: Config):
    cfg.modeling.build_excel_model = False
    b, r = _maybe_build_model_stack(llm=object(), cfg=cfg)
    assert b is None and r is None


def test_stack_returns_none_when_no_llm(cfg: Config):
    cfg.modeling.build_excel_model = True
    b, r = _maybe_build_model_stack(llm=None, cfg=cfg)
    assert b is None and r is None


def test_stack_returns_none_when_init_raises(cfg: Config):
    """If prompts are wired on but files are missing, we keep the run alive."""
    cfg.modeling.build_excel_model = True
    cfg.prompts.model_system = None  # ModelBuilder will raise BuilderError
    b, r = _maybe_build_model_stack(llm=object(), cfg=cfg)
    assert b is None and r is None


# ---------- _maybe_build_model ----------------------------------------------


def test_maybe_build_skips_when_builder_none(cfg: Config):
    summary = RunSummary()
    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(cfg.root / "reports" / "a", cfg),
        cfg=cfg,
        builder=None,
        reviewer=None,
        summary=summary,
    )
    assert summary.notes == []


def test_maybe_build_skips_when_needs_model_false(cfg: Config):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[_review("pass", False)])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(needs_model=False),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert builder.calls == []
    assert reviewer.calls == []
    assert summary.notes == []


def test_maybe_build_skips_category_not_in_eligible(cfg: Config):
    cfg.modeling.build_excel_model = True
    cfg.modeling.eligible_categories = ["global_macro"]
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[_review("pass", False)])

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(category="company_specific"),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=RunSummary(),
    )
    assert builder.calls == []


def test_maybe_build_pass_grade_no_rebuild(cfg: Config):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[_review("pass", False)])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 1
    assert len(reviewer.calls) == 1
    assert "model:pass 100" in summary.notes


def test_maybe_build_needs_rework_triggers_repair_and_final_review(
    cfg: Config, tmp_path: Path
):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(
        results=[_ok_build(analysis_dir), _ok_build(analysis_dir)]
    )
    reviewer = _StubReviewer(
        results=[
            _review("needs_rework", True, repair="fix WACC reference"),
            _review("pass", False),
        ]
    )
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    # Two builds, two reviews — every build is reviewed, including the repair.
    assert len(builder.calls) == 2
    assert len(reviewer.calls) == 2
    # First call has empty feedback, second has the repair guidance.
    assert builder.calls[0]["review_feedback"] == ""
    assert builder.calls[1]["review_feedback"] == "fix WACC reference"
    assert "model:r1:needs_rework 100" in summary.notes
    # The final verdict is the last model note, in the bare model:<grade> shape.
    assert summary.notes[-1] == "model:pass 100"


def test_maybe_build_stops_at_max_model_runs(cfg: Config):
    """Cap exhausted while still needs_rework: stop, but the last build is
    still reviewed so the persisted verdict matches the shipped workbook."""
    cfg.modeling.build_excel_model = True
    cfg.modeling.max_model_runs = 2
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(
        results=[_ok_build(analysis_dir), _ok_build(analysis_dir)]
    )
    reviewer = _StubReviewer(
        results=[
            _review("needs_rework", True, repair="x"),
            _review("needs_rework", True, repair="y"),
        ]
    )
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 2  # no third build past the cap
    assert len(reviewer.calls) == 2
    assert summary.notes[-1] == "model:needs_rework 100"


def test_maybe_build_single_run_never_repairs(cfg: Config):
    cfg.modeling.build_excel_model = True
    cfg.modeling.max_model_runs = 1
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[_review("needs_rework", True, repair="x")])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 1
    assert len(reviewer.calls) == 1
    assert summary.notes == ["model:needs_rework 100"]


def test_maybe_build_repair_failure_logs_note(cfg: Config):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(
        results=[_ok_build(analysis_dir), _failed_build(analysis_dir)]
    )
    reviewer = _StubReviewer(
        results=[_review("needs_rework", True, repair="x")]
    )
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert "model:r1:needs_rework 100" in summary.notes
    assert "model:repair-failed 100" in summary.notes
    assert len(reviewer.calls) == 1  # nothing to review after the failed repair
    # The restored workbook's verdict is the standing one — re-emitted as the
    # final graded note so the manual narrator shows the review preview (M1).
    assert summary.notes[-1] == "model:needs_rework 100"


def test_maybe_build_failed_repair_restores_prior_artifacts(cfg: Config):
    """A failed repair build must not leave a clobbered notebook / partially
    rewritten workbook / failed-repair log next to the persisted (run-1)
    review. The run-1 build was clean (no model.log), so the log the failed
    repair wrote must be deleted, not kept."""
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    report = _make_report(analysis_dir, cfg)
    xlsx = analysis_dir / cfg.modeling.xlsx_filename
    notebook = analysis_dir / cfg.modeling.notebook_filename
    log_file = analysis_dir / cfg.modeling.log_filename
    xlsx.write_bytes(b"GOOD-XLSX")
    notebook.write_text('{"good": true}', encoding="utf-8")

    @dataclass
    class _ClobberingBuilder(_StubBuilder):
        """The failing repair overwrites the artifacts before erroring, like a
        real notebook that dies mid-write."""

        def build(self, **kwargs) -> BuildResult:
            result = super().build(**kwargs)
            if not result.ok:
                xlsx.write_bytes(b"PARTIAL-GARBAGE")
                notebook.write_text('{"broken": true}', encoding="utf-8")
                log_file.write_text("failed repair stderr", encoding="utf-8")
            return result

    builder = _ClobberingBuilder(
        results=[_ok_build(analysis_dir), _failed_build(analysis_dir)]
    )
    reviewer = _StubReviewer(results=[_review("needs_rework", True, repair="x")])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=report,
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert "model:repair-failed 100" in summary.notes
    assert xlsx.read_bytes() == b"GOOD-XLSX"
    assert notebook.read_text(encoding="utf-8") == '{"good": true}'
    assert not log_file.exists(), "failed-repair log must not outlive the restore"


def test_maybe_build_failed_repair_restores_preexisting_log(cfg: Config):
    """When run 1 produced a model.log (its build had stderr), a failed repair
    must restore that log byte-for-byte rather than keep the repair's log."""
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    report = _make_report(analysis_dir, cfg)
    xlsx = analysis_dir / cfg.modeling.xlsx_filename
    notebook = analysis_dir / cfg.modeling.notebook_filename
    log_file = analysis_dir / cfg.modeling.log_filename
    xlsx.write_bytes(b"GOOD-XLSX")
    notebook.write_text('{"good": true}', encoding="utf-8")
    log_file.write_text("run-1 warnings", encoding="utf-8")

    @dataclass
    class _ClobberingBuilder(_StubBuilder):
        def build(self, **kwargs) -> BuildResult:
            result = super().build(**kwargs)
            if not result.ok:
                log_file.write_text("failed repair stderr", encoding="utf-8")
            return result

    builder = _ClobberingBuilder(
        results=[_ok_build(analysis_dir), _failed_build(analysis_dir)]
    )
    reviewer = _StubReviewer(results=[_review("needs_rework", True, repair="x")])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=report,
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert "model:repair-failed 100" in summary.notes
    assert log_file.read_text(encoding="utf-8") == "run-1 warnings"


def test_maybe_build_review_failure_after_repair_keeps_repaired_workbook(
    cfg: Config,
):
    """A failed re-review keeps the repaired workbook (it was built to address
    the guidance); the review-failed note flags the stale verdict."""
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    failed_review = ReviewResult(
        ok=False,
        grade="fail",
        needs_rework=False,
        summary="",
        coverage=[],
        smart_points=[],
        design_flaws=[],
        calc_errors=[],
        repair_guidance="",
        markdown_body="",
        review_path=None,
        error="llm boom",
    )
    builder = _StubBuilder(
        results=[_ok_build(analysis_dir), _ok_build(analysis_dir)]
    )
    reviewer = _StubReviewer(
        results=[_review("needs_rework", True, repair="x"), failed_review]
    )
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 2
    assert len(reviewer.calls) == 2
    assert summary.notes[-1] == "model:review-failed 100"
    # No final grade note — there is no usable verdict for the repaired build.
    assert not any(n.startswith("model:fail") for n in summary.notes)


def test_maybe_build_initial_build_failure(cfg: Config):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    builder = _StubBuilder(results=[_failed_build(analysis_dir)])
    reviewer = _StubReviewer(results=[])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 1
    assert reviewer.calls == []
    assert "model:build-failed 100" in summary.notes


def test_maybe_build_review_soft_fail_skips_repair(cfg: Config):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "a"
    failed_review = ReviewResult(
        ok=False,
        grade="fail",
        needs_rework=False,
        summary="",
        coverage=[],
        smart_points=[],
        design_flaws=[],
        calc_errors=[],
        repair_guidance="",
        markdown_body="",
        review_path=None,
        error="llm boom",
    )
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[failed_review])
    summary = RunSummary()

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=summary,
    )
    assert len(builder.calls) == 1
    assert "model:review-failed 100" in summary.notes


def test_maybe_build_uses_report_file_parent_as_analysis_dir(
    cfg: Config, tmp_path: Path
):
    cfg.modeling.build_excel_model = True
    analysis_dir = cfg.root / "reports" / "custom_analysis_folder"
    builder = _StubBuilder(results=[_ok_build(analysis_dir)])
    reviewer = _StubReviewer(results=[_review("pass", False)])

    _maybe_build_model(
        ctx=_make_ctx(),
        classification=_classification(),
        report=_make_report(analysis_dir, cfg),
        cfg=cfg,
        builder=builder,
        reviewer=reviewer,
        summary=RunSummary(),
    )
    assert builder.calls[0]["analysis_dir"] == analysis_dir.resolve() or \
        builder.calls[0]["analysis_dir"] == analysis_dir
