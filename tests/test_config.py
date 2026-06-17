"""Config loader tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from alpha_xtract.config import Config, LLMConfig, load_config


def test_loads_example_config(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    assert isinstance(cfg, Config)
    assert cfg.storage.backend == "sqlite"
    assert cfg.x.use_bookmarks is True
    assert cfg.prompts.report_system.for_category("company_specific").endswith(
        "report_system_company.md"
    )


def test_rejects_no_source_selected(tmp_path: Path, fixture_config_path: Path) -> None:
    # The `x:` block lives in the included pipeline_config.yaml.
    pipeline = fixture_config_path.parent / "pipeline_config.yaml"
    pipeline.write_text(pipeline.read_text().replace("use_bookmarks: true", "use_bookmarks: false"))
    with pytest.raises(ValueError):
        load_config(fixture_config_path)


def test_abs_path_resolves_under_root(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    resolved = cfg.abs_path(cfg.storage.sqlite_path)
    assert resolved.is_absolute()
    assert resolved.parent == cfg.root / "data"


def test_category_dir_mapping(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    assert cfg.category_dir("company_specific").name == "companies"
    assert cfg.category_dir("industry_focused").name == "industries"
    assert cfg.category_dir("global_macro").name == "macro"
    assert cfg.category_dir("event_driven").name == "events"


def test_category_dir_rejects_ignore(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    with pytest.raises(ValueError):
        cfg.category_dir("ignore")


def test_missing_prompt_file_fails_fast(tmp_path: Path, fixture_config_path: Path) -> None:
    # Remove one prompt file to trigger the existence check.
    (fixture_config_path.parent / "prompts" / "markets" / "classify" / "classify_system.md").unlink()
    with pytest.raises(FileNotFoundError):
        load_config(fixture_config_path)


def test_modeling_prompts_not_required_when_disabled(fixture_config_path: Path) -> None:
    # Example config references model_*/review_* prompt files that don't exist
    # in the fixture, but build_excel_model defaults to false so loading passes.
    cfg = load_config(fixture_config_path)
    assert cfg.modeling.build_excel_model is False


def test_modeling_prompts_required_when_enabled(fixture_config_path: Path) -> None:
    # Enable the feature and remove one required modeling prompt; the
    # conditional existence check should trip.
    raw = fixture_config_path.read_text()
    raw = raw.replace("build_excel_model: false", "build_excel_model: true")
    fixture_config_path.write_text(raw)
    (fixture_config_path.parent / "prompts" / "markets" / "model" / "model_system_default.md").unlink()
    with pytest.raises(FileNotFoundError):
        load_config(fixture_config_path)


def test_modeling_python_path_resolved_against_root(
    monkeypatch, tmp_path: Path, fixture_config_path: Path
) -> None:
    # A relative python_path must resolve against the project root (like every
    # other config path), not the process cwd — manual runs may launch from
    # anywhere. Modeling is off in the example config, so the interpreter
    # needn't exist for the load to pass.
    monkeypatch.chdir(tmp_path)
    cfg = load_config(fixture_config_path)
    python = Path(cfg.modeling.python_path)
    assert python.is_absolute()
    assert python == cfg.root / ".venv-modeling" / "bin" / "python"


def test_modeling_missing_python_fails_fast_when_enabled(fixture_config_path: Path) -> None:
    # With modeling enabled, a python_path that doesn't exist must fail at
    # config load — not surface later as an opaque notebook-execution error.
    raw = fixture_config_path.read_text()
    raw = raw.replace("build_excel_model: false", "build_excel_model: true")
    fixture_config_path.write_text(raw)
    with pytest.raises(FileNotFoundError, match="modeling.python_path"):
        load_config(fixture_config_path)


def test_modeling_python_in_app_venv_warns(fixture_config_path: Path, caplog) -> None:
    # Pointing python_path at the app venv works (backward-compat fallback)
    # but should warn — the recommended setup is a dedicated .venv-modeling.
    raw = fixture_config_path.read_text()
    raw = raw.replace("build_excel_model: false", "build_excel_model: true")
    fixture_config_path.write_text(raw)
    # python_path lives in the included pipeline_config.yaml.
    pipeline = fixture_config_path.parent / "pipeline_config.yaml"
    pipeline.write_text(
        pipeline.read_text().replace(
            "python_path: .venv-modeling/bin/python", "python_path: .venv/bin/python"
        )
    )
    app_python = fixture_config_path.parent.parent / ".venv" / "bin" / "python"
    app_python.parent.mkdir(parents=True)
    app_python.touch()
    with caplog.at_level("WARNING"):
        cfg = load_config(fixture_config_path)
    assert cfg.modeling.build_excel_model is True
    assert any(".venv-modeling" in r.getMessage() for r in caplog.records)


def test_blank_user_guidance_loads(fixture_config_path: Path) -> None:
    # A blank `user_guidance:` in YAML parses to None; the loader must coerce
    # it to "" rather than raising a ValidationError. The classifier then
    # falls back to "(none)" downstream.
    raw = fixture_config_path.read_text()
    # Blank the value (drop the literal block + its indented lines).
    raw = re.sub(r"(?m)^  user_guidance:.*(?:\n    .*)*", "  user_guidance:", raw)
    fixture_config_path.write_text(raw)
    cfg = load_config(fixture_config_path)
    assert cfg.classification.user_guidance == ""


def test_media_defaults_off(fixture_config_path: Path) -> None:
    # Image analysis is opt-in; a config without a `media:` block must default
    # to off so existing deployments don't suddenly start fetching images.
    cfg = load_config(fixture_config_path)
    assert cfg.media.analyze_images is False
    assert cfg.media.max_images_per_post == 4


def test_split_config_includes_and_merges(fixture_config_path: Path) -> None:
    # The entry file (run_config.yaml) includes pipeline_config.yaml. Keys from
    # both files must land in one Config, and the `modeling` section — split
    # across both (build_excel_model in run_config, the rest in pipeline) — must
    # deep-merge rather than one file clobbering the other.
    cfg = load_config(fixture_config_path)
    assert cfg.mode == "markets"  # from run_config.yaml
    assert cfg.llm.provider == "anthropic"  # from pipeline_config.yaml
    assert cfg.modeling.build_excel_model is False  # run_config.yaml
    assert cfg.modeling.executor == "bwrap"  # pipeline_config.yaml — merged in


def test_config_with_no_include_loads(fixture_config_path: Path) -> None:
    # Backward-compat: a single flat config file (no `include:`) — the old
    # monolithic shape — still loads.
    import yaml

    run = yaml.safe_load(fixture_config_path.read_text())
    pipeline = yaml.safe_load((fixture_config_path.parent / "pipeline_config.yaml").read_text())
    run.pop("include", None)
    merged = {**pipeline, **run}
    # `modeling` is split across both files — merge that section explicitly so
    # run's on/off switch doesn't clobber pipeline's detail knobs.
    merged["modeling"] = {**pipeline.get("modeling", {}), **run.get("modeling", {})}
    mono = fixture_config_path.parent / "mono.yaml"
    mono.write_text(yaml.safe_dump(merged))
    cfg = load_config(mono)
    assert cfg.llm.provider == "anthropic"
    assert cfg.modeling.build_excel_model is False
    assert cfg.modeling.executor == "bwrap"


def test_missing_include_raises(fixture_config_path: Path) -> None:
    # A bad `include:` target fails loudly, naming the referencing file.
    raw = fixture_config_path.read_text().replace(
        "  - pipeline_config.yaml", "  - does_not_exist.yaml"
    )
    fixture_config_path.write_text(raw)
    with pytest.raises(FileNotFoundError, match="Config include not found"):
        load_config(fixture_config_path)


def test_modeling_defaults(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    assert cfg.modeling.execution_timeout_s == 120
    assert cfg.modeling.memory_limit_mb == 2048
    assert cfg.modeling.execution_retries == 1
    assert cfg.modeling.max_model_runs == 2
    assert cfg.modeling.enable_web_search_for_builder is True
    assert cfg.modeling.enable_web_search_for_reviewer is False
    assert "pandas" in cfg.modeling.allowed_libraries
    assert "openpyxl" in cfg.modeling.allowed_libraries


# ---------- summarize workflow ------------------------------------------------


def test_mode_defaults_to_markets(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    assert cfg.mode == "markets"


def test_summarize_defaults(fixture_config_path: Path) -> None:
    cfg = load_config(fixture_config_path)
    s = cfg.summarize
    assert s.granularity == "all"
    assert s.topic == ""
    assert s.remove_dupes is True
    assert s.include_threads is True
    assert s.max_posts == 50
    assert s.filter_llm is None
    assert s.output_dir == "reports/summaries"
    assert s.state_path == "data/summary_state.json"


def test_blank_topic_coerced_to_empty(fixture_config_path: Path) -> None:
    # `topic:` with no value parses to None — must coerce to "" (no filter),
    # not raise a ValidationError on the str field.
    cfg = load_config(fixture_config_path)
    assert cfg.summarize.topic == ""


def test_mode_summarize_loads_with_prompts(fixture_config_path: Path) -> None:
    # The fixture copies the summarize_*/topic_filter_* prompts, so a config
    # that opts into summarize mode (no topic) validates cleanly.
    raw = fixture_config_path.read_text()
    raw = raw.replace("mode: markets", "mode: summarize")
    fixture_config_path.write_text(raw)
    cfg = load_config(fixture_config_path)
    assert cfg.mode == "summarize"


def test_mode_summarize_requires_summary_prompts(fixture_config_path: Path) -> None:
    raw = fixture_config_path.read_text().replace("mode: markets", "mode: summarize")
    fixture_config_path.write_text(raw)
    (fixture_config_path.parent / "prompts" / "summarize" / "summarize_user_all.md").unlink()
    with pytest.raises(FileNotFoundError, match="summarize_user_all"):
        load_config(fixture_config_path)


def test_topic_filter_prompts_required_only_when_topic_set(
    fixture_config_path: Path,
) -> None:
    # Removing a topic_filter prompt is fine while no topic is configured...
    (fixture_config_path.parent / "prompts" / "summarize" / "topic_filter_system.md").unlink()
    raw = fixture_config_path.read_text().replace("mode: markets", "mode: summarize")
    fixture_config_path.write_text(raw)
    load_config(fixture_config_path)  # no topic -> topic prompts not required

    # ...but required once a topic is set. The summarize block (with topic) is
    # in the included pipeline_config.yaml.
    pipeline = fixture_config_path.parent / "pipeline_config.yaml"
    pipeline.write_text(pipeline.read_text().replace("topic:\n", "topic: AI semis\n"))
    with pytest.raises((FileNotFoundError, ValueError), match="topic_filter"):
        load_config(fixture_config_path)


def test_filter_llm_parses_as_llm_block(fixture_config_path: Path) -> None:
    # summarize.filter_llm lives in the included pipeline_config.yaml; uncomment
    # it there, then load via the run_config.yaml entry file.
    pipeline = fixture_config_path.parent / "pipeline_config.yaml"
    raw = pipeline.read_text().replace(
        "  # filter_llm:\n"
        "  #   provider: anthropic\n"
        "  #   model: claude-haiku-4-5-20251001\n"
        "  #   api_key_env: ANTHROPIC_API_KEY\n"
        "  #   temperature: 0.2\n",
        "  filter_llm:\n"
        "    provider: anthropic\n"
        "    model: claude-haiku-4-5-20251001\n"
        "    temperature: 0.2\n",
    )
    pipeline.write_text(raw)
    cfg = load_config(fixture_config_path)
    assert cfg.summarize.filter_llm is not None
    assert cfg.summarize.filter_llm.model == "claude-haiku-4-5-20251001"


def test_resolve_api_key_for_reads_block_env(monkeypatch) -> None:
    monkeypatch.setenv("FILTER_KEY", "sk-filter")
    cfg = Config.model_validate(
        {
            "x": {"use_bookmarks": True},
            "llm": {"provider": "anthropic", "api_key_env": "ANTHROPIC_API_KEY", "temperature": 0.2},
            "prompts": {
                "classify_system": "config/prompts/markets/classify/classify_system.md",
                "classify_user": "config/prompts/markets/classify/classify_user.md",
                "report_system": {"default": "config/prompts/markets/report/report_system_default.md"},
                "report_user": {"default": "config/prompts/markets/report/report_user_default.md"},
            },
        }
    )
    filter_llm = LLMConfig(provider="anthropic", api_key_env="FILTER_KEY", temperature=0.2)
    assert cfg.resolve_api_key_for(filter_llm) == "sk-filter"
    # claude_code is key-less.
    assert cfg.resolve_api_key_for(LLMConfig(provider="claude_code", temperature=0.2)) == ""
    # Missing env raises with the var name.
    with pytest.raises(RuntimeError, match="MISSING_KEY"):
        cfg.resolve_api_key_for(LLMConfig(api_key_env="MISSING_KEY", temperature=0.2))


def test_modeling_rejects_renamed_repair_key(fixture_config_path: Path) -> None:
    """An old config carrying review_repair_attempts must fail loudly with the
    rename mapping — silently ignoring it would silently change repair
    behavior (Pydantic drops unknown keys by default)."""
    # The modeling detail knobs (incl. max_model_runs) are in pipeline_config.yaml.
    pipeline = fixture_config_path.parent / "pipeline_config.yaml"
    text = pipeline.read_text(encoding="utf-8")
    text = text.replace("max_model_runs: 2", "review_repair_attempts: 1")
    assert "review_repair_attempts" in text  # the swap actually happened
    pipeline.write_text(text, encoding="utf-8")
    with pytest.raises(Exception, match="max_model_runs"):
        load_config(fixture_config_path)
