# Writing Proof

POSSE can keep a signed history of how each post was written: one entry per
Ghost save that changed the post, from the first draft to the latest edit.
Each entry holds a **salted fingerprint** of the content, the word count and
the time. It never holds the text, and a post's title and URL are kept only
once it is published and public.

The entries form a hash chain, and each one is signed with an Ed25519 key
that POSSE holds.

What it shows: the post grew through these saves, at these times, in
POSSE's record. What it does **not** show: who typed the text, or whether any
of it was generated. Pasting a finished article in one go shows up as a
single large jump.

For step-by-step setup and use, see the
[Writing Proof Guide](WRITING_PROOF_GUIDE.md). This page is the reference.

## What the signatures do and don't guarantee

Read this before relying on a history.

- **The signer is POSSE itself.** The key lives next to the database, so
  whoever controls the POSSE server can write any history they like and sign
  it. A history is POSSE's account of the saves it received. It is not
  evidence that stands apart from POSSE.
- **What it catches:** accidental corruption, and edits to the database by
  someone who doesn't have the signing key. Changing, inserting or
  reordering an entry breaks a hash or a signature. POSSE checks histories
  only against keys it trusts from its configuration (the current key and
  `trusted_key_ids`), not against the key table in the database, so a key
  added to the database doesn't pass POSSE's check. Readers' browsers check
  against the keys POSSE publishes, so they catch it only with a key pin.
- **What it doesn't catch:** entries dropped from the **end** of a chain. The
  chain has no outside anchor, so a shortened chain still verifies.
- **Keys change.** Each entry names the key that signed it (`key_id`), and
  POSSE keeps every public key it has used. After replacing a key, list the
  old key's id in `writing_proof.trusted_key_ids` so the histories it signed
  still verify. A key list published by POSSE says nothing about who holds
  those keys: pin the key ids you expect to notice a key you didn't put
  there.
- **Drafts stay private, mostly.** Fingerprints are salted with a random
  value per entry, and only the latest entry's salt is ever published, so no
  one can confirm a guess at an earlier draft. The word counts and save times
  of every version are published.

## Setup

1. Configure a Ghost webhook secret (`security.ghost_webhook_secret` or
   `ghost_webhook_secret_file`). POSSE refuses to record saves without one,
   because anyone could otherwise inject saves that POSSE would sign. For the
   same reason, only a signed `post-deleted` webhook hides a history.
2. Enable the feature:

   ```yaml
   writing_proof:
     enabled: true
     # signing_key_file: "/run/secrets/writing_proof_signing_key"
   ```

   To replace the key, keep the old key's id (POSSE logs it at startup as
   `Writing proof enabled (signing key …)`) and list it:

   ```yaml
   writing_proof:
     trusted_key_ids:
       - "0123456789abcdef0123456789abcdef"
   ```

   Without `signing_key_file`, POSSE generates a key on first start at
   `<interactions.cache_directory>/writing_proof_ed25519.pem` (mode 0600).
   Back it up with `interactions.db`: if it is lost, later entries are
   signed by a new key. The key must be an unencrypted PEM Ed25519 key. To
   bring your own:

   ```bash
   openssl genpkey -algorithm ed25519 -out writing_proof_signing_key.pem
   ```

3. In Ghost Admin → Settings → Integrations → your POSSE integration, add two
   webhooks, both with the same secret:

   | Event | Target URL |
   |---|---|
   | Post created | `https://<posse>/webhook/ghost/post-saved` |
   | Post updated | `https://<posse>/webhook/ghost/post-saved` |

   Ghost sends these for drafts too, on every save (including autosaves).
   They are recorded only: saves never trigger syndication, which keeps
   using the existing published-post webhooks.

History starts when the webhooks are added. Posts written before then have no
entries until their next save.

## Public API

A history is shown only for a post that is **published and public**. Histories
of drafts, scheduled, members-only and unpublished posts are never served.
When the Ghost Content API is configured, Ghost must agree: a post Ghost itself
reports missing (its `NotFoundError`, not any 404; checked at most once a
minute per post or after the next accepted save, with a warning in POSSE's
log) has no history to show either. This covers a deletion whose webhook
never reached POSSE.

For a post with nothing to show, the log answers 404 and the summary answers
`{"versions": 0}`, the same for every such post, so the widget's request
doesn't fail and nothing is revealed. With writing proof disabled, both
answer 404. Both answer 503 when POSSE can't read its database, and both are
rate limited like the other public APIs.

### `GET /api/proof/<post_id>`

A summary for the Ghost widget. Like `/api/interactions`, it is restricted to
`security.allowed_referrers` when that is set.

