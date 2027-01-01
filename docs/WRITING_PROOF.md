# Writing Proof

POSSE can keep a signed history of how each post was written: one entry per
Ghost save that changed the post, from the first draft to the latest edit.
Each entry holds a **fingerprint** of the content, the word count and the
time. It never holds the text, so unpublished drafts can't leak.

The entries form a hash chain, and each one is signed with an Ed25519 key.
Nobody, including POSSE, can later insert, remove, reorder or edit an entry
without breaking the chain or the signatures.

What it shows: the post grew through these saves, at these times. What it
does **not** show: who typed the text, or whether any of it was generated.
Pasting a finished article in one go shows up as a single large jump.

## Setup

1. Configure a Ghost webhook secret (`security.ghost_webhook_secret` or
   `ghost_webhook_secret_file`). POSSE refuses to record saves without one,
   because anyone could otherwise inject saves that POSSE would sign.
2. Enable the feature:

   ```yaml
   writing_proof:
     enabled: true
     # signing_key_file: "/run/secrets/writing_proof_signing_key"
   ```

   Without `signing_key_file`, POSSE generates a key on first start at
   `<interactions.cache_directory>/writing_proof_ed25519.pem` (mode 0600).
   Back it up with `interactions.db`: entries signed after a key is lost are
   signed by a new key. To bring your own key:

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

## What is recorded

For each save, POSSE computes a fingerprint and compares it with the post's
latest entry:

- **Content changed:** a new entry is appended.
- **Content unchanged** (for example, only tags or the excerpt changed): no
  entry. POSSE still updates its record of the post's status.
- **Older than the latest entry** (a webhook delivered out of order): ignored.

### Fingerprint

```
body   = visible text of the post HTML
title  = the post title
both with every run of whitespace collapsed to one space, then trimmed
digest = SHA-256( UTF-8( title + "\n\n" + body ) ), lowercase hex
words  = number of whitespace-separated words in body
```

To get the visible text, block elements (`p`, `h1`–`h6`, `li`, `blockquote`,
`figure`, `br`, `div` and similar) separate words. Inline elements (`a`,
`strong`, `em`…) don't, so `foo<b>bar</b>` is one word. HTML entities are
decoded, and `script`, `style`, `template` and `noscript` contents are
dropped. Ghost renders the same HTML for webhooks and the Content API, so the
live post can be fingerprinted the same way and compared with the latest
entry.

### Entry

```json
{
  "format": "posse-proof-v1",
  "post_id": "695c4286fc6853000152b1fc",
  "n": 2,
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
- `saved` is Ghost's `updated_at` for the save, and `recorded` is when POSSE
  received it, in UTC.
- `previous` is the `hash` of entry `n-1`, or 64 zeros for `n = 1`.
- `hash` is the SHA-256 (lowercase hex) of the canonical JSON of every field
  except `hash` and `signature`. Canonical JSON means
  `json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
  encoded as UTF-8.
- `signature` is the Ed25519 signature of the 32 raw bytes of `hash`, in hex.

### Verifying a chain

For each entry, in order:

1. `n` equals its 1-based position.
2. `previous` equals the previous entry's `hash`, or 64 zeros for the first.
3. Recomputing `hash` from the fields gives the stored `hash`.
4. `signature` verifies against the `hash` bytes with the published public key.

`writing_proof.verify_entries()` implements exactly these checks.
