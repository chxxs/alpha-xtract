"""SQLite-backed store (default)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from alpha_xtract.models import (
    Author,
    Classification,
    Post,
    PostProcessing,
    ReportMetadata,
    RunRecord,
)
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.utils.dates import iso_utc


class SqliteStore(BaseStore):
    """Single-file SQLite store. Thread-safe via `check_same_thread=False`."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._ensure_schema()
        self._migrate()

    # ---------- schema ----------------------------------------------------

    def _ensure_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    post_id TEXT PRIMARY KEY,
                    author_id TEXT,
                    author_username TEXT,
                    author_name TEXT,
                    author_verified INTEGER,
                    author_description TEXT,
                    created_at TEXT,
                    text TEXT,
                    article_title TEXT,
                    article_excerpt TEXT,
                    raw_json TEXT,
                    source_folder TEXT,
                    source_folder_id TEXT,
                    quoted_post_id TEXT,
                    parent_post_id TEXT,
                    retweeted_post_id TEXT,
                    referenced_tweet_ids TEXT,
                    conversation_id TEXT,
                    inserted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS post_processing (
                    post_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    markets_related INTEGER,
                    write_report INTEGER,
                    category TEXT,
                    primary_topic TEXT,
                    report_slug TEXT,
                    last_error TEXT,
                    processed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS classifications (
                    post_id TEXT PRIMARY KEY,
                    classification_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reports (
                    report_id TEXT PRIMARY KEY,
                    post_id TEXT NOT NULL UNIQUE,
                    category TEXT,
                    primary_topic TEXT,
                    title TEXT,
                    summary TEXT,
                    file_path TEXT,
                    source_folder TEXT,
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT,
                    finished_at TEXT,
                    status TEXT,
                    posts_fetched INTEGER,
                    posts_new INTEGER,
                    posts_reported INTEGER,
                    notes TEXT,
                    llm_calls INTEGER,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER,
                    cost_usd REAL
                );

                CREATE INDEX IF NOT EXISTS idx_reports_category ON reports(category);
                CREATE INDEX IF NOT EXISTS idx_reports_topic ON reports(primary_topic);
                CREATE INDEX IF NOT EXISTS idx_posts_conversation ON posts(conversation_id);
                """
            )

    def _migrate(self) -> None:
        """Patch a pre-existing DB up to the current schema.

        `CREATE TABLE IF NOT EXISTS` never alters a table that already exists,
        so columns added after a DB was first created must be applied here.
        Every step is idempotent (guarded on the live `PRAGMA table_info`), so
        this is safe to run on every open. Existing rows get NULL/empty for the
        new author and referenced-id columns; there is no backfill, so they
        populate going forward as posts are re-saved. The author sub-fields are
        unrecoverable (`raw_json` holds the bare tweet object, not
        `includes.users`), but note that `referenced_tweet_ids` IS recoverable
        from `raw_json['referenced_tweets']` for historical reply/quote rows —
        those rows read back `[]` until re-saved (the parent/quoted relations
        themselves are still carried by the separate columns).
        """
        with self._conn:
            post_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(posts)")}
            for col, ddl in (
                ("author_name", "author_name TEXT"),
                ("author_verified", "author_verified INTEGER"),
                ("author_description", "author_description TEXT"),
                ("referenced_tweet_ids", "referenced_tweet_ids TEXT"),
                ("article_title", "article_title TEXT"),
                ("article_excerpt", "article_excerpt TEXT"),
                ("retweeted_post_id", "retweeted_post_id TEXT"),
            ):
                if col not in post_cols:
                    self._conn.execute(f"ALTER TABLE posts ADD COLUMN {ddl}")

            # Backfill retweeted_post_id from raw_json for rows saved before the
            # column existed — unlike the author sub-fields this IS recoverable,
            # and without it a pre-feature queued RT wrapper could never redirect
            # to its original. The LIKE filter keeps the every-open scan cheap;
            # backfilled rows stop matching (idempotent), and rows whose raw_json
            # merely contains the word "retweeted" re-scan but never update.
            rows = self._conn.execute(
                "SELECT post_id, raw_json FROM posts "
                "WHERE retweeted_post_id IS NULL AND raw_json LIKE '%\"retweeted\"%'"
            ).fetchall()
            for r in rows:
                try:
                    refs = json.loads(r["raw_json"] or "{}").get("referenced_tweets") or []
                except (json.JSONDecodeError, TypeError):
                    continue
                rt_id = next(
                    (x.get("id") for x in refs if x.get("type") == "retweeted" and x.get("id")),
                    None,
                )
                if rt_id:
                    self._conn.execute(
                        "UPDATE posts SET retweeted_post_id = ? WHERE post_id = ?",
                        (str(rt_id), r["post_id"]),
                    )

            cls_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(classifications)")
            }
            if "created_at" in cls_cols:
                # Write-only column that nothing read back; dropped for parity
                # with the JSON store. Requires SQLite >= 3.35 (DROP COLUMN).
                self._conn.execute("ALTER TABLE classifications DROP COLUMN created_at")

            # LLM usage/cost columns on runs. Pre-existing rows read NULL —
            # there is no backfill (the usage was never captured).
            run_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(runs)")}
            for col, ddl in (
                ("llm_calls", "llm_calls INTEGER"),
                ("input_tokens", "input_tokens INTEGER"),
                ("output_tokens", "output_tokens INTEGER"),
                ("cache_read_tokens", "cache_read_tokens INTEGER"),
                ("cache_write_tokens", "cache_write_tokens INTEGER"),
                ("cost_usd", "cost_usd REAL"),
            ):
                if col not in run_cols:
                    self._conn.execute(f"ALTER TABLE runs ADD COLUMN {ddl}")

    # ---------- posts -----------------------------------------------------

    def save_raw_post(self, post: Post) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO posts (
                    post_id, author_id, author_username, author_name, author_verified,
                    author_description, created_at, text, article_title, article_excerpt,
                    raw_json, source_folder, source_folder_id, quoted_post_id, parent_post_id,
                    retweeted_post_id, referenced_tweet_ids, conversation_id, inserted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(post_id) DO UPDATE SET
                    author_id = excluded.author_id,
                    author_username = excluded.author_username,
                    author_name = excluded.author_name,
                    author_verified = excluded.author_verified,
                    author_description = excluded.author_description,
                    created_at = excluded.created_at,
                    text = excluded.text,
                    article_title = excluded.article_title,
                    article_excerpt = excluded.article_excerpt,
                    raw_json = excluded.raw_json,
                    source_folder = COALESCE(excluded.source_folder, posts.source_folder),
                    source_folder_id = COALESCE(excluded.source_folder_id, posts.source_folder_id),
                    quoted_post_id = excluded.quoted_post_id,
                    parent_post_id = excluded.parent_post_id,
                    retweeted_post_id = excluded.retweeted_post_id,
                    referenced_tweet_ids = excluded.referenced_tweet_ids,
                    conversation_id = excluded.conversation_id
                """,
                (
                    post.post_id,
                    post.author.id,
                    post.author.username,
                    post.author.name,
                    _as_int(post.author.verified),
                    post.author.description,
                    post.created_at,
                    post.text,
                    post.article_title,
                    post.article_excerpt,
                    json.dumps(post.raw_json, ensure_ascii=False),
                    post.source_folder,
                    post.source_folder_id,
                    post.quoted_post_id,
                    post.parent_post_id,
                    post.retweeted_post_id,
                    json.dumps(post.referenced_tweet_ids, ensure_ascii=False),
                    post.conversation_id,
                    post.inserted_at,
                ),
            )

    def get_post(self, post_id: str) -> Post | None:
        row = self._conn.execute(
            "SELECT * FROM posts WHERE post_id = ?", (post_id,)
        ).fetchone()
        return _row_to_post(row) if row else None

    # ---------- processing -------------------------------------------------

    def has_processed_post(self, post_id: str) -> bool:
        row = self._conn.execute(
            "SELECT status FROM post_processing WHERE post_id = ?", (post_id,)
        ).fetchone()
        if row is None:
            return False
        # Keep `queued` considered un-processed so an interrupted run can resume.
        return row["status"] != "queued"

    def mark_processed(self, processing: PostProcessing) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO post_processing (
                    post_id, status, markets_related, write_report, category,
                    primary_topic, report_slug, last_error, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(post_id) DO UPDATE SET
                    status = excluded.status,
                    markets_related = excluded.markets_related,
                    write_report = excluded.write_report,
                    category = excluded.category,
                    primary_topic = excluded.primary_topic,
                    report_slug = excluded.report_slug,
                    last_error = excluded.last_error,
                    processed_at = excluded.processed_at
                """,
                (
                    processing.post_id,
                    processing.status,
                    _as_int(processing.markets_related),
                    _as_int(processing.write_report),
                    processing.category,
                    processing.primary_topic,
                    processing.report_slug,
                    processing.last_error,
                    processing.processed_at,
                ),
            )

    def get_processing(self, post_id: str) -> PostProcessing | None:
        row = self._conn.execute(
            "SELECT * FROM post_processing WHERE post_id = ?", (post_id,)
        ).fetchone()
        if row is None:
            return None
        return PostProcessing(
            post_id=row["post_id"],
            status=row["status"],
            markets_related=_as_bool(row["markets_related"]),
            write_report=_as_bool(row["write_report"]),
            category=row["category"],
            primary_topic=row["primary_topic"],
            report_slug=row["report_slug"],
            last_error=row["last_error"],
            processed_at=row["processed_at"] or iso_utc(),
        )

    def list_unprocessed_posts(self) -> list[Post]:
        rows = self._conn.execute(
            """
            SELECT p.*
            FROM posts p
            INNER JOIN post_processing pp ON pp.post_id = p.post_id
            WHERE pp.status IN ('queued', 'failed')
            ORDER BY p.inserted_at ASC
            """
        ).fetchall()
        return [_row_to_post(r) for r in rows]

    # ---------- classification --------------------------------------------

    def save_classification(self, post_id: str, classification: Classification) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO classifications (post_id, classification_json)
                VALUES (?, ?)
                ON CONFLICT(post_id) DO UPDATE SET
                    classification_json = excluded.classification_json
                """,
                (post_id, classification.model_dump_json()),
            )

    def get_classification(self, post_id: str) -> Classification | None:
        row = self._conn.execute(
            "SELECT classification_json FROM classifications WHERE post_id = ?", (post_id,)
        ).fetchone()
        if row is None:
            return None
        return Classification.model_validate_json(row["classification_json"])

    # ---------- reports ---------------------------------------------------

    def save_report_metadata(self, report: ReportMetadata) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO reports (
                    report_id, post_id, category, primary_topic, title, summary,
                    file_path, source_folder, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_id) DO UPDATE SET
                    post_id = excluded.post_id,
                    category = excluded.category,
                    primary_topic = excluded.primary_topic,
                    title = excluded.title,
                    summary = excluded.summary,
                    file_path = excluded.file_path,
                    source_folder = excluded.source_folder,
                    created_at = excluded.created_at
                """,
                (
                    report.report_id,
                    report.post_id,
                    report.category,
                    report.primary_topic,
                    report.title,
                    report.summary,
                    report.file_path,
                    report.source_folder,
                    report.created_at,
                ),
            )

    def get_report_by_post_id(self, post_id: str) -> ReportMetadata | None:
        row = self._conn.execute(
            "SELECT * FROM reports WHERE post_id = ?", (post_id,)
        ).fetchone()
        return _row_to_report(row) if row else None

    def list_reports(self) -> list[ReportMetadata]:
        rows = self._conn.execute(
            "SELECT * FROM reports ORDER BY created_at DESC"
        ).fetchall()
        return [_row_to_report(r) for r in rows]

    # ---------- runs ------------------------------------------------------

    def start_run(self, run: RunRecord) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, started_at, finished_at, status, posts_fetched,
                    posts_new, posts_reported, notes, llm_calls, input_tokens,
                    output_tokens, cache_read_tokens, cache_write_tokens, cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    started_at = excluded.started_at,
                    status = excluded.status
                """,
                (
                    run.run_id,
                    run.started_at,
                    run.finished_at,
                    run.status,
                    run.posts_fetched,
                    run.posts_new,
                    run.posts_reported,
                    run.notes,
                    run.llm_calls,
                    run.input_tokens,
                    run.output_tokens,
                    run.cache_read_tokens,
                    run.cache_write_tokens,
                    run.cost_usd,
                ),
            )

    def finish_run(self, run: RunRecord) -> None:
        # Upsert rather than UPDATE so `finish_run` is safe even if `start_run`
        # never ran (e.g. crash-recovery path). Parity with the JSON store.
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, started_at, finished_at, status, posts_fetched,
                    posts_new, posts_reported, notes, llm_calls, input_tokens,
                    output_tokens, cache_read_tokens, cache_write_tokens, cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    finished_at = excluded.finished_at,
                    status = excluded.status,
                    posts_fetched = excluded.posts_fetched,
                    posts_new = excluded.posts_new,
                    posts_reported = excluded.posts_reported,
                    notes = excluded.notes,
                    llm_calls = excluded.llm_calls,
                    input_tokens = excluded.input_tokens,
                    output_tokens = excluded.output_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    cost_usd = excluded.cost_usd
                """,
                (
                    run.run_id,
                    run.started_at,
                    run.finished_at,
                    run.status,
                    run.posts_fetched,
                    run.posts_new,
                    run.posts_reported,
                    run.notes,
                    run.llm_calls,
                    run.input_tokens,
                    run.output_tokens,
                    run.cache_read_tokens,
                    run.cache_write_tokens,
                    run.cost_usd,
                ),
            )

    # ---------- lifecycle -------------------------------------------------

    def close(self) -> None:
        self._conn.close()


# ---------- row helpers -------------------------------------------------------


def _as_int(b: bool | None) -> int | None:
    return None if b is None else int(b)


def _as_bool(i: Any) -> bool | None:
    return None if i is None else bool(i)


def _parse_id_list(text: Any) -> list[str]:
    """Parse a JSON-encoded id list column back into a list[str]; [] on any miss."""
    if not text:
        return []
    try:
        val = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(x) for x in val] if isinstance(val, list) else []


def _row_to_post(row: sqlite3.Row) -> Post:
    raw_json_text = row["raw_json"] or "{}"
    try:
        raw = json.loads(raw_json_text)
    except json.JSONDecodeError:
        raw = {}
    return Post(
        post_id=row["post_id"],
        author=Author(
            id=row["author_id"] or "",
            username=row["author_username"],
            name=row["author_name"],
            verified=_as_bool(row["author_verified"]),
            description=row["author_description"],
        ),
        created_at=row["created_at"],
        text=row["text"] or "",
        article_title=row["article_title"],
        article_excerpt=row["article_excerpt"],
        raw_json=raw,
        source_folder=row["source_folder"],
        source_folder_id=row["source_folder_id"],
        quoted_post_id=row["quoted_post_id"],
        parent_post_id=row["parent_post_id"],
        retweeted_post_id=row["retweeted_post_id"],
        referenced_tweet_ids=_parse_id_list(row["referenced_tweet_ids"]),
        conversation_id=row["conversation_id"],
        inserted_at=row["inserted_at"] or iso_utc(),
    )


def _row_to_report(row: sqlite3.Row) -> ReportMetadata:
    return ReportMetadata(
        report_id=row["report_id"],
        post_id=row["post_id"],
        category=row["category"],
        primary_topic=row["primary_topic"] or "General",
        title=row["title"] or "",
        summary=row["summary"] or "",
        file_path=row["file_path"] or "",
        source_folder=row["source_folder"],
        created_at=row["created_at"] or iso_utc(),
    )
