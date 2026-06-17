"""ContextExpander unit tests with a stubbed X client."""

from __future__ import annotations

from alpha_xtract.context_expander import MAX_THREAD_DEPTH, ContextExpander
from alpha_xtract.models import Author, Post


class _StubX:
    def __init__(self):
        self.calls: list[list[str]] = []

    def get_tweets(self, ids: list[str]) -> dict:
        self.calls.append(ids)
        return {
            "data": [
                {"id": ids[0], "author_id": "u9", "text": "parent text"},
            ],
            "includes": {
                "users": [{"id": "u9", "username": "parent_acct"}],
            },
        }


def test_expander_fetches_missing_context(sqlite_store) -> None:
    post = Post(
        post_id="child",
        author=Author(id="u1", username="child_acct"),
        text="reply",
        parent_post_id="parent1",
        quoted_post_id="quoted1",
    )
    sqlite_store.save_raw_post(post)

    x = _StubX()
    pkg = ContextExpander(client=x, store=sqlite_store).expand(post)  # type: ignore[arg-type]

    # Parent (+ quoted) were both missing, so the client was called for each in one batch.
    assert len(x.calls) >= 1
    # Parent was fetched and stored.
    assert sqlite_store.get_post("parent1") is not None
    assert pkg.parent_post is not None
    assert pkg.parent_post.text == "parent text"


class _ArticleQuoteStub:
    """Returns a quoted post that is an X Article carrying a photo."""

    def get_tweets(self, ids: list[str]) -> dict:
        return {
            "data": [
                {
                    "id": ids[0],
                    "author_id": "u9",
                    "text": "https://t.co/abc",
                    "article": {"title": "Deep Dive", "plain_text": "Z" * 600},
                    "attachments": {"media_keys": ["mk1"]},
                }
            ],
            "includes": {
                "users": [{"id": "u9", "username": "writer"}],
                "media": [
                    {"media_key": "mk1", "type": "photo", "url": "https://pbs.twimg.com/media/x.jpg"}
                ],
            },
        }


def test_expander_preserves_full_article_and_media_for_quoted(sqlite_store) -> None:
    # A freshly-fetched quoted article must reach the LLM with its full body and
    # photos — the DB round-trip would strip both (excerpt-only, no media).
    post = Post(
        post_id="child",
        author=Author(id="u1", username="child_acct"),
        text="great read",
        quoted_post_id="art99",
    )
    sqlite_store.save_raw_post(post)

    pkg = ContextExpander(client=_ArticleQuoteStub(), store=sqlite_store).expand(post)  # type: ignore[arg-type]
    q = pkg.quoted_post
    assert q is not None
    assert len(q.article_text) == 600  # full body in memory
    assert q.article_excerpt == "Z" * 400
    assert [m.media_key for m in q.media] == ["mk1"]  # photo survives in memory

    # The persisted copy keeps only the stored surface: excerpt, no full text/media.
    stored = sqlite_store.get_post("art99")
    assert stored is not None
    assert stored.article_text == ""
    assert stored.article_excerpt == "Z" * 400
    assert stored.media == []


def test_expander_tolerates_no_client(sqlite_store, sample_post) -> None:
    pkg = ContextExpander(client=None, store=sqlite_store).expand(sample_post)
    assert pkg.post == sample_post
    assert pkg.parent_post is None
    assert pkg.quoted_post is None


class _TransportErrorStub:
    """Client whose get_tweets raises a non-XAPIError transport failure."""

    def get_tweets(self, ids: list[str]) -> dict:
        import requests

        raise requests.ConnectionError("network down")


def test_expander_tolerates_transport_error(sqlite_store) -> None:
    # A transport-level failure (or token-refresh error) during expansion is not
    # an XAPIError; expansion must still fall back to on-disk context rather than
    # propagating and forcing the runner to fail the post.
    post = Post(
        post_id="child",
        author=Author(id="u1", username="child_acct"),
        text="reply",
        parent_post_id="parent1",
        quoted_post_id="quoted1",
    )
    sqlite_store.save_raw_post(post)

    pkg = ContextExpander(client=_TransportErrorStub(), store=sqlite_store).expand(post)  # type: ignore[arg-type]
    # Missing context simply stays unresolved — no exception escapes.
    assert pkg.post == post
    assert pkg.parent_post is None
    assert pkg.quoted_post is None


