# Writing Proof Guide

## Overview

Writing proof keeps a signed history of how each post was written. Every
time you save a post in Ghost, draft or published, POSSE records a salted
fingerprint of the content, the word count and the time, and signs the entry
with an Ed25519 key. The entries form a hash chain, so changing, inserting or
reordering one breaks the chain.

Once a post is published and public, the Ghost widget shows readers a
**Writing history** box: how many versions the post went through, when it was
first and last saved, and a table of every version with its word count. The
reader's browser re-checks every hash and signature. Anyone can also download
the history and check it themselves.

What a history shows: the post grew through these saves, at these times, as
POSSE recorded them. What it does **not** show: who typed the text, or whether
any of it was generated. POSSE holds the signing key, so a history is POSSE's
account of the saves, not independent evidence. The text itself is never
stored, and drafts stay private: only the latest version can be checked
against the published post.

This guide covers setup and day-to-day use. For the exact formats,
guarantees and verification rules, see the
[Writing Proof reference](WRITING_PROOF.md).

Writing proof is inspired by Mat Duggan's
[provenance-worker](https://gitlab.com/matdevdug/minimal-ghost-theme/-/tree/main/provenance-worker).

## 1. Prerequisites

- **Ghost webhook secret (required).** POSSE refuses to record saves without
  one, because anyone could otherwise send it saves that POSSE would sign.
  Set `security.ghost_webhook_secret_file` (or `security.ghost_webhook_secret`)
  and use the same secret for every Ghost webhook.
- **Ghost Content API (recommended).** With `ghost.content_api` configured,
  POSSE compares the live post with the last recorded save, and hides the
  history of a post Ghost reports as deleted even if the deletion webhook
  never arrived.
- **The widget.** Readers see the history through
  `widget/social-interactions.hbs`, with the theme's `posse_api_url` set (see
  the [Widget Documentation](../widget/docs/README.md)).

## 2. Signing key

POSSE needs an Ed25519 private key. You can let it make one or bring your own.

### Let POSSE generate one

If `signing_key_file` isn't set, POSSE generates a key on first start at
`<interactions.cache_directory>/writing_proof_ed25519.pem` (with the example
config, `data/interactions/writing_proof_ed25519.pem`), readable only by its
owner.

### Bring your own

1. Generate the key (unencrypted PEM, no passphrase):

   ```bash
   mkdir -p secrets
   openssl genpkey -algorithm ed25519 -out secrets/writing_proof_signing_key.pem
   chmod 600 secrets/writing_proof_signing_key.pem
   ```

2. Mount it as a Docker secret in `docker-compose.yml`:

   ```yaml
   services:
     app:
       secrets:
         - writing_proof_signing_key

   secrets:
     writing_proof_signing_key:
       file: ./secrets/writing_proof_signing_key.pem
   ```

3. Point the config at it (next section):
   `signing_key_file: "/run/secrets/writing_proof_signing_key"`.

The public key is derived from the private key; you don't need to configure
it.

### Back it up

