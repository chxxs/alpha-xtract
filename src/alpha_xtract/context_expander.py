"""Thread / parent / quoted post expansion.

Given a bookmarked Post, fetch related tweets so the LLM has enough context
to classify and write a report. Design goals:

- Conservative: any fetch/normalize failure falls back to whatever is on disk.
- Cheap: bulk fetch missing IDs in one `/tweets?ids=` call (up to 100 per batch).
- Idempotent: everything is persisted to the store so re-runs skip the network.

Upstream thread context (the posts a bookmarked reply descends from) is
reconstructed by walking the reply chain: every fetched post arrives with its
own `replied_to` reference, so the chain is followed one `/tweets` lookup at a
time up to `MAX_THREAD_DEPTH` — no paid-tier search needed. *Downstream*
continuation (posts after the bookmark, sibling replies) would require
recent-search (`conversation_id:X`), a paid tier, and is still out of scope.
"""

from __future__ import annotations

import logging

from alpha_xtract.models import ContextPackage, Post
from alpha_xtract.normalizer import media_index, normalize_tweet, users_index
from alpha_xtract.storage.base import BaseStore
from alpha_xtract.x_client import XClient

log = logging.getLogger(__name__)

# Ancestors collected above the direct parent when walking a reply chain.
# Bounds pathological chains; typical bookmarked replies sit 2-5 deep.
MAX_THREAD_DEPTH = 10


class ContextExpander:
    def __init__(self, client: XClient | None, store: BaseStore):
        self.client = client  # Optional so tests / --skip-fetch can pass None
        self.store = store

    # ---------- public API ------------------------------------------------

    def expand(self, post: Post) -> ContextPackage:
        """Assemble a ContextPackage, fetching any missing related posts."""
        needed_ids = [
            pid for pid in (post.parent_post_id, post.quoted_post_id) if pid
        ]
        missing = [pid for pid in needed_ids if self.store.get_post(pid) is None]
        # Keep the freshly-fetched, in-memory versions: their ephemeral fields
        # (full article body, photos) do not survive a DB round-trip, so a
        # reloaded copy would only carry the 400-char article excerpt and no
        # images. Posts already in the store fall back to the reloaded copy.
        fetched: dict[str, Post] = {}
        if missing and self.client is not None:
            fetched = self._fetch_and_store(missing)

        def _resolve(pid: str | None) -> Post | None:
            if not pid:
                return None
            return fetched.get(pid) or self.store.get_post(pid)

        parent = _resolve(post.parent_post_id)
        quoted = _resolve(post.quoted_post_id)

        return ContextPackage(
            post=post,
            parent_post=parent,
            quoted_post=quoted,
            thread_posts=self._walk_ancestors(post, parent),
        )

    def resolve_retweet(self, post: Post) -> Post | None:
        """Resolve a pure retweet's original post, or None if not applicable.

        A pure RT wrapper carries no content of its own — the API truncates its
        `text` to an "RT @author: ..." stub — so the runners substitute the
        original as the post to classify. Store-first like the rest of
        expansion; a fresh fetch keeps the ephemeral media / full-article
        fields. Returns None when the post isn't a retweet or the original
        can't be resolved (deleted, fetch failure) — callers fall back to
        processing the wrapper. The wrapper's bookmark-folder metadata is
        copied onto the original (and persisted) so report grouping survives
        the substitution.
        """
        rt_id = post.retweeted_post_id
        if not rt_id:
            return None
        original = self.store.get_post(rt_id)
        if original is None and self.client is not None:
            original = self._fetch_and_store([rt_id]).get(rt_id)
        if original is None:
            return None
        if post.source_folder and not original.source_folder:
            original = original.model_copy(
                update={
                    "source_folder": post.source_folder,
                    "source_folder_id": post.source_folder_id,
                }
            )
            self.store.save_raw_post(original)
        return original

    # ---------- internals --------------------------------------------------

    def _walk_ancestors(self, post: Post, parent: Post | None) -> list[Post]:
        """Collect the posts above the direct parent, oldest first.

        A bookmarked reply often sits mid-thread with the thesis upstream, so
        the chain is followed hop by hop: each post's own `replied_to` reference
        names the next ancestor. The store is checked before the network (re-runs
        skip fetching; an already-persisted ancestor is never re-fetched for its
        ephemeral media/article fields, by design), and the same conservative
        stance applies — an ancestor that can't be resolved (deleted, fetch
        failure) truncates the chain rather than failing the post.

        The `seen` guard makes the walk robust to malformed cyclic `replied_to`
        data (a real reply graph is acyclic): a hop that revisits the bookmark,
        the parent, or a collected ancestor ends the walk instead of feeding the
        LLM the same post repeatedly.
        """
        ancestors: list[Post] = []
        seen = {post.post_id}
        if parent is not None:
            seen.add(parent.post_id)
        current = parent
        while (
            current is not None
            and current.parent_post_id
            and len(ancestors) < MAX_THREAD_DEPTH
        ):
            pid = current.parent_post_id
            if pid in seen:
                log.warning("Cyclic replied_to chain at %s; truncating thread walk", pid)
                break
            nxt = self.store.get_post(pid)
            if nxt is None and self.client is not None:
                nxt = self._fetch_and_store([pid]).get(pid)
            if nxt is None:
                break
            seen.add(pid)
            ancestors.append(nxt)
            current = nxt
        ancestors.reverse()  # oldest first, matching reading order
        return ancestors

    def _fetch_and_store(self, ids: list[str]) -> dict[str, Post]:
        """Fetch missing posts, persist them, and return the in-memory copies.

        The returned Posts still carry the ephemeral `article_text` / `media`
        the store drops, so callers can hand the full body + photos to the LLM.
        """
        if self.client is None:
            return {}
        fetched: dict[str, Post] = {}
        # X's /tweets?ids= accepts up to 100 at a time.
        for batch in _chunks(ids, 100):
            # Broad by design: expansion must never kill the run or block
            # classification (see module docstring). Beyond XAPIError, get_tweets
            # can surface transport errors (requests.*) and token-refresh failures
            # (RuntimeError / requests.HTTPError), and normalize/save can raise on
            # malformed data — any of those should drop to on-disk context, not
            # propagate to the runner and fail the post.
            try:
                payload = self.client.get_tweets(batch)
                includes = payload.get("includes", {}) or {}
                users = users_index(includes)
                media = media_index(includes)
                for t in payload.get("data", []) or []:
                    p = normalize_tweet(t, users, media=media)
                    self.store.save_raw_post(p)
                    fetched[p.post_id] = p
            except Exception as e:  # noqa: BLE001 — never let expansion kill the run
                status = getattr(e, "status", None)
                log.warning(
                    "Failed to expand context for %d ids (status=%s): %s; continuing",
                    len(batch),
                    status,
                    e,
                )
                continue
        return fetched


def _chunks(seq: list[str], n: int) -> list[list[str]]:
    return [seq[i : i + n] for i in range(0, len(seq), n)]