def test_prompt_block_formatting(sample_post) -> None:
    from alpha_xtract.models import ContextPackage

    parent = sample_post.model_copy(update={"post_id": "p0", "text": "parent body"})
    pkg = ContextPackage(post=sample_post, parent_post=parent)
    block = pkg.to_prompt_block()
    assert "BOOKMARKED POST" in block
    assert "Parent (replied-to)" in block
    assert "parent body" in block


class _ChainStub:
    """Stubbed client where each post replies to the next id up the chain."""

    def __init__(self, chain: dict[str, str | None], fail_ids: set[str] | None = None):
        self.chain = chain
        self.fail_ids = fail_ids or set()
        self.calls: list[list[str]] = []

    def get_tweets(self, ids: list[str]) -> dict:
        if any(i in self.fail_ids for i in ids):
            import requests

            raise requests.ConnectionError("network down")
        self.calls.append(list(ids))
        data = []
        for pid in ids:
            t: dict = {"id": pid, "author_id": "u9", "text": f"text of {pid}"}
            up = self.chain.get(pid)
            if up:
                t["referenced_tweets"] = [{"type": "replied_to", "id": up}]
            data.append(t)
        return {"data": data, "includes": {"users": [{"id": "u9", "username": "threader"}]}}


def _reply_bookmark(parent_id: str) -> Post:
    return Post(
        post_id="bookmark",
        author=Author(id="u1", username="reader"),
        text="bookmarked reply",
        parent_post_id=parent_id,
    )


def test_expander_walks_reply_chain(sqlite_store) -> None:
    # bookmark -> p1 -> p2 -> p3 (root). Direct parent stays in parent_post;
    # the ancestors above it land in thread_posts oldest-first.
    chain = {"p1": "p2", "p2": "p3", "p3": None}
    x = _ChainStub(chain)
    pkg = ContextExpander(client=x, store=sqlite_store).expand(_reply_bookmark("p1"))  # type: ignore[arg-type]

    assert pkg.parent_post is not None and pkg.parent_post.post_id == "p1"
    assert [p.post_id for p in pkg.thread_posts] == ["p3", "p2"]
    # Every hop was persisted for idempotent re-runs.
    for pid in ("p1", "p2", "p3"):
        assert sqlite_store.get_post(pid) is not None


def test_expander_caps_thread_depth(sqlite_store) -> None:
    # A chain far longer than the cap stops at MAX_THREAD_DEPTH ancestors.
    n = MAX_THREAD_DEPTH + 5
    chain = {f"p{i}": f"p{i + 1}" for i in range(1, n)}
    chain[f"p{n}"] = None
    pkg = ContextExpander(client=_ChainStub(chain), store=sqlite_store).expand(  # type: ignore[arg-type]
        _reply_bookmark("p1")
    )
    assert len(pkg.thread_posts) == MAX_THREAD_DEPTH


def test_expander_truncates_chain_on_fetch_failure(sqlite_store) -> None:
    # p3 is unfetchable (deleted / network) — the chain truncates there instead
    # of failing the post; p2 still made it into the thread context.
    chain = {"p1": "p2", "p2": "p3", "p3": None}
    x = _ChainStub(chain, fail_ids={"p3"})
    pkg = ContextExpander(client=x, store=sqlite_store).expand(_reply_bookmark("p1"))  # type: ignore[arg-type]

    assert pkg.parent_post is not None and pkg.parent_post.post_id == "p1"
    assert [p.post_id for p in pkg.thread_posts] == ["p2"]


def test_expander_walks_chain_from_store_without_client(sqlite_store) -> None:
    # Ancestors already persisted by a prior run resolve without any network.
    for pid, up in (("p1", "p2"), ("p2", None)):
        sqlite_store.save_raw_post(
            Post(
                post_id=pid,
                author=Author(id="u9", username="threader"),
                text=f"text of {pid}",
                parent_post_id=up,
            )
        )
    pkg = ContextExpander(client=None, store=sqlite_store).expand(_reply_bookmark("p1"))
    assert pkg.parent_post is not None and pkg.parent_post.post_id == "p1"
    assert [p.post_id for p in pkg.thread_posts] == ["p2"]


