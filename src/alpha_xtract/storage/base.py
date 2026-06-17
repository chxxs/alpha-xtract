"""Storage interface that both SQLite and JSON backends implement.

Defining the interface in one place keeps the pipeline agnostic to the backend
and makes it cheap to add another store later (e.g. DuckDB, Postgres).
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from alpha_xtract.models import (
    Classification,
    Post,
    PostProcessing,
    ReportMetadata,
    RunRecord,
)


class BaseStore(ABC):
    """Unified interface used by the pipeline."""

    # ---------- posts -----------------------------------------------------

    @abstractmethod
    def save_raw_post(self, post: Post) -> None:
        """Upsert a normalized post row. Safe to call for expansion context too."""

    @abstractmethod
    def get_post(self, post_id: str) -> Post | None:
        ...

    # ---------- dedupe / processing state ---------------------------------

    @abstractmethod
    def has_processed_post(self, post_id: str) -> bool:
        """True when the post has a terminal processing row (classified/reported/skipped/failed)."""

    @abstractmethod
    def mark_processed(self, processing: PostProcessing) -> None:
        """Upsert a PostProcessing row — call this after classification / report / failure."""

    @abstractmethod
    def get_processing(self, post_id: str) -> PostProcessing | None:
        ...

    @abstractmethod
    def list_unprocessed_posts(self) -> list[Post]:
        """Return posts whose processing row is queued or failed.

        Used by --skip-fetch runs to resume crashed runs or retry transient
        failures without hitting the X API. Posts saved only as
        parent/quoted expansion context (no processing row at all) are
        intentionally excluded — they weren't user-curated bookmarks.
        """

    # ---------- classification --------------------------------------------

    @abstractmethod
    def save_classification(self, post_id: str, classification: Classification) -> None:
        ...

    @abstractmethod
    def get_classification(self, post_id: str) -> Classification | None:
        ...

    # ---------- reports ---------------------------------------------------

    @abstractmethod
    def save_report_metadata(self, report: ReportMetadata) -> None:
        ...

    @abstractmethod
    def get_report_by_post_id(self, post_id: str) -> ReportMetadata | None:
        ...

    @abstractmethod
    def list_reports(self) -> list[ReportMetadata]:
        ...

    # ---------- runs ------------------------------------------------------

    @abstractmethod
    def start_run(self, run: RunRecord) -> None:
        ...

    @abstractmethod
    def finish_run(self, run: RunRecord) -> None:
        ...

    # ---------- lifecycle -------------------------------------------------

    def close(self) -> None:  # pragma: no cover - optional hook
        """Release resources. Default no-op; SQLite closes its connection."""
