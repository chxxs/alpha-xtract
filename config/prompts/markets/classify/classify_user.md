Classify the following bookmarked X post.

## Allowed categories
{allowed_categories}

## Bookmark metadata
- author: @{author_username}
- source folder: {source_folder}

## How to read the context

The `context_block` below may contain more than the bookmarked post itself — parent tweets, quoted tweets, and thread replies. Read the **entire** context before classifying. In particular:
- For `company_specific`, the author's developed view often unfolds across a thread, not a single tweet.
- For `global_macro` / `event_driven`, the second-order effects are frequently spelled out in replies or quoted context, not the root post.
- The **BOOKMARKED POST** is the user's actual signal; the quoted / parent blocks are supporting context. A quoted article is the quoted author's words, not the bookmarker's — attribute claims accordingly.
- If the bookmarked post lists **linked external articles / sources**, treat it as the user flagging that outside piece — weigh the link even when the post's own text is thin.

## User guidance (from config)
{user_guidance}

## Post + expanded context

{context_block}

## Before returning JSON, verify

- If `category = "company_specific"`, `tickers` is non-empty.
- If a specific event (gov policy, regulation, court ruling, M&A, geopolitics) is the driver of the post, prefer `event_driven` over `industry_focused` and populate `event_type`.
- If the post carries plausible second-order effects on a macro variable, an industry, or a group of names, favor `write_report = true` — even when the post does not explicitly name rates / FX / inflation / etc.

Return JSON only, matching the schema in your system prompt.
