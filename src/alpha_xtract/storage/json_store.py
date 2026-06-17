"""JSON-file-backed store — useful for total file-based transparency.

Layout under `root`:
    posts/{post_id}.json
    classifications/{post_id}.json
    reports/reports_index.json
    processed_posts.json   (map post_id -> PostProcessing)
    runs.json              (list of RunRecord)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from alpha_xtract.models import (
    Classification,
    Post,
    PostProcessing,
    ReportMetadata,
    RunRecord,
)
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.utils.files import atomic_write_text


class JsonStore(BaseStore):
    def __init__(self, root: Path):
        self.root = Path(root)
        self.posts_dir = self.root / "posts"
        self.classifications_dir = self.root / "classifications"
        self.reports_dir = self.root / "reports"
        self.processed_file = self.root / "processed_posts.json"
        self.runs_file = self.root / "runs.json"
        self.reports_index = self.reports_dir / "reports_index.json"

        for d in (self.posts_dir, self.classifications_dir, self.reports_dir):
            d.mkdir(parents=True, exist_ok=True)
        for f in (self.processed_file, self.runs_file, self.reports_index):
            if not f.exists():
                atomic_write_text(f, "{}" if f is self.processed_file else "[]")

    # ---------- helpers ---------------------------------------------------

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return default

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))

    def _upsert_list_row(self, path: Path, key: str, row: dict) -> None:
        """Replace-or-append a row in a JSON list keyed by `key` (e.g. 'report_id')."""
        data: list[dict] = self._read_json(path, [])
        data = [r for r in data if r.get(key) != row.get(key)]
        data.append(row)
        self._write_json(path, data)

    # ---------- posts -----------------------------------------------------

    def save_raw_post(self, post: Post) -> None:
        # Read-merge-write to mirror the SQLite ON CONFLICT semantics: a re-save
        # (re-fetched bookmark, or the post reappearing as expansion context)
        # must keep the original first-seen `inserted_at` and must not wipe a
        # previously-known source folder with a context save's None.
        path = self.posts_dir / f"{post.post_id}.json"
        data = post.model_dump()
        existing = self._read_json(path, None) if path.exists() else None
        if existing:
            data["inserted_at"] = existing.get("inserted_at", data["inserted_at"])
            for field in ("source_folder", "source_folder_id"):
                if data.get(field) is None:
                    data[field] = existing.get(field)
        self._write_json(path, data)

    def get_post(self, post_id: str) -> Post | None:
        path = self.posts_dir / f"{post_id}.json"
        if not path.exists():
            return None
        return Post.model_validate(self._read_json(path, {}))

    # ---------- processing ------------------------------------------------

    def has_processed_post(self, post_id: str) -> bool:
        data: dict[str, dict] = self._read_json(self.processed_file, {})
        row = data.get(post_id)
        return bool(row and row.get("status") != "queued")

    def mark_processed(self, processing: PostProcessing) -> None:
        data: dict[str, dict] = self._read_json(self.processed_file, {})
        data[processing.post_id] = processing.model_dump()
        self._write_json(self.processed_file, data)

    def get_processing(self, post_id: str) -> PostProcessing | None:
        data: dict[str, dict] = self._read_json(self.processed_file, {})
        row = data.get(post_id)
        return PostProcessing.model_validate(row) if row else None

    def list_unprocessed_posts(self) -> list[Post]:
        processed: dict[str, dict] = self._read_json(self.processed_file, {})
        wanted_ids = [
            pid for pid, row in processed.items()
            if row.get("status") in ("queued", "failed")
        ]
        posts: list[Post] = []
        for pid in wanted_ids:
            post = self.get_post(pid)
            if post is not None:
                posts.append(post)
        # Mirror the SQLite backend: oldest-first by inserted_at so retries run
        # in insertion order.
        posts.sort(key=lambda p: p.inserted_at)
        return posts

    # ---------- classification --------------------------------------------

    def save_classification(self, post_id: str, classification: Classification) -> None:
        self._write_json(
            self.classifications_dir / f"{post_id}.json",
            classification.model_dump(),
        )

    def get_classification(self, post_id: str) -> Classification | None:
        path = self.classifications_dir / f"{post_id}.json"
        if not path.exists():
            return None
        return Classification.model_validate(self._read_json(path, {}))

    # ---------- reports ---------------------------------------------------

    def save_report_metadata(self, report: ReportMetadata) -> None:
        self._upsert_list_row(self.reports_index, "report_id", report.model_dump())

    def get_report_by_post_id(self, post_id: str) -> ReportMetadata | None:
        data: list[dict] = self._read_json(self.reports_index, [])
        for row in data:
            if row.get("post_id") == post_id:
                return ReportMetadata.model_validate(row)
        return None

    def list_reports(self) -> list[ReportMetadata]:
        data: list[dict] = self._read_json(self.reports_index, [])
        return [ReportMetadata.model_validate(r) for r in data]

    # ---------- runs ------------------------------------------------------

    def start_run(self, run: RunRecord) -> None:
        # Mirror SQLite: on a duplicate run_id only refresh started_at + status,
        # preserving any counts already recorded (don't clobber the whole row).
        data: list[dict] = self._read_json(self.runs_file, [])
        for row in data:
            if row.get("run_id") == run.run_id:
                row["started_at"] = run.started_at
                row["status"] = run.status
                break
        else:
            data.append(run.model_dump())
        self._write_json(self.runs_file, data)

    def finish_run(self, run: RunRecord) -> None:
        # Shallow-merge semantics so partial updates from start_run are preserved.
        data: list[dict] = self._read_json(self.runs_file, [])
        for row in data:
            if row.get("run_id") == run.run_id:
                row.update(run.model_dump())
                break
        else:
            data.append(run.model_dump())
        self._write_json(self.runs_file, data)