def test_expander_breaks_on_self_referential_parent(sqlite_store) -> None:
    # Malformed data: the parent claims to reply to itself. The walk must stop
    # immediately instead of stuffing the same post into thread_posts up to the
    # depth cap (real reply graphs are acyclic; only bad API data does this).
    pkg = ContextExpander(client=_ChainStub({"p1": "p1"}), store=sqlite_store).expand(  # type: ignore[arg-type]
        _reply_bookmark("p1")
    )
    assert pkg.parent_post is not None and pkg.parent_post.post_id == "p1"
    assert pkg.thread_posts == []


def test_expander_breaks_on_cyclic_chain(sqlite_store) -> None:
    # Malformed data: p1 <-> p2 reference each other. Each post may appear at
    # most once, and the direct parent must never re-enter thread_posts.
    pkg = ContextExpander(  # type: ignore[arg-type]
        client=_ChainStub({"p1": "p2", "p2": "p1"}), store=sqlite_store
    ).expand(_reply_bookmark("p1"))
    assert [p.post_id for p in pkg.thread_posts] == ["p2"]


def test_expander_excludes_bookmark_from_ancestors(sqlite_store) -> None:
    # Malformed data: the chain loops back to the bookmarked post itself. The
    # bookmark is already the primary prompt section — never an "ancestor".
    pkg = ContextExpander(  # type: ignore[arg-type]
        client=_ChainStub({"p1": "bookmark"}), store=sqlite_store
    ).expand(_reply_bookmark("p1"))
    assert "bookmark" not in [p.post_id for p in pkg.thread_posts]


def test_resolve_retweet_fetches_original_and_inherits_folder(sqlite_store) -> None:
    # A pure RT wrapper resolves to its original post; the wrapper's bookmark
    # folder is copied over (and persisted) so report grouping survives the
    # substitution.
    wrapper = Post(
        post_id="rt1",
        author=Author(id="u_xyz", username="xyz"),
        text="RT @threader: text of 900…",
        retweeted_post_id="900",
        source_folder="Markets",
        source_folder_id="f1",
    )
    x = _ChainStub({"900": None})
    original = ContextExpander(client=x, store=sqlite_store).resolve_retweet(wrapper)  # type: ignore[arg-type]

    assert original is not None and original.post_id == "900"
    assert original.source_folder == "Markets"
    stored = sqlite_store.get_post("900")
    assert stored is not None and stored.source_folder == "Markets"


def test_resolve_retweet_returns_none_when_unresolvable(sqlite_store) -> None:
    wrapper = Post(
        post_id="rt1",
        author=Author(id="u_xyz", username="xyz"),
        text="RT @gone: …",
        retweeted_post_id="901",
    )
    # No client and not in store -> None (caller falls back to the RT stub).
    assert ContextExpander(client=None, store=sqlite_store).resolve_retweet(wrapper) is None
    # Not a retweet -> None.
    plain = Post(post_id="p", author=Author(id="u"), text="hi")
    assert ContextExpander(client=None, store=sqlite_store).resolve_retweet(plain) is None


def test_prompt_block_renders_thread_ancestors(sample_post) -> None:
    from alpha_xtract.models import ContextPackage

    parent = sample_post.model_copy(update={"post_id": "p1", "text": "parent body"})
    root = sample_post.model_copy(update={"post_id": "p2", "text": "thesis at the root"})
    pkg = ContextPackage(post=sample_post, parent_post=parent, thread_posts=[root])

    block = pkg.to_prompt_block()
    assert "Earlier posts in this thread" in block
    assert "thesis at the root" in block
    # Ancestors render between the parent and any quoted section.
    assert block.index("parent body") < block.index("thesis at the root")

    # include_thread=False drops the section entirely.
    assert "thesis at the root" not in pkg.to_prompt_block(include_thread=False)