```json
{
  "post_id": "695c4286fc6853000152b1fc",
  "format": "posse-proof-v1",
  "versions": 204,
  "words": 663,
  "first_saved": "2027-01-01T09:02:11.000Z",
  "last_saved": "2027-01-01T11:58:40.000Z",
  "first_recorded": "2027-01-01T09:02:11.208Z",
  "last_recorded": "2027-01-01T11:58:40.391Z",
  "verified": true,
  "live_match": true,
  "key_ids": ["3f2a9c0b1d4e5f60a1b2c3d4e5f60718"],
  "log_url": "/api/proof/695c4286fc6853000152b1fc/log"
}
```

- `verified`: the whole chain checks out against the keys POSSE trusts: its
  current key and the ids in `writing_proof.trusted_key_ids`, never a key
  found only in the database (see
  [what that guarantees](#what-the-signatures-do-and-dont-guarantee)). The
  result is cached until any entry changes.
- `live_match`: the live post, fetched through the Ghost Content API
  (`ghost.content_api`, with a 2-second timeout) and fingerprinted with the
  latest entry's salt, matches the latest entry. The live content is cached
  for 5 minutes, or until POSSE accepts another save of the post. If Ghost can't be reached
  (a timeout, connection error or server error), POSSE doesn't call the
  Content API for any post for 15 seconds; a post Ghost reports missing
  doesn't trigger this. It is `null` when the Content API isn't configured, the
  post couldn't be read, or the latest save contains cards shown only to
  some visitors (Ghost's `kg-gated-block` markers), which the anonymous
  Content API leaves out. `false` means the live post differs from the last
  recorded save, for example because it was edited while the webhooks were
  off.
- `key_ids`: the keys that signed this history.

The response is `Cache-Control: private`, so shared caches don't serve it
past the referrer check.

### `GET /api/proof/<post_id>/log`

The full signed history, with the public key of every key that signed it as
a JWK:

```json
{
  "format": "posse-proof-v1",
  "post_id": "695c4286fc6853000152b1fc",
  "title": "…",
  "url": "https://yourblog.com/…/",
  "public_keys": [{"kty": "OKP", "crv": "Ed25519", "x": "<base64url>", "kid": "3f2a9c0b1d4e5f60a1b2c3d4e5f60718"}],
  "entries": [ { "format": "posse-proof-v1", "n": 1, … }, …, { …, "salt": "<64 hex>" } ]
}
```

Entries hold only the fields shown under [Entry](#entry). Only the latest
entry also carries its `salt`, which lets anyone holding the
published post check that entry's `digest`. Earlier entries' salts are never
published.

This endpoint is deliberately not referrer-restricted, so anyone can download
it and check it with the steps below. It is sent with
`Cache-Control: public, no-cache`, so shared caches must check back with
POSSE before reusing it and stop serving it as soon as the post is deleted
or unpublished.

## In the Ghost widget

`widget/social-interactions.hbs` shows a **Writing history** box under the
social engagement box when `posse_api_url` is set and POSSE has a history
for the post. POSSE's URL is derived from `posse_api_url` by dropping
`/api/interactions` (and any query string). If the setting doesn't end in
`/api/interactions`, the box stays hidden and the browser console says why. The box stays hidden for posts without one.

- **Collapsed:** a badge, the number of signed versions, the word count, and
  when the post was first and last saved. The badge reads **✓ Verified**,
  **⚠ Edited since last record** (`live_match` is false) or
  **✗ Not verified**.
- **Expanded:** the widget downloads the signed log and re-checks it in the
  reader's browser with Web Crypto: that the log is for this post and
  matches the summary (number of versions, latest word count), that every
  key's id matches the key, and every link, hash and Ed25519 signature. If
  any check fails, the badge changes to **✗ Not verified**. If the log and
  the summary disagree, because the author saved after the page loaded, the
  widget fetches both again, bypassing the browser cache, before judging. If
  that fails or they still disagree, the box says the history couldn't be
  loaded rather than calling it unverified. Browsers without
  Ed25519 support fall back to POSSE's own check, and the box says so. Below
  that, a table lists each version (newest first) with its save time, word
  count and the change from the previous version, plus a link to download
  the record.

The browser check confirms that the log is intact and signed by the keys it
names. The badge also stays **✗ Not verified** when POSSE's own check fails,
for example because a key isn't in `trusted_key_ids`, and the box says so. Those keys come from POSSE, so on its own it can't show that POSSE
is honest (see [above](#what-the-signatures-do-and-dont-guarantee)).

### Pinning the signing key

To have the widget reject a history signed by any key you don't know, add a
`posse_proof_key_id` custom setting to the theme's `package.json` and set it
to your key id (comma-separate several, for example after replacing a key):

```json
"posse_proof_key_id": { "type": "text", "default": "" }
```

POSSE logs the key id at startup (`Writing proof enabled (signing key …)`).
With a pin set, the badge reads **✗ Not verified** if the summary or any
entry names another key. The pin lives in the Ghost theme, so it catches a
key swapped on the POSSE server, not a compromised Ghost.

Copy the updated partial into the Ghost theme to deploy it.

## What is recorded

For each save, POSSE compares the content with the post's latest entry:

- **Content changed:** a new entry is appended.
- **Content unchanged** (for example, only tags or the status changed): no
  entry. POSSE still updates its record of the post's status and visibility,
  and, while it is published and public, its title and URL.
- **Older than what POSSE already has** (a webhook delivered late or
  retried): ignored, status included. Ghost's timestamps have whole-second
  precision, so for two saves in the same second POSSE also uses the
  webhook's `post.previous`: a save with the latest entry's timestamp and the
  content that entry replaced is ignored, unless its own `post.previous` is
  the latest entry's content (a genuine revert). Likewise, a save with the
  timestamp POSSE holds whose `post.previous` shows it started from a
  different status or visibility is ignored, so a late same-second edit
  can't republish a post that was just unpublished. Without `post.previous` the
  order they arrive in wins. One case can't be told apart: two same-second
  saves that swap the content back and forth (A→B, then B→A), delivered in
  reverse, look like a revert, so the history ends on the earlier content
  until the next save (and `live_match` shows the difference meanwhile).
- **Post deleted in Ghost:** later saves are ignored and the history is no
  longer served, even if POSSE had no history for the post yet. The entries
  are kept. A save made more than a minute after POSSE learned of the
  deletion brings the history back: Ghost reports some changes (such as
  turning a post into a page and back) as deletions, and a genuinely
  deleted post gets no new saves. If POSSE can't record a deletion, the
  webhook answers 500.

### Fingerprint

```
body      = visible text of the post HTML
title     = the post title
both with every run of whitespace collapsed to one space, then trimmed
canonical = title + "\n\n" + body
salt      = 32 random bytes, new for every entry
digest    = SHA-256( salt || UTF-8(canonical) ), lowercase hex
words     = number of whitespace-separated words in body
```

To get the visible text, block elements (`p`, `h1`–`h6`, `li`, `blockquote`,
`figure`, `br`, `div` and similar) separate words. Inline elements (`a`,
`strong`, `em`…) don't, so `foo<b>bar</b>` is one word. HTML entities are
decoded, and `script`, `style`, `template` and `noscript` contents are
dropped, unless the element is never closed, in which case its contents
count as text so the rest of the post isn't left out. Ghost renders the same HTML for webhooks and the Content API, so the
live post can be fingerprinted with the latest salt and compared with the
latest entry.

### Entry

```json
{
  "format": "posse-proof-v1",
  "post_id": "695c4286fc6853000152b1fc",
  "n": 2,
  "key_id": "3f1c2a9b8d7e6f50a1b2c3d4e5f60718",
  "digest": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "words": 412,
  "saved": "2027-01-01T10:01:00.000Z",
  "recorded": "2027-01-01T10:01:00.412Z",
  "previous": "<hash of entry 1>",
  "hash": "<64 hex>",
  "signature": "<128 hex>"
}
```

- `n` runs from 1 with no gaps.
- `key_id` is the first 32 hex characters (128 bits) of the SHA-256 of the
  signing key's 32 raw public key bytes.
- `saved` is Ghost's `updated_at` for the save, and `recorded` is when POSSE
  received it, in UTC.
- `previous` is the `hash` of entry `n-1`, or 64 zeros for `n = 1`.
- `hash` is the SHA-256 (lowercase hex) of the canonical JSON of the fields
  above: everything except `hash`, `signature` and `salt`. Canonical JSON
  means `json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
  encoded as UTF-8.
- `signature` is the Ed25519 signature of the 32 raw bytes of `hash`, in hex.
- The salt is stored with the entry but is not signed. So is a salted digest
  of the content the entry replaced, which is never published.

### Verifying a chain

For each entry, in order:

1. `n` equals its 1-based position.
2. `previous` equals the previous entry's `hash`, or 64 zeros for the first.
3. Recomputing `hash` from the fields gives the stored `hash`.
4. The key named by `key_id` is one you trust, its id matches the key, and
   `signature` verifies against the `hash` bytes with it.

`writing_proof.verify_entries()` implements exactly these checks. As noted
above, they can't tell whether entries were dropped from the end.

## Credits

Writing proof is inspired by Mat Duggan's
[provenance-worker](https://gitlab.com/matdevdug/minimal-ghost-theme/-/tree/main/provenance-worker), which he describes in
[How can I prove this wasn't written by an LLM?](https://matduggan.com/how-can-i-prove-this-wasnt-written-by-an-llm/)