Back up the key together with `interactions.db`. If the key is lost, POSSE
generates or loads a new one and later entries are signed by it. Histories
signed by the old key then fail POSSE's check unless you list its id in
`trusted_key_ids` (see [Replacing the signing key](#8-replacing-the-signing-key)).

### Key id

Each key has a 32-character id. POSSE logs it at startup:

```
Writing proof enabled (signing key 3f2a9c0b1d4e5f60a1b2c3d4e5f60718)
```

You can also compute it from the key file:

```bash
openssl pkey -in secrets/writing_proof_signing_key.pem -pubout -outform DER \
  | tail -c 32 | shasum -a 256 | cut -c1-32
```

Note it down: you need it to pin the key in the widget and to keep old
histories verifying after a key change.

## 3. Configuration

Add to `config.yml`:

```yaml
writing_proof:
  enabled: true
  # Omit to let POSSE generate a key (section 2).
  signing_key_file: "/run/secrets/writing_proof_signing_key"
  # Ids of earlier signing keys whose histories should still verify.
  # trusted_key_ids:
  #   - "0123456789abcdef0123456789abcdef"
```

Restart POSSE. Look for these lines in the log:

| Log line | Meaning |
|---|---|
| `Writing proof enabled (signing key <id>)` | Ready. |
| `Writing proof needs GHOST_WEBHOOK_SECRET: …` | No webhook secret: saves will be rejected. |
| `Writing proof disabled: could not load the signing key: …` | The key file is missing, empty, encrypted or not an Ed25519 key. |

## 4. Ghost webhooks

In Ghost Admin → Settings → Integrations → your POSSE integration, add two
webhooks, both with the same secret as POSSE's other webhooks:

| Event | Target URL |
|---|---|
| Post created | `https://<posse>/webhook/ghost/post-saved` |
| Post updated | `https://<posse>/webhook/ghost/post-saved` |
| Post deleted | `https://<posse>/webhook/ghost/post-deleted` |

Ghost sends the first two for drafts too, on every save, autosaves included.
They only record history: they never trigger syndication, which keeps using
your existing publish webhooks.

The **Post deleted** webhook hides a deleted post's history. Skip it if you
already have one pointing there.

History starts when the webhooks are added. Posts written before then get
their first entry at their next save.

## 5. Theme widget

1. Copy `widget/social-interactions.hbs` into your theme's `partials/`
   folder, include it in `post.hbs` and upload the theme (see the
   [Widget Documentation](../widget/docs/README.md)).
2. Make sure the theme's `posse_api_url` setting ends in `/api/interactions`
   (for example `https://posse.yourblog.com/api/interactions`). The widget
   drops that suffix to find the proof endpoints. If it doesn't end that way,
   the box stays hidden and the browser console shows
   `Writing history: posse_api_url should end in /api/interactions`.

### Pin your key (optional)

By default, the reader's browser checks the history against the public keys
POSSE publishes with it. To have the widget also reject a history signed by
any key you don't know, add a custom setting to the theme's `package.json`:

```json
"config": {
  "custom": {
    "posse_proof_key_id": { "type": "text", "default": "" }
  }
}
```

Then, in Ghost Admin → Settings → Design & branding → Theme, set
**Posse proof key id** to your key id. To accept several keys, for example around a key change,
separate them with commas.

## 6. Check that it works

1. Save a draft in Ghost. POSSE logs:

   ```
   Writing proof: post 695c4286fc6853000152b1fc version 1 recorded
   ```

   The post id is also the last part of the editor's URL in Ghost Admin
   (`…/ghost/#/editor/post/<post id>`).

2. Ask POSSE for the summary. While the post is a draft, it answers with no
   history, the same as for a post it doesn't know:

   ```bash
   curl -s https://<posse>/api/proof/<post id> -H "Referer: https://yourblog.com/"
   # {"versions": 0}
   ```

   The `Referer` header is needed only when `security.allowed_referrers` is
   set.

3. Publish the post (public visibility) and ask again. Now you see the
   number of versions, word counts, times, `"verified": true` and, with the
   Content API configured, `"live_match": true`.

4. Download the full signed history:

   ```bash
   curl -s https://<posse>/api/proof/<post id>/log -o log.json
   ```

5. Open the post on your blog. The **Writing history** box appears under the
   social interactions box.

## 7. What readers see

Collapsed, the box shows a badge, the number of signed versions, the word
count, and when the post was first and last saved. The badge reads:

- **✓ Verified**: every hash, link and signature checks out.
- **⚠ Edited since last record**: the live post differs from the last
  recorded save, usually because it was edited while the webhooks were off.
  The next save brings the history up to date.
- **✗ Not verified**: POSSE's own check or the browser's check failed, or
  the history was signed by a key that isn't pinned.

Expanding the box downloads the signed history and re-checks it in the
reader's browser. It then lists every version, newest first, with its save
time, word count and the change from the version before, plus a link to
download the record. Browsers without Ed25519 support rely on POSSE's check,
and the box says so.

Histories are shown only for posts that are published and public. Drafts,
scheduled, members-only and unpublished posts show nothing, and neither do
posts deleted in Ghost.

## 8. Replacing the signing key

1. Note the old key's id (from the startup log or the command in section 2).
2. Install the new key and restart POSSE.
3. List the old id so the histories it signed still verify:

   ```yaml
   writing_proof:
     trusted_key_ids:
       - "<old key id>"
   ```

4. If you pinned the key in the theme, set **Posse proof key id** to
   `<new key id>,<old key id>`.

New entries are signed with the new key. A post's history can contain
entries from both keys; each entry names the key that signed it.

## 9. Verifying a history yourself

Anyone can check a downloaded history without trusting POSSE's answer. This
script needs Python and the `cryptography` package (`pip install
cryptography`):

```python
# verify_proof.py: check a POSSE writing history.
# Usage: python verify_proof.py log.json [expected key id ...]
import base64, hashlib, json, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

SIGNED = ("format", "post_id", "n", "key_id", "digest", "words", "saved", "recorded", "previous")
log = json.load(open(sys.argv[1]))
pins = set(sys.argv[2:])  # optional: key ids you expect

keys = {}
for jwk in log["public_keys"]:
    raw = base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4))
    assert hashlib.sha256(raw).hexdigest()[:32] == jwk["kid"], "key id does not match its key"
    keys[jwk["kid"]] = Ed25519PublicKey.from_public_bytes(raw)

previous = "0" * 64
for i, entry in enumerate(log["entries"], start=1):
    assert entry["n"] == i and entry["previous"] == previous, f"entry {i}: chain broken"
    assert entry["post_id"] == log["post_id"], f"entry {i}: belongs to another post"
    assert not pins or entry["key_id"] in pins, f"entry {i}: signed by a key you didn't pin"
    fields = json.dumps({k: entry[k] for k in SIGNED}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(fields.encode()).hexdigest()
    assert digest == entry["hash"], f"entry {i}: hash does not match"
    keys[entry["key_id"]].verify(bytes.fromhex(entry["signature"]), bytes.fromhex(digest))  # raises if invalid
    previous = entry["hash"]

print(f"OK: {len(log['entries'])} versions, {log['entries'][-1]['words']} words, keys {sorted(keys)}")
```

```bash
python verify_proof.py log.json                                    # any key POSSE published
python verify_proof.py log.json 3f2a9c0b1d4e5f60a1b2c3d4e5f60718   # only keys you expect
```

It prints `OK: …` or stops at the first entry that fails. Like every check of
these histories, it can't tell whether entries were dropped from the end of
the chain (see the
[reference](WRITING_PROOF.md#what-the-signatures-do-and-dont-guarantee)).

## 10. Troubleshooting

**The Writing history box doesn't appear.**
- The post isn't published with public visibility.
- The post hasn't been saved since the webhooks were added. Make any edit and
  save.
- `posse_api_url` doesn't end in `/api/interactions`. Check the browser
  console.
- The theme still has an older copy of the partial.

**Ghost shows the webhook failing with 503.** POSSE has no webhook secret.
The log says `Writing proof save rejected: no Ghost webhook secret configured`.

**Ghost shows the webhook failing with 401.** The secret in Ghost doesn't
match POSSE's, or the Ghost and POSSE clocks differ by more than 5 minutes.

**The webhook answers 404.** Writing proof isn't enabled, or the signing key
couldn't be loaded. Check the startup log.

**The badge reads ⚠ Edited since last record.** The post was changed while
POSSE wasn't receiving saves. Save the post once in Ghost.

**The badge reads ✗ Not verified after a key change.** Add the old key's id
to `writing_proof.trusted_key_ids`, and to the theme's key pin if you set one.

**The box says the history could not be loaded.** POSSE couldn't be reached,
or the post was saved again while the reader had the page open. Reopening the
box retries.

**POSSE logs `Writing proof: Ghost reports post <id> missing; not serving its
history`.** Ghost's Content API says the post doesn't exist. If the post is
live, check that `ghost.content_api.url` points at the same Ghost site.
