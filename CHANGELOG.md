# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).


## [Unreleased]


## [1.3.1] - 2026-12-29

### Added

- **Nested reply threads in interaction data** - Interaction sync now stores the replies beneath each direct reply to a syndicated post, not just the direct replies themselves. Each `reply_previews` item carries a `children` list with the same shape, rebuilt from data Mastodon's `status_context` and Bluesky's `get_post_thread` already return, so no extra API calls are made. Each direct reply keeps at most 20 nested replies, 10 levels deep (`REPLY_THREAD_MAX_REPLIES`, `REPLY_THREAD_MAX_DEPTH`), chosen breadth-first. Nested replies trigger Pushover notifications, except replies from the syndicating account itself. The widget renders threads indented under their parent and tolerates a missing `children`, so it can be deployed ahead of the image (#188)
- **`security.trusted_proxies` setting** - Optional list of IPs/CIDRs whose forwarding headers are trusted when resolving the client IP. Defaults to loopback and private ranges, which covers a reverse proxy on the same Docker network; `[]` disables header trust. Documented in `config.example.yml` and `docs/SECURITY_HARDENING.md` (#204)

### Changed

- **Base image `python:3.14-alpine` → `python:3.15-alpine`**, still pinned by digest; the supported Python range is now `>=3.14,<3.16` (#196, #209)
- **Dependency bumps** - gunicorn 26.2.0 → 27.0.1, Mastodon.py 2.2.2 → 2.4.0, atproto 0.0.71 → 0.0.75, pydantic 2.12.5 → 2.14.4, mf2py 2.0.1 → 2.0.2, pyyaml 6.0.3 → 6.0.5, websockets 15.0.1 → 17.4, pytest 9.1.1 → 9.2.0, and the pinned GitHub Actions. gunicorn 27 rejects requests whose `Transfer-Encoding` does not end in `chunked` with a 400 (#186, #203, #206, #210)

### Fixed

- **Followers-only and direct Mastodon replies shown in the widget** - Direct and nested Mastodon replies are now limited to `public` and `unlisted` statuses; anything below a non-public reply is dropped too (#188)

### Security

- **Rate limits bypassable with spoofed forwarding headers** - `X-Forwarded-For` and `X-Real-IP` were trusted from any peer, so a client could change its apparent IP on every request and evade the per-IP limits on the reply form, webmention receiver and interactions API. They are now honoured only from trusted proxies, and `X-Forwarded-For` is read right-to-left (#204)
- **SSRF guard gaps** - Outbound requests now refuse any address that is not publicly routable, adding CGNAT/Tailscale (`100.64.0.0/10`) and IPv4-mapped IPv6 loopback. Webmention sessions check the IP of each connection after it opens, so a DNS rebind after the up-front check cannot reach an internal address, and they ignore environment proxy settings (#204)
- **Python dependency advisories** - anyio 4.12.1 → 4.15.1 (CVE-2026-63374, PYSEC-2026-4024/4025), urllib3 2.7.0 → 2.8.0 (CVE-2026-97687/97689, PYSEC-2026-4175/4176/4177), soupsieve 2.8.4 → 4.1.4 (PYSEC-2026-4170/4171), werkzeug 3.1.8 → 3.1.9 (GHSA-g6x2-hccm-hh4m), Pillow 12.3.0 → 13.0.0, certifi 2026.1.4 → 2026.10.23, dnspython 2.8.0 → 2.9.2, cryptography 50.0.1 → 50.0.2 (#180, #191, #203)
- **Alpine package advisories** - The image now force-upgrades libuuid (util-linux CVE-2026-53612/53613/53614, CVE-2026-76642, CVE-2026-78408/78409/78410), busybox (CVE-2026-140044), musl (CVE-2026-107891) and sqlite-libs (CVE-2026-119373/119374/119379 via the base image refresh, CVE-2026-119586) (#180, #203, #209, #211)
- **OSV suppression for an unreachable Pillow advisory** - `osv-scanner.toml` returns with one entry: GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940), a SIGFPE in `ImageMath` integer division that has no fixed Pillow release. POSSE never calls `ImageMath`. The entry expires on 2027-03-31 so the scan re-flags it if no fix has landed (#212)


## [1.3.0] - 2026-09-01

### Added

- **Dead Mastodon syndication link detection** - Mastodon auto-delete removes older syndications server-side, leaving POSSE presenting dead links in the widget. An age-agnostic sweep (`InteractionSyncService.prune_dead_links`) now scans every mapping with a cheap existence check and suppresses links whose status is gone. It is outage-safe and self-healing: only a 404 confirmed across `dead_link_confirm_threshold` sweeps suppresses a link, transient failures change no state, and links are restored automatically if the status returns. `status_id`/`post_url` are always retained so a later repost can find them. Runs at startup and every `dead_link_sweep_interval_hours` on its own thread; manual trigger via `python -m posse.prune_dead_links` (#113)
- **Repost tool for dead syndications** - `python -m posse.repost_dead_links` re-syndicates blog posts whose Mastodon status was deleted server-side, reusing the normal syndication path and overwriting the dead mapping so the widget shows the live link. Supports `--dry-run`, `--limit`, `--account`, and `--delay` (#113)
- **Automatic retry of transient posting failures** - Publishing to Mastodon and Bluesky now retries up to 3 attempts with exponential backoff on network failures, 5xx, and rate limiting; permanent errors (4xx, validation, auth) still fail fast. Mastodon sends a stable `Idempotency-Key` so a retry after a lost response returns the original status instead of duplicating the post, and Bluesky does not retry read timeouts since the write may already have committed. Media uploads are retried too, so a temporary hiccup no longer silently drops an image (#114)
- **Server-side sanitisation of webmention content** - Incoming `e-content` is filtered through an allowlist parser (`p`, `br`, `a`, `strong`, `em`, `blockquote`, `code`, `pre`) matching the widget's own sanitiser, guarding against stored XSS for any consumer reading `/api/webmentions` directly and stopping mf2py from storing JSON-LD or inline CSS scooped out of `<script>`/`<style>`. Existing rows can be cleaned in place with `make resanitize-webmentions` (`-dryrun` to preview) (#111)
- **Automated dependency auditing** - Dependabot configuration (7-day cooldown), a weekly OSV scan of `poetry.lock`, and a Trivy image scan covering the base image and apk packages that the lockfile scan cannot see. The process is documented in `docs/DEPENDENCY_UPDATE_PROTOCOL.md` (#116)

### Changed

- **Syndicated URLs carry a `ref` parameter** - Each syndicated post URL now includes `?ref=mastodon` or `?ref=bluesky` so Ghost analytics attributes the referral instead of counting it as a direct visit; existing query strings and a pre-set `ref` are preserved (#112)
- **Production image installs only main dependencies** - A `POETRY_INSTALL_ARGS` build arg defaults to `--only main`; the compose test service overrides it with `--with dev` and gets its own `poetry_cache_test` volume so the two services no longer share a virtualenv (#116)
- **Older posts throttled by sync cycle count** instead of hour parity, making the interaction sync cadence independent of wall-clock time (#115)
- **Dead code removed** - Dropped the unused `favourited_by`/`reblogged_by` and `get_likes`/`get_reposted_by` calls (counts already come from the status/thread), plus `_prepare_content` and `_filter_nosplit_tag` (#115)
- **Dependency bumps** - gunicorn 23.0.0 → 26.2.0, Mastodon.py 2.1.4 → 2.2.2, atproto 0.0.65 → 0.0.71, Pillow 12.2.0 → 12.3.0, flask-cors 6.0.2 → 6.0.5, requests 2.33.1 → 2.34.2, Pygments 2.20.0 → 2.21.0, and the pinned GitHub Actions

### Fixed

- **Concurrent writes clobbering interaction and mapping data** - A per-database lock now guards every interaction/mapping read-modify-write sequence, so parallel posts and the dead-link sweep can no longer overwrite each other; the periodic sync re-reads under the lock before writing and drops accounts suppressed mid-sync (#115)
- **Image cleanup and webmention sending skipped on slow accounts** - An account hitting the `as_completed` timeout no longer bypasses image cleanup, webmention sending, and `task_done` (#115)
- **Over-length posts from long hashtags and URLs** - `max_text_length` is now clamped so the appended hashtags and link cannot push a post past the platform limit (#115)
- **Infinite recursion in Pushover notifications** - A per-thread re-entrancy guard stops the failure log routing back into the handler when the Pushover API is down (#115)
- **Bluesky link facets** - Balanced trailing `)` is kept on URLs, and facets overlapping an already-emitted one (such as a `#fragment` inside a URL) are skipped (#115)
- **Webmention verification false negatives** - Source pages are parsed for real anchors (ignoring comments and scripts) and target URLs are normalised for scheme, trailing slash, and `?ref=` before comparison (#115)
- **Mastodon direct replies crowding out public ones** - Direct replies are filtered before the latest 10 are taken, rather than after (#115)
- **Re-notification of old replies** - Newly (re)populated accounts are seeded silently instead of sending a Pushover alert for every historical reply (#115)
- **Posting and interaction sync against instances that omit `X-RateLimit-Reset`** - Pixelfed sends `X-RateLimit-Limit`/`Remaining` but no reset header, which made Mastodon.py raise `MastodonRatelimitError` on every request, breaking syndication and interaction sync for affected accounts. A session response hook now synthesizes a reset time (honouring `Retry-After` when present) only when the header is genuinely absent, leaving compliant instances untouched (#162)
- **Pushover integration test failing on Dependabot PRs** - CI writes empty secret files when the Pushover secrets are unavailable so the test skips instead of failing (#124)

### Security

- **SSRF via redirects in the webmention receiver** - Redirects are now followed manually with every hop re-validated against the private/loopback guard (source fetch and endpoint discovery), and outbound webmention POSTs no longer auto-follow redirects (#115)
- **`urllib3` 2.6.3 → 2.7.0 and `idna` 3.11 → 3.18** - Fixes a cross-origin header leak (CVE-2026-44431), a decompression-bomb safeguard bypass (CVE-2026-44432), and CVE-2026-45409. All three sit directly in the webmention receiver's attack path, which fetches attacker-supplied URLs (#116)
- **Base image pinned by digest** - `python:3.14-alpine` is pinned by sha256 so a Docker Hub tag compromise cannot silently swap the image; Dependabot keeps the digest current (#116)
- **Poetry 2.2.1 → 2.4.1** - Clears an arbitrary file write via crafted package install (CVE-2026-34591) and two dulwich advisories (CVE-2026-42305, CVE-2026-42563) in build tooling (#116)
- **`cryptography` 46.0.7 → 50.0.1** - Resolves four advisories: a Bleichenbacher oracle in PKCS#7 `EnvelopedData` decryption (CVE-2026-69247), exponential certificate path-building from duplicate self-signed intermediates (CVE-2026-69249), wildcard DNS names escaping `permittedSubtrees` (CVE-2026-69248), and a vulnerable bundled OpenSSL (GHSA-537c-gmf6-5ccf) (#163)
- **`atproto` 0.0.69 → 0.0.71** - Required for the above: 0.0.69 pinned `cryptography <47`, and 0.0.70 raised that ceiling to `<51` (#163)
- **pip removed from the production image** - Trivy flagged the `msgpack` and `setuptools` copies vendored inside pip (GHSA-6v7p-g79w-8964, CVE-2025-47273). The newest pip still vendors the affected versions, so no upgrade clears them; pip is only needed to build the image, never to run it, so it is now dropped from the final layer (#163)
- **Removed `.trivyignore` and `osv-scanner.toml`** - Their sole entry suppressed GHSA-537c-gmf6-5ccf, which was unfixable only because atproto pinned `cryptography <47`. That constraint is gone and the advisory is genuinely resolved, so the suppression is no longer needed. The project now carries no vulnerability suppressions (#163)


## [1.2.1] - 2026-05-02

### Added

- **bubbles.town vote count in social engagement box** - New stat slot displays the post's bubbles.town vote count alongside POSSE stats; enabled via `bubbles_town_enabled` theme setting
- **Self-hosted POSSE webmentions API support in widget** - Widget can now fetch received webmentions from POSSE's own `/api/webmentions` endpoint (`webmention_api_url` theme setting); results are merged with webmention.io data and deduplicated by source URL

### Changed

- **Widget engagement box is now statically rendered** - The `social-interactions-container` wrapper is output by the template; JavaScript injects stats into it rather than rebuilding the whole box, allowing bubbles.town to coexist without POSSE data
- **Configurable webmention reply URL** - "Send a Webmention" button URL is now set via `webmention_reply_url` theme setting instead of being hardcoded to commentpara.de; the button is hidden when not configured
- **`webmentionCategoriesUpdated` event replaces `renderPosseWidgetFn` callback** - More reliable cross-widget communication: the webmentions widget dispatches the event after categorising data, and the POSSE widget listens to re-render its reply count
- **Webmention HTML sanitised with an allowlist-based DOM walker** - Replaces the previous `querySelectorAll('script').remove()` approach; only `p`, `br`, `a`, `strong`, `em`, `blockquote`, `code`, `pre` are permitted
- **URL validation throughout widget** - All external URLs (author photos, author pages, source links) are validated via `sanitizeUrlWm`; non-HTTP/HTTPS protocols are rejected
- **Disqus integration removed from widget** - Disqus comment support has been dropped

### Fixed

- **Webmention reply count missing from social engagement total** - The social engagement widget now includes received webmention in-reply-to entries in the reply counter, shared between widgets via a `webmentionCategoriesUpdated` event (#110)
- **Pushover notifications not sent for received webmention replies** - Incoming webmentions verified as replies (in-reply-to) now trigger Pushover notifications, matching the behaviour for user-submitted form replies (#110)
- **Exception details exposed in webhook HTTP responses** - `GhostPostValidationError` handler no longer returns validation error text in the response body; details remain logged server-side and sent via Pushover

### Security

- **11 Dependabot CVEs resolved** - Bumped Pillow, requests, Flask, and pytest to patched releases; added explicit floor constraints for `cryptography >=46.0.7`, `Pygments >=2.20.0`, and `werkzeug >=3.1.6`
- **Clear-text logging of sensitive config values** - Removed config-derived values (secrets, credentials) from log messages in `config/__init__.py` and `ghost.py`
- **Incomplete URL sanitisation** - Replaced substring URL assertions with `urlparse` netloc checks in image-filtering tests to match the tightened production behaviour
- **Missing CI workflow permissions** - Added `permissions: contents: read` to the CI workflow to satisfy least-privilege requirements


## [1.2.0] - 2026-04-16

### Added

- **Ghost webhook HMAC-SHA256 signature verification** - All Ghost webhook endpoints now validate the `X-Ghost-Signature` header; requests with an invalid, missing, or replayed (>5 min old) signature are rejected with 401. Secret is configured via `ghost_webhook_secret` in config, a Docker secret file, or the `GHOST_WEBHOOK_SECRET` environment variable. Backward-compatible: if no secret is configured, endpoints remain open with a startup warning.

### Fixed

- **Duplicate outbound webmention sends on re-publish** - Webmentions are now only sent to URLs that are new or removed since the last send; unchanged links are skipped, preventing 429 rate-limit errors from receiving endpoints (#105)
- **Webmention reply count missing from social engagement total** - The "Social engagement" widget now includes webmention replies (in-reply-to and mentions) in the reply count alongside Mastodon/Bluesky replies (#106, #108)
- **Syndication link not immediately visible after posting** - The interaction data table is updated right away when a post is syndicated to Mastodon or Bluesky, without waiting for the next periodic sync (#107)
- **Split posts use wrong canonical syndication link** - For multi-image thread syndications, the stored and displayed link now always points to the featured-image post (split index 0) (#107)
- **Reply form webmention endpoint hint used wrong origin** - The reply form now derives the webmention endpoint URL from the target post's origin rather than a hardcoded fallback


## [1.1.3] - 2026-02-22

### Added

- **W3C webmention receiver** - `POST /webmention` now accepts incoming webmentions per the W3C spec; source pages are verified asynchronously with SSRF protection and microformats2 parsing for author/content extraction (#101, #102)
- **`GET /api/webmentions` query endpoint** serving verified webmentions in the JSON format expected by the social interaction widget (#102)
- `received_webmentions` table in the storage layer with full CRUD operations (#102)
- `webmention_receiver` config section with rate limiting and origin validation options (#102)
- **Pushover notifications for new social interaction replies** - Pushover alerts are sent when new replies are detected on syndicated Mastodon or Bluesky posts (#101)
- Reply form now displays a dynamic `curl` command for manually sending webmentions (#102)

### Changed

- **Generalized webmention sending** - replaced the IndieWeb News-specific `IndieWebNewsClient` with a generic `WebmentionClient` supporting multiple configurable targets, each triggered by a tag (#96)
- Config section renamed from `indieweb.news` (single target) to `webmention.targets` (list of targets with name, endpoint, target, tag, timeout) (#96)
- Renamed `has_indieweb_tag` → `has_tag`, `get_indieweb_config` → `get_webmention_config` (#96)
- Renamed `IndieWeb News Guide` to `Webmention Sending Guide` with multi-target configuration examples (#96)
- Pushover notifications for webmention results now include the target name (#96)

### Fixed

- Picture syndication order now matches the display order on the website (#95)
- Webmention sending broken by the config key migration from `indieweb` to `webmention` (#97)
- `process_events` storage path context bug: removed Flask app-context dependency in favour of config-based path resolution (#100)
- Webmention reply form crash on valid target URLs caused by JS referencing nonexistent DOM elements (#103)

### Security

- Hardened request validation for the interactions endpoint and webmention reply form (#99)
- Webmention reply refusal handling now covers any 4xx client-error response, not only webmention.io rejections (#96)


## [1.1.2] - 2026-02-08

### Added

- Self-hosted webmention reply workflow: reply form (`GET /webmention`), submission API (`POST /api/webmention/reply`), and published h-entry reply pages (`GET /reply/<reply_id>`)
- SQLite-backed `webmention_replies` table with get/store/delete operations in interaction storage
- Configurable project timezone (`timezone`) with validation and UTC fallback
- Comprehensive reply feature tests (`tests/test_webmention_reply.py`) and timezone config coverage in `tests/test_config.py`

### Changed

- Ghost Content API client, interaction sync service, scheduler, and syndication mapping timestamps now use configured timezone instead of fixed UTC
- Reply target validation now requires allowed origin, existing Ghost post lookup by slug, and canonical URL match before submission is accepted
- Reply source URL generation now prefers target origin to keep canonical host behavior behind reverse proxies
- Reply form and reply h-entry pages now reuse Ghost theme assets (stylesheet and Montserrat fonts) for visual consistency
- `README.md` reorganized into a concise entry point with dedicated feature guides
- Local runtime `data/` directory is now ignored in `.gitignore`

### Security

- Hardened webmention reply handling: stored replies are removed when delivery is rejected with 4xx responses
- Tightened reply form and reply page HTTP headers (CSP, `X-Content-Type-Options`, `X-Frame-Options`, referrer policy, and cache controls)

### Documentation

- Added focused guides: `docs/SYNDICATION_GUIDE.md`, `docs/WEBMENTION_REPLY_GUIDE.md`, and `docs/WEBMENTION_SENDING_GUIDE.md`
- Updated README feature list, endpoints, quick-start flow, and guide cross-links
- Expanded `config.example.yml` and `config.yml` comments for timezone and webmention reply configuration


## [1.1.1] - 2026-02-06

### Changed

- Interaction and syndication mapping runtime storage is now SQLite-only (`interactions.db`)
- Interaction scheduler now reads tracked posts from SQLite mappings instead of filesystem JSON scans
- Interaction storage path now resolves directly from `interactions.cache_directory` (database at cache directory root)
- Removed legacy JSON migration and mapping consistency scripts/tests tied to transitional storage flow

### Documentation

- Updated interaction sync documentation and examples to reflect SQLite-only storage and current configuration


## [1.1.0] - 2026-02-03

### Major Feature: Social Interaction Syncing

This release introduces **syndication interaction syncing** - a system that fetches engagement metrics (likes, reposts, replies) from your syndicated posts on Mastodon and Bluesky and syncs them back to your Ghost blog. Combined with a new embeddable widget, readers can now see social engagement directly on your blog posts.

Key capabilities:
- Automatic polling of Mastodon and Bluesky APIs for interaction data
- Reply preview extraction with author metadata
- Scheduled background sync with configurable intervals
- REST API endpoint for fetching interaction data per post
- Ghost theme widget for displaying social engagement and webmentions

### Added

- **Social interaction sync engine** - fetches likes, reposts, and replies from Mastodon and Bluesky (#64)
- **Social interactions widget** for Ghost themes - displays POSSE engagement, webmentions, and optional Disqus comments
- **Webmentions integration** in widget - fetches and displays likes, reposts, and comments from webmention.io (#73)
- **Automatic syndication mapping discovery** for older posts - enables interaction sync for posts syndicated before this feature existed (#71)
- **Legacy post backfill endpoint** - manually trigger syndication discovery for historical posts
- **Ghost REST API integration** for fetching post metadata during interaction sync (#72)
- **CORS support** with configuration-based allowed origins for cross-origin widget API requests
- **Syndication links summary** in interactions API response for widget reply buttons
- **IndieWeb News syndication** via webmention when posts are tagged appropriately (#66)
- **Timeout handling** for Mastodon API requests to prevent sync failures

### Changed

- Simplified and streamlined codebase for better maintainability (#74)
- Improved interaction storage configuration handling
- Skip syndicating internal Ghost tags (`#dont-duplicate-feature`)

### Fixed

- Interaction data loss issue during sync operations (#72)
- Mastodon API interaction sync by removing unsupported `limit` parameter
- IndieWeb News webmention endpoint URL (#68)
- Service tags not being dropped correctly from syndicated posts
- `#nosplit` tag not being dropped from syndicated posts


## [1.0.3] - 2026-01-25

### Added

- Option to split Ghost posts with multiple images into individual syndicated posts (#60)
- `#nosplit` hashtag to bypass post splitting on a per-post basis (#62)
- Claude Code GitHub Workflow for automated assistance (#61)

### Changed

- Updated AGENTS.md to reflect Claude Code development guidelines


## [1.0.2] - 2026-01-19

### Added

- POST /healthcheck endpoint to verify enabled services (#58)

### Changed

- Ensure featured image appears first in syndication media list (#59)
- README documentation cleanup

### Fixed

- Docker publish workflow for tag pushes by disabling sha tag when no branch (v1.0.1a)


## [1.0.1] - 2026-01-15

### Added

- Optional LLM-powered alt text generation for images to improve accessibility (#56)
- Rich text formatting support for Bluesky posts using `TextBuilder` (#51)

### Changed

- Filter external images from Ghost post syndication to avoid re-hosting external content (#54)
- Update Docker publish workflow to tag images using Git tags matching vX.Y.Z
- Revert and refine Docker publish workflow for stable tagging behavior (#49)

### Fixed

- Fix Docker tag generation for version tag pushes (#47)
- Fix docker metadata action failures caused by trailing whitespace in tags (#48)
- Fix docker metadata-action template syntax error (#57)


## [1.0.0] - 2026-01-12

### Added

- Ghost webhook receiver with JSON schema validation
- Multi-account support for Mastodon with tag-based filtering
- Multi-account support for Bluesky with tag-based filtering
- Pushover notifications for post events (received, validated, queued, errors)
- Tag-based post filtering per account (case-insensitive matching)
- Automatic Docker Hub publishing via GitHub Actions
- Complete Mastodon posting integration with status publishing
- Complete Bluesky posting integration with post creation
- Bluesky authentication and credential verification
- Production-ready Flask application with Gunicorn
- Docker and Docker Compose support for easy deployment
- Secure credential management with Docker secrets
- Comprehensive test suite with pytest
- CI/CD pipeline with automated testing and Docker publishing

### Documentation

- Complete README with setup instructions
- Configuration examples for Mastodon and Bluesky
- Pushover notification setup guide
- Tag-based filtering documentation
- Production deployment example with Ghost blog

### Security

- CVE-2025-45582: Using Alpine base image with BusyBox tar 1.37.0 (not vulnerable)
- CVE-2025-60876: Mitigated by installing GNU wget to replace vulnerable BusyBox wget
- CVE-2026-22184: Upgraded zlib to >= 1.3.1.3 to fix critical buffer overflow
- Secure credential management using Docker secrets
- JSON schema validation for all webhook payloads

[Unreleased]: https://github.com/wpowiertowski/posse/compare/v1.3.1...HEAD
[1.3.1]: https://github.com/wpowiertowski/posse/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/wpowiertowski/posse/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/wpowiertowski/posse/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/wpowiertowski/posse/compare/v1.1.3...v1.2.0
[1.1.3]: https://github.com/wpowiertowski/posse/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/wpowiertowski/posse/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/wpowiertowski/posse/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/wpowiertowski/posse/compare/v1.0.3...v1.1.0
[1.0.3]: https://github.com/wpowiertowski/posse/releases/tag/v1.0.3
[1.0.2]: https://github.com/wpowiertowski/posse/releases/tag/v1.0.2
[1.0.1]: https://github.com/wpowiertowski/posse/releases/tag/v1.0.1
[1.0.0]: https://github.com/wpowiertowski/posse/releases/tag/v1.0.0
