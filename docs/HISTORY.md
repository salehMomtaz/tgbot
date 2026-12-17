# History and decision record

**As of 2026-12-17.** tgbot is a private Telegram media downloader, streamer and DM relay. This is its canonical history: the chronological
record of decisions and incidents that shaped the current design, and the rules that should outlive any single fix.

It replaces the accumulated per-incident reports, audit notes, memory consolidations and session progress logs under `docs/memory/` and
`docs/sessions/`, the `blueprint.md` progress log, and the older topic/reference memos (`docs/REFERENCE.md`, `docs/reference/*`,
`docs/COOKIES.md`, `docs/DOWNLOADER.md`, `docs/TIKTOK.md`, `docs/INFRA.md`, the setup guides). Those were retired and deleted on 2026-12-17;
git history retains them as source material for this ledger. Do not create new per-session report, memory or
handoff files — update the matching canonical document.

Current behaviour lives in [README.md](../README.md) (overview), [AGENTS.md](../AGENTS.md) (invariants and file map),
[docs/ARCHITECTURE.md](ARCHITECTURE.md) (how it works now) and [docs/OPERATIONS.md](OPERATIONS.md) (provisioning, configuration, runbooks).

Each entry below is **symptom → root cause → durable fix or rule**, dated when the work happened. Entries are snapshots: a later entry may
tighten an earlier rule, and the newest entry plus current docs win. Module paths are those in use at the time; on 2026-08-10 the large
single-file modules (`modules/admin.py`, `modules/direct_forward.py`, `utils/downloader.py`) were split into packages without behaviour
change.

## Ledger

### August 2026 — foundations, relay design, first removals

- **2026-08-07 — first health pass: wrong routes and lying sizes.** SoundCloud/Dailymotion links arrived as HTML or `0K`/`8K` buttons, and
  `http://127.0.0.1:4417/` was accepted as a direct file. Root cause: a narrow direct-file allowlist, yt-dlp reporting one HLS segment as
  `filesize`, and no SSRF check on the direct path. Fix/rule: `_sane_filesize` rejects fragment-sized claims and HLS is never CDN-probed;
  direct files pass an SSRF guard; repeated menu taps swallow `MESSAGE_NOT_MODIFIED`; secret files are 0600. On 2026-08-12 the allowlist was
  replaced by compiled yt-dlp extractor patterns (`supported_sites.py`, `generic` excluded): yt-dlp sites take the format flow, every other
  HTTP(S) URL is a direct file, and only http/https count as links.
- **2026-08-08 — X becomes a self-DM relay.** The worker reads the operator's own "Message yourself" thread, authenticated by the shared
  `xcookies.txt` jar; there is no separate X bot account, no password session and no `direct_x_cookies.json`. Rule: the account whose `twid`
  is in the jar must be the account that self-DMs. X username/password config was removed. Other accounts later join through the XChat link
  handshake (2026-09-16).
- **2026-08-09 — XChat E2EE bridge.** XChat-encrypted self-DMs read as empty through twikit's legacy DM API because X Chat encrypts content
  when both sides opt in. A Deno sidecar (`xchat_bridge.mjs`, `emusks`) logs in with the same `xcookies.txt`, recovers the XChat identity
  with the operator's PIN, decrypts events and appends canonical JSON lines to `cache/xchat_inbox.jsonl`; the worker reads that file before
  polling twikit. Rules: canonicalise thrift byte-maps to strings; give the TLS helper an explicit port so an orphan cannot hold it; poll on
  a random 10–600 s window (fixed polling is a fingerprint); bridge `last_seq` and the worker cursor share the legacy DM id space.
- **2026-08-10 — TikTok relay over its IM WebSocket.** TikTok self-DM reads `cmd-500 NEW_MSG_NOTIFY` pushes on the IM WebSocket with the
  same `ttcookies.txt` jar (no separate bot account). Details: unquote `ttwid`; use a tolerant byte-walker for proto3 group wire types;
  dedupe on `server_message_id`; the first run primes and skips backlog; reconnect cadence uses the TikTok-specific jitter interval. Later:
  this push-only design lost messages while the socket was down (see 2026-11-07).
- **2026-08-11 — shared state, cache purges and blocking I/O (self-DM audit).** X posts re-relayed 2× then 4× because the IG worker's stale
  in-memory state rewrote X's cursor; the cache cleaner deleted the bridge's `last_seq` file, making it re-prime to newest and skip backlog;
  blocking TikTok HTTP calls stalled the event loop up to 30 s; TikTok reconnect read the shared poll knobs instead of
  `TIKTOK_DIRECT_POLL_*`; X read `xcookies.txt` only at boot. Fix/rule: state is merge-only per platform (`_state_save_owned` /
  `_merge_state_save`, serialized; never `_save_state` from a worker); cursor/progress files are cache-protected; sync network work goes
  through `run_in_executor`; worker-specific knobs must be read; X live-reloads its jar each poll and resets that account's cursor on a
  `twid` change.
- **2026-08-11 — X photo-only tweets.** Pasted photo-only tweet URLs ended as "no downloadable media": twikit 2.3.3's `User.__init__`
  indexes missing `urls` / `pinned_tweet_ids_str` keys and aborts the whole tweet fetch, so the fallback's model path never saw the media. A
  raw `tweet_detail` GraphQL walk scoped to the focal `tweet-<id>` subtree collects photo nodes without the model layer. Rule: never walk
  the whole response (it contains replies and quoted tweets); a media-less tweet may relay a text note, but must not fail the queue task.
- **2026-08-12 — routing by extractor patterns; per-site jars.** `is_social_media_link` compiles yt-dlp extractor `_VALID_URL` patterns
  instead of a hand-written list, so a yt-dlp upgrade adds sites. URL normalization handles TikTok shortlinks, `/embed/` rewrites and IG
  highlights. Cookie jars live under `cookies/<platform>/` or `cookies/ytdlp/<site>.txt`, never at the project root; the per-site jar is
  keyed by hostname.
- **2026-08-13 — IG gap fetch, cookie refresher, first MQTT experiment.** The IG worker paginates gaps up to a cap and advances its cursor
  only on success; Instagram extraction tries no-auth first and cookies second (a stale session returned HTTP 400 on authenticated web
  calls). A headless Playwright refresher was added for jars yt-dlp never rewrites; its later misbehaviour (full-jar replacement, foreign
  cookies, device rotation) drove most September–October cookie work. An MQTToT hybrid push listener was added the same day and removed
  2026-11-06 after becoming a second client with its own login and device.
- **2026-08-13 — subscriptions, shared extras and the Bale frontend.** Subscription tiers/free tier, Stars and TON payments and
  multi-channel join checks were added; extras from the separate balebot project (GitHub explorer, YouTube search/transcript, translate,
  web→Markdown) were ported into native pyrogram modules; Bale.ai was re-added as an optional second frontend with an aiogram poller, a
  19/20 MB uploader and its own log channel. Rule that outlived Bale: extras are shared modules — never duplicate an extra's logic per
  frontend. Bale was removed 2026-10-18; the extras remain.
- **2026-08-26 — WebApp removal and the end of IG password login.** Per the operator, the Admin WebApp console and subscription Mini App
  were removed (`modules/admin_webapp/`, `modules/subscription/webapp.py`, `utils/webapp_auth.py`, the webapp secret, `/admin_token`);
  FastAPI/uvicorn stays only as the streaming server. The IG password/TOTP fallback was removed because login attempts deepened HTTP 429s;
  the sessionid-only path remained. Rule: no Mini App, no IG password login, no username/password/TOTP config keys (dead keys and stale docs
  went on 2026-09-05). Stale README claims about the WebApp survived until 2026-10-18 and were corrected then.
- **2026-08-30 — coherency audit.** Friend Media passed a pydantic media object where instagrapi wanted a pk, then hit the carousel
  assertion; an alert read `e` after its `except` block and never fired; `IG_DIRECT_MQTT_ENABLED` also shortened the checkpoint freeze; the
  MQTT task leaked; docs still said `python generate_session.py`. Fix/rule: dispatch by media type; capture exception text inside the
  handler; safety knobs are separate from feature flags; cancel background tasks in `finally`; derive verdicts from checks, not prose;
  delete dead paths that contradict docs (the terminal session generator was removed). Verification lesson: fixing the first silent failure
  exposes the next.

### September 2026 — cookie/session hardening and audit discipline

- **2026-09-01 — six-hour log audit and the tracked-cookie trap.** Deprecation warnings (`reply_to_message_id`), Bale GitHub menu validation
  errors, and a latent leak risk: Bale passed pyrogram keyboards to aiogram, and 90 scaffolded empty per-site jar files were git-tracked, so
  a real admin upload at the same path could be committed. Fix/rule: send replies through one choke point using `reply_parameters`; convert
  Bale keyboards; untrack all cookie jars and gitignore them (the first untrack commit accidentally re-added them — redo it and verify `git
  ls-files` is secret-clean). A tracked secret path is a defect even while the files are empty.
- **2026-09-04 — deep logic audit: 20 hidden defects.** Examples: a malformed `dl:` callback crashed on `parts[3]`; `duration=None` crashed
  sizing/display for lives and stories; the terminal error showed the first attempt's message, not the last's; the split-size estimator ran
  after `yield`, when the uploader had deleted the file; `custom_filename` allowed `../` traversal; the direct-file path never checked disk
  headroom; `/transcript` leaked cookie snapshots and swallowed the PO-down error; extras were open to strangers; two group-0 handlers
  swallowed non-matching messages; the supervisor's `gather` lacked `return_exceptions`; TikTok's in-memory `seen` set was unbounded;
  split parts after the first lost their thumbnails. Fix/rule: validate callback lengths, normalise absent durations, use the last error, measure before
  `yield`, sanitise every user-supplied filename, pre-check disk, always commit snapshots, gate extras, supervise with `return_exceptions`,
  trim parallel sets. Separate crash-grade defects from tuning.
- **2026-09-04 — audience-gated IG reels became preview images.** Reels arrived as a preview with "can't be seen by certain audiences"; the
  jar also looked "corrupted" after an incognito test. Cause: yt-dlp's IG ladder tried cookies only on HTTP 400, not on the audience-gate
  text, and the native reel fallback refused clips. Separately, after a session died, the headless refresher replaced the whole jar with an
  anonymous cookie set and marked it fresh. Fix: the audience-gate text escalates to cookies; the native fallback sends the clip; cookie
  history (`cookies/history.jsonl` plus rotating snapshots, fingerprints only) was added to correlate deaths with jar writes; the refresher
  refuses to write after a logged-out visit and overlays instead of replacing. Rule: history first, guessing second; never write a jar from
  an unauthenticated session.
- **2026-09-05 — IG session death during a Friend Media archive.** 158 `user_stream_by_id_v1` LoginRequired errors in 12 h: Instagram
  rejected the session mid-archive, and Friend Media kept retrying 12 friends per cycle (~100 authenticated 403s/hour). History proved the
  jar intact — this death was server-side. Fix: a circuit breaker trips on the first auth-classified failure and blocks Friend Media IG for
  an hour (later re-armed only on a sessionid value change); one operator DM per dead-session streak; filter instagrapi's fallback probe
  noise; archive pacing windows and inter-friend gaps; a burst aborts on auth failure. Rule: stop all work at the first auth failure;
  one-shot alerts and pacing are cheaper than retry storms. Password-fallback config keys and stale docs were removed.
- **2026-09-15 — log audit: thread exhaustion and cookie dedupe.** A `can't start new thread` storm and SaveFilePart timeouts came from a
  logger thread per record hitting the process limit under a Telegram slowdown. The IG jar had two diverging cookie blocks plus foreign
  `google.com` / ISP cookies: `overlay_cookies` updated only the last duplicate line while the first froze, the refresher overlaid every
  browser cookie, and its `page.content()` login check ran after `context.close()` so it never fired. Fix: a bounded `QueuedChannelHandler`
  with a fixed worker pool (drop with count on overflow); dedupe by `(domain,path,name)`, last value wins; overlay rewrites every matching
  line; merge appends newly issued cookies; per-site refresher allowlists; check before closing the page; one-time
  `tools/normalize_cookie_jar.py` repair (IG 30→11 cookies). Rule: jar edits are single-writer, lock-held and conserving; foreign cookies
  never enter a jar.
- **2026-09-15 — Abort becomes a pause; lost X backlog prompts at-least-once.** After "Abort Operations" relays stayed down for hours, and
  the XChat cursor file was wiped so the bridge re-primed and skipped backlog: workers treated the stop flag as permanent exit, Abort ran an
  unguarded `rmtree("cache")`, and the X cursor had advanced on enqueue. Fix: the flag auto-clears after 30 s and workers wait rather than
  return; abort and the cleaner share `PROTECTED_CACHE_FILES`; a relay watchdog sends one alert per silent platform; X becomes at-least-once
  (no advance past a failed relay; 3-strike cap for poison messages). Rule: cursors are never age- or abort-swept; abort is a pause.
- **2026-09-15 — multi-video tweet error, IG reactions, X linking, TikTok history.** A multi-video tweet showed "YouTube is requiring
  sign-in": yt-dlp returns non-YouTube multi-entry results as a playlist even with `noplaylist=True`, the code looked for top-level formats,
  and the error text was YouTube-worded. Fix: unwrap to the first playable entry; site-specific error text. Also: IG DM reactions use
  instagrapi's `direct_send_reaction` (no browser); an X link handshake was added for a second account; TikTok conversation history was
  deliberately not implemented by guessing an unsigned frame. Rule: never guess protocol commands; use a documented or observed endpoint.
- **2026-09-15 — Friend Media highlight 403 and ad-hoc archive.** Archiving an unfollowed account failed the whole zip at highlights and
  tripped the global breaker: a `feed/reels_media` 403 is expected when the bot does not follow the account, and profile/posts had already
  succeeded. Fix: skip highlights (noted in the zip caption) without tripping the breaker; a `FRIEND_MEDIA_IG_HIGHLIGHTS` switch; a one-shot
  "archive IG username (no add)" builds a synthetic friend and writes nothing to the friends list. Rule: a late-phase failure must not
  invalidate completed work or block the session; distinguish "not accessible" from "session dead" with evidence.
- **2026-09-16 — multiple X peers through XChat conversations.** The bridge enumerates direct conversations and emits `sender` and `conv`;
  the worker relays a peer only after the link handshake adds it to `state.x.peers`. Rules: sequence ids are per-conversation, so cursors
  are per-conversation (`state.x.cursors[conv]`) while the self-DM keeps `state.x.last_id`; a new conversation primes to `latest-1` (falling
  back to an explicit read when the inbox reports 0); groups are skipped; pairing must write the worker's live state. Bug fixed: the
  handshake set `peers` on a throwaway loaded dict and the worker's next save erased it — the 2026-08-11 state-race class again.

### October 2026 — identities, filenames, media classification, removals

- **2026-10-08 — device identity was the IG session killer.** Recurring `ig_session_dead` ("Exceeded 30 redirects") within a day of every
  fresh jar: the headless refresher used a fresh browser profile each run, so Instagram issued a new `mid`/`ig_did`/`datr`; overlaying those
  while keeping the operator's `sessionid` made the session self-invalidating. Snapshot history showed the rotation start exactly when
  deaths began. Fix: a `_DEVICE_IDENTITY` denylist (`mid`,`ig_did`,`datr` for IG; `ttwid` for TikTok) is excluded from the diff and overlay;
  instagrapi's authenticated write-back may still update the `mid` it was issued. Also: IG workers were forbidden automated re-login — log
  once, DM once, wait for a fresh jar; `IG_AUTH_ENABLED` became the master pause. Rule: a session is bound to its device; never rotate
  device identity from a different client.
- **2026-10-08 — XChat bridge crash loop and non-ASCII filenames.** No X relays: the bridge crashed after a reboot because X's ondemand
  chunk could not be resolved by `x-client-transaction-id` 0.3.1 (then emusks 2.3.15's TLS helper failed); X photo relays crashed on Persian
  `.NA` paths because `prepare_filename` no longer matched the truncated on-disk file and the `(320,320)` sentinel misrouted it to
  `send_photo`. Fix: `x-client-transaction-id` 0.3.2 and emusks 2.3.15; resolve the actual file in the task dir; require `exists()` for the
  photo heuristic; guard with a clear "Download failed" note. Rule: a silently dying sidecar starves the relay — monitor its process and
  cursor.
- **2026-10-08 — cursor advanced on enqueue, not relay (79 X messages lost).** The queue is in memory; `_enqueue_relay` returned immediately
  and workers advanced their cursor when a job was *queued*. Restarts discarded queued jobs and the cursor skipped them; the latent bug also
  existed in the IG and TikTok workers. Fix: `_enqueue_relay` returns a Future resolved only when the job ran; every worker awaits it before
  advancing; a failed relay leaves the cursor behind; `tools/recover_x_gap.py` rewinds a cursor from the append-only inbox (it replayed 79
  messages). Rule: delivery is relay completion, never enqueue; build recovery from an append-only source.
- **2026-10-10 — Errno 36 on an emoji title.** An X tweet was skipped after three "File name too long" attempts: yt-dlp sanitises characters
  but not length, so an emoji-heavy title overflowed Linux's 255-byte component limit when the extractor wrote the thumbnail, and the
  3-strike cap dropped it. Fix: a byte-bounded output template `%(title).150B.%(ext)s` in `download_media` plus a length cap on the
  direct-file display name. Rule: bound filenames by UTF-8 bytes; never use yt-dlp's `trim_file_name` (it truncates the whole cache path);
  verify with `prepare_filename` and a real write.
- **2026-10-16 — one sanitizer; classify media by content.** A TikTok photo post failed with `[400 PHOTO_EXT_INVALID]`: yt-dlp's "best"
  format was the soundtrack MP3 and the `(320,320)` ffprobe sentinel was read as "photo", so an MP3 went to `send_photo`; several ad-hoc
  sanitizers capped characters or nothing. Fix: shared `utils/filenames.py` (NFKC, UTF-8 byte budget with a stable hash, ZWJ/ZWNJ and RTL
  preserved, bidi controls removed, Windows device names, traversal stripping, extension preservation) adopted by every untrusted-name path;
  `classify_media_file` / `probe_media_info` route image/audio/video/other by magic bytes and ffprobe streams; `ensure_photo_path`
  normalises WebP/GIF/BMP or returns None. Rule: a sentinel is not a classification; the tuple API remains for legacy callers only.
- **2026-10-18 — Bale.ai frontend removed.** Per the operator, the optional Bale frontend caused more operational problems than it solved;
  if ever revisited it belongs in its own project. Removed: `modules/bale/` (aiogram poller, 19/20 MB uploader, limited console),
  `utils/logger/bale.py` and `bale_log`, the Bale API reference, `aiogram`, all `BALE_*` settings, and Bale branches/comments across shared
  modules; docs were rewritten to Telegram-only. Rule: one frontend, one poller, one log channel, one uploader; do not re-add it without an
  explicit ask. The Iran-connectivity rationale is history only.
- **2026-10-18 — Instagram photo posts and carousels.** `/p/` photo posts failed with "The site changed its layout or the URL is malformed"
  — every `/p/` link containing a photo failed (27 of 31 ever sent). Cause: yt-dlp's IG extractor reads only `video_versions`; a photo post
  has no formats and one photo entry kills a carousel's playlist; the classifier then blamed layout. Fix:
  `utils/downloader/instagram_post.py` defines a subclass named `InstagramIE` (the name shadows the built-in via `ie_key()`; `IGPhotoIE`
  would merely append a second extractor), no-ops `raise_no_formats`, records `image_versions2` candidates as `ig_photos` (original first,
  not the reversed `thumbnails`), and the link flow delivers photos in a media group plus any carousel videos through the normal pipeline;
  video-only posts keep the format keyboard. Rule: shadow/extend the upstream extractor, don't fork it. Also: README still advertised the
  WebApp removed on 2026-08-26; corrected.
- **2026-10-28 — Instagram duration always 0.** Every IG reel keyboard said `0m 0s` and sizes used a blind 60 s estimate: Instagram's
  `product_media` no longer carries `video_duration`, while the DASH manifest still has `mediaPresentationDuration`; the custom extractor
  was registered only for `/p|tv/` photo reads, not format extraction or download. Fix: fill a missing duration from the manifest (keep any
  duration upstream reports) and register the shadowing extractor in both `formats` and `download`. Result: real durations and `tbr ×
  duration` sizes; no exact probes needed where duration is known. Rule: one extractor registration for every extraction path.

### November 2026 — IG suspension, relay recovery, dependency uplift

- **2026-11-06 — repeated IG suspensions were self-inflicted device churn.** Repeated checkpoints ended in a permanent ban. Evidence-based
  cause: Friend Media rebuilt a new `IGClient` after a 30-minute TTL and called `login_by_sessionid()` hourly (~24 "new devices"/day) while
  the DM worker used another persisted device; 578 `instagrapi_writeback` events. Aggravators: mtime re-arming on the same dead sessionid, a
  second MQTToT hybrid client with its own login/device, yt-dlp still given the IG jar while paused, no proxy parity, unbounded backfill
  bursts. Fix: one authenticated client path per worker; resume the persisted session (read-only validation); no automated re-login; breaker
  re-armed only on a sessionid value change; hybrid listener removed; backfill cap; jar withheld from yt-dlp while paused. Same-day audit
  fixes: a cancelled queue worker could wedge the queue forever; `MAX_QUEUE_DEPTH` was not enforced; priority 0 was coerced to 1;
  `database.json` writes were non-atomic and a corrupt file reset auth state to empty defaults; two IG archives could run concurrently;
  split parts leaked on `CancelledError`; stream tokens used 48 bits and were never swept. Rule: exactly one coherent session/device per
  account; state writes must be crash-safe; every queue path must resolve or respawn.
- **2026-11-07 — Instagram self-DM and relay captions.** The IG worker also relays the account's own "Message yourself" thread. That thread
  has no other participant and an opaque 39-digit id, not `{uid}_{uid}`; the id is adopted from the inbox on first sighting and persisted;
  it has its own `self_last_id` cursor; only there are viewer-sent items processed, reactions skipped, and self-pairing ignored. Captions:
  relays carry the post's text (A) first, then the relay header (B); long text uses Telegram rich messages; highest rendition is chosen
  (instagrapi's `video_versions` are already sorted by area; `thumbnail_url` is a misnomer). Bug fixed: instagrapi's 1 s default
  `request_timeout` aborted CDN reads; both IG clients now use 30 s.
- **2026-11-07 — TikTok author lookup was a fatal gate; pushes are exactly-once.** All TikTok self-DM shares were skipped ("could not
  resolve author"): TikTok's oEmbed stopped returning the author, the worker treated that as fatal and still marked the push seen, and the
  WebSocket delivers each push once — seven shares lost. Fix: build `https://www.tiktok.com/embed/<itemId>` directly (the author is
  cosmetic); mark `seen` only after a successful relay; add an HTTP IM history reconciler (`get_by_conversation`, inbox `get_by_user_init`)
  on connect and on a jittered interval; a watermark, `relayed_item_ids` and 3-strike counters give at-least-once delivery. Result: the six
  distinct lost shares were recovered on the first reconcile. Rule: dedupe/seen only after delivery; never make optional metadata a gate; an
  exactly-once transport needs a history reconciler.
- **2026-11-08 — captions corrected; TikTok slideshows.** Telegram does not list inline media of a rich message in the Media tab, and
  rich-media uploads hit a much lower size cap (a 73 MB video was rejected). Design now: ≤1024 chars → one normal media message with the A+B
  caption; longer → normal media with only the B header, then a rich *text-only* reply carrying full A+B (or the split follow-up), linked to
  the media. Inline-media helpers were removed and must not return. TikTok photo posts: yt-dlp sees only their soundtrack;
  `utils/downloader/tiktok_photo.py` reads the embed page's hydration JSON for slides and music, delivers slides in a media group then the
  audio as its own message; `/photo/` links skip the format keyboard. Deploy lesson: a refactor removed `send_rich_album` while a caller
  still referenced it; deterministic NameErrors burned the 3-strike budget and abandoned a share, recovered by replay. Re-check new
  `NameError`/`ImportError` lines after every deploy.
- **2026-11-08 — TikTok 15-share loss recovery and relay bookkeeping audit.** A 2026-10-23 batch of 15 shares had never arrived (push-only
  before 2026-11-07). HTTP history still held them; a new targeted `tools/tiktok_replay.py --ids` (no watermark rewind, no dedupe clear)
  recovered 14; the 15th was deleted on TikTok (`203008`). Ground truth was a read-only scan of the operator's chat for every itemId, not
  log lines. Relay bugs found by the same audit: a dropped queue item or queue-full rejection left the relay Future pending forever, wedging
  workers (now `_RelayAborted`); a photo post that delivered nothing returned success; the first-run TikTok prime returned instead of
  entering the loop; X's 3-strike counter was not persisted before `break`; `_full_text` was not imported; IG referenced undefined
  `xma_entries`; a corrupt `database.json` was silently replaced (now quarantined); the refresher deleted `direct_ig_session.json` on every
  run (now only when the sessionid value changes). Rule: every failure path must settle its Future; audit for silent-success shapes, not
  only errors in the log.
- **2026-11-09 — Instagram suspension forensics and the hard-stop latch.** After a fresh jar on 11/07 and ~17 h of operation, the main
  account hit a suspension plus video identity verification. Evidence: 1,237 authenticated private requests in 17 h (259 in the first hour),
  ten friends' feeds/stories hourly, ~15 restarts, and one sessionid used by 3–4 distinct device identities (two Android session files, a
  fresh headless profile per run, yt-dlp web). The VPS was a datacenter IP while headers claimed US geo (stale values restored from the
  session file); no proxy was set. Also: `_ig_login` probed a dead persisted session with `account_info()`, then called `login_by_sessionid`
  with the same rejected sessionid (ending "Exceeded 30 redirects"); Friend Media and the refresher probed it too. Fix (operator rule): a
  persistent latch at `cache/ig_session_dead.json`, keyed on the sessionid **value** (never mtime) and cache-protected, blocks every
  authenticated IG call (DM worker, Friend Media, refresher, yt-dlp). `mark_dead()` notifies once across restarts; a new sessionid
  auto-clears it. No fallback to the same sessionid; an older persisted session is never probed; a fresh jar gets exactly one bootstrap
  login. Challenge/PleaseWait latch instead of retrying. Rule: once Instagram rejects a session, the only correct action is zero traffic and
  wait for a fresh jar.
- **2026-11-09 — one device, one region, low volume.** Both IG workers share `direct_ig_session.json`; the second session file
  (`friend_media_ig_session.json`) was deleted; a fresh jar keeps the persisted device uuids and only replaces session cookies (admin upload
  no longer deletes the session file); a different `ds_user_id` gets a fresh device. `utils/ig_geo.py` auto-detects country/locale/timezone
  from the egress IP (7-day cache, per-field overrides); polling defaults to 900 s jittered; warm-up is shorter; `COOKIE_REFRESH_IG=false`
  so the headless browser never visits Instagram; Friend Media IG was turned off on the live box. MQTT is safe only as `ig_realtime.py`:
  subscribe over the SAME authenticated client (no second login/device), bounded reconnects, auth failure arms the latch, reader thread does
  no HTTP. yt-dlp was cut out of Instagram entirely — `_resolve_jar_path` returns None for `instagram.com`, extraction/download refuse IG,
  direct links use instagrapi's highest rendition without a format keyboard. Rule: volume is the smaller lever; identity consistency and
  zero retries are the design.
- **2026-11-10 — dependency uplift and app-native sessions.** instagrapi 2.18.14 → 3.2.9 and curl_cffi 0.13.0 → 0.16.3 (lifting the old
  `<0.14` TikTok pin after a live extraction succeeded), curl-adapter 1.2.3, bgutil-provider 2.0.2, plus current
  FastAPI/Starlette/uvicorn/playwright/Pillow/pydantic/websockets; the upgrade used a frozen bot, staging check, `pip check`, all tests and
  live smoke tests. 3.x breakages fixed: `_configure_private_session_retry` gained `private_transport`; `set_app()` no longer refreshed
  `user_agent`; the challenge mixin was renamed; duplicate `rur` cookies broke `RequestsCookieJar.get`. Identity: `apply_identity()` must
  run after every `load_settings()` / `login_by_sessionid()` (instagrapi restores stale geo/UA from the session file) and stamps resolved
  geo into settings and attributes, a current Chrome public UA, curl transport and the current app version. Shortcodes decode locally;
  challenge auto-resolution is disabled. Provenance: a Chrome-exported `sessionid` is a web session; the supported creation is
  `tools/mint_ig_session.py` — reuse the persisted Android device, apply identity, one interactive login (+2FA), write cookies back, no
  stored credentials. The mint clears the latch even when Instagram reissues the same sessionid. Outcome: app-native session + MQTT
  verified, then Instagram showed "we suspect automated behavior"; IG was hard-disabled (`IG_AUTH_ENABLED=false` plus latch). Proxy
  economics: a stable residential proxy only for small authenticated API/MQTT/fetch calls (`DIRECT_FORWARD_PROXY`); signed CDN media goes
  direct (`IG_CDN_DIRECT=true`); the identity IP is the API IP.
- **2026-11-17 — split egress needed per-domain routing.** IG media fetches ignored the proxy setting because `_fetch_bytes` never consulted
  proxy routing. `_proxy_for_url` now routes by host: direct for signed CDN media when `IG_CDN_DIRECT=true`, the DM proxy for small API/MQTT
  calls. Rule: every fetch path shares the same egress decision; test proxy routing.
- **2026-11-20 / 2026-11-23 — quiet log lies and X's proxy/frontend double break.** A `requests.Response` is falsy on 4xx/5xx, so `status if
  r else "?"` hid real codes; empty transport errors logged blank. Fixed to compare with None and log type plus repr. X removed tweets are
  detected (deleted/protected/suspended/404/410) and skip the photo fallback with a notice. A Cloudflare `__cf_bm` cookie duplicated into
  the shared `httpx` jar made every poll die; DM media now uses a throwaway client, and the worker rebuilds from the jar and retries once on
  `CookieConflict`. A residential proxy answering `410 Gone` on every CONNECT is a dead endpoint, not X deleting content: a breaker logs one
  warning, relays direct and re-probes every 30 min. X's Rolldown frontend removed the `ondemand.s` chunk map on `/` and `/home`, so
  twikit's `ClientTransaction` died with "Couldn't get KEY_BYTE indices"; a patch pins its bootstrap to the legacy `/i/jf/` shell in both
  module namespaces, falling back to stock if it disappears. Missing TikTok embed hydration JSON is now INFO (videos still relay via
  yt-dlp). Rule: when a vendor error blames cookies or content, probe the proxy and actual formats before changing auth.

### December 2026 — player clients, XChat encryption, final cleanups

- **2026-12-09 — YouTube lost its audio column.** The format keyboard showed only video buttons and a `—` audio placeholder, then a single
  `360p` or a "cookie jar bot-flagged / storyboard" message: `YTDLP_POT_PLAYER_CLIENT=mweb` pinned one player client, and YouTube now
  answers a client requested alone with storyboard-only formats (0 video, 0 audio). The jar and PO token were fine. Fix: do not inject
  `extractor_args.youtube.player_client` unless explicitly configured; the default is empty so yt-dlp's multi-client default runs (5 videos
  + 5 audios verified). Rule: never pin a single YouTube player client; check `info["formats"]` before blaming cookies; the cookies+PO
  requirement is unchanged.
- **2026-12-09 — bridge crash loop, proxy-blind refresher, dependency refresh.** The XChat bridge crash-looped every ~5 s ("failed to
  extract initial state" → "login first"): emusks 2.3.15 only parsed `__INITIAL_STATE__`, and 2.3.25 added a `Result.Ok` fallback. Fixed by
  bumping emusks to 2.3.25; the wrapper now backs off on fast exits (5→…→300 s) and the recovered bridge replayed 213 queued messages. The
  refresher was timing out on all four jars because it sent every visit through the dead proxy; `_proxy_for_jar` now sends only the IP-bound
  DM jars (IG, X) through it, while YouTube and TikTok refresh direct and X does too while its breaker is open. Dependencies: instagrapi
  3.2.9 → 3.2.26 (patch points re-verified; IG stayed paused), emusks → 2.3.25. Rule: background jobs must not share an optional proxy's
  failure domain; update dependencies only with tests and a rollback snapshot.
- **2026-12-09 — bridge cursor persistence.** After a deploy restart five already-sent X messages were relayed again: the worker advanced
  its cursor in memory per line but saved state only at batch end, so a restart mid-batch replayed the batch. Fix: persist the owned
  platform state after every relayed line (and after a 3-strike skip), so a restart resumes from the last delivered message. Rule: a
  per-message cursor that is not persisted per message is not a cursor; at-least-once needs a checkpoint per delivery.
- **2026-12-16 — X's home page dropped its embedded viewer.** The XChat bridge failed with "xchat.recover: log in first": emusks' `login()`
  left `client.user` unset because the home page no longer contains `window.__INITIAL_STATE__` / `Result.Ok`. Fix: after `account.viewer()`
  resolves the viewer, seed `client.user` when missing before `xchat.recover(PIN)`. Deps: emusks floor `^2.3.27`, plus current
  FastAPI/uvicorn/pydantic/httpx/playwright/Telethon floors. Rule: keep the viewer fallback even after future emusks bumps; YouTube and
  TikTok were re-probed healthy. (Tooling skills were migrated from the old OpenCode setup the same day; not runtime.)
- **2026-12-17 — XChat per-message encryption v1.** The bridge was alive with no errors but its cursor was stuck and 40 newer messages sat
  in the linked conversation: X set `contents_encryption_version` (thrift field 112) to 1, where content is encrypted under a per-message
  key, not the conversation key; the bridge decrypted every event with the conversation key, failed, and silently skipped all 40. Fix: when
  `mce[112] >= 1`, derive `message_key = HKDF-SHA256(ikm=conversation_key, salt="xchat-message-key", info="{sender_id}:{message_id}", 32)`
  and decrypt with it; v0 keeps the old path. All 40 decoded; 39 were relayed, one un-downloadable tweet was skipped by the 3-strike rule.
  Rule: a healthy bridge is not proof of progress — check the cursor; version the crypto path; cite the upstream spec.
- **2026-12-17 — proxy rotation and egress scope.** The old residential proxy returned 410/read timeouts and the current credentials no
  longer matched it; a new sticky residential session (same host/port scheme, country pin, ~7-day lifetime) was built, preflighted from the
  VPS, and written to `.env` atomically (0600). `DIRECT_FORWARD_PROXY` is an HTTP proxy used for fetches and private-API calls (X twikit
  polls, IG API/MQTT/Friend Media), not for large media or Telegram uploads; `YTDLP_PROXY` is unset and CDN downloads go direct when
  `IG_CDN_DIRECT=true`. Only the IG and X cookie refreshes use it. Rule: rotate a sticky proxy before its lifetime ends; never route media
  through the metered API proxy; preflight exact `.env` values through the real routing code.
- **2026-12-17 — canonical documentation consolidation.** Per-incident reports, memory snapshots, progress logs, topic memos and the
  reference manifest were consolidated into README, AGENTS, ARCHITECTURE, OPERATIONS and this HISTORY. Operator-identifying usernames and
  absolute host paths were removed from the canonical docs wherever they were not needed to operate the bot; credentials and proxy settings
  are referred to by variable name only; `reference/` notes are historical. A final hardening audit (shared Netscape parser including
  `#HttpOnly_` cookies, SSRF on every route and per-hop redirects, IG watermark advanced only after a fully consumed batch, X per-account
  cursor reset on account switch, caption truncation for oversized headers, corrupt-state handling) is recorded in the current code and
  tests, not as separate history.
- **2026-12-17 — lower-priority audit cleanup.** Removed the dead yt-dlp Instagram photo extractor
  (`utils/downloader/instagram_post.py` and its test) and the unreachable IG no-auth→cookies download ladder now that native instagrapi owns
  every IG link; fixed the Instagram geo negative-cache/event-loop block, cold-start reads in the executor, email-change alert loop capture,
  atomic quota reservations/refunds, stale monitor-PID handling, `/ytch` channel-scoped search, force-join `get_chat()` resolution, playlist
  cookie-snapshot leak and the XChat bridge (full inbox + message-requests paging, numeric media types → audio/gif/document, abort pause,
  same-second jar reload). `run.sh` now hashes `requirements.txt`, the refresher no longer falls back to a different download proxy for
  IG/X jars, payment credit + `sub_used_tx` commit in one store write (Stars/TON redelivery safety), and uninstall removes XChat
  `node_modules`/Playwright caches. Rule: dead branches that claim a removed capability are bugs too; make reservations and payment
  charge-to-plan credits atomic, and never trust a PID/second-resolution mtime alone. Regression: `tests/test_audit_regressions.py`.

## Durable lessons

- **Deliver before you remember.** Advance a cursor only after the relay Future resolves, persist it after every delivery, and leave it
  behind on failure. At-least-once plus a bounded 3-strike cap beats losing messages; enqueue is not delivery.
- **One writer, one platform, one live dict.** Shared state is merge-only per platform; admin/pairing helpers mutate the worker's live
  state, never a throwaway copy. Cursors, latches and progress files are protected from every cleaner and abort path.
- **A session is one coherent identity.** One sessionid, one device, one egress, one transport, one launch path. Never rotate
  device-identity cookies, delete the persisted device, or reuse a device across accounts; a browser-exported session cannot be "fixed up"
  into an app session. When Instagram rejects a session, stop all traffic, notify once, and wait for a fresh one — retries deepen
  enforcement.
- **Cookies are live credentials.** Snapshot per run, merge on success, never delete keys, never write after a logged-out visit, overlay
  only same-site cookies, dedupe by `(domain,path,name)`, and treat `#HttpOnly_` as real. Record fingerprints, never values; the
  cookie-history trail is how the device-rotation and device-churn causes were proven.
- **Absence of an error is not success.** A push may be exactly-once, a queue item may be dropped, a page edit may be refused. Verify
  delivery at the destination (chat ground truth), not by "no exception". Audit silent-success shapes: falsy checks over error codes,
  swallowed exceptions, `return True` for no-ops.
- **The error message is a hypothesis.** "Storyboard / cookies flagged" was a pinned player client; "site changed its layout" was an
  unhandled photo post; "file name too long" was byte length; "it tried twice" was a two-step fallback. Inspect the actual formats, files,
  extractor source and requests first.
- **Metadata and sentinels lie.** `(320,320)` is not a photo, a fragment size is not a filesize, a display name is not a filename, and a
  forced player client changes which formats exist. Classify by content and measure the real artifact.
- **Bound everything from outside by bytes.** One shared sanitizer for every untrusted name; a bidi override or a 4-byte emoji is a real
  failure mode. Verify against the real writer, not a mock.
- **Resource limits are security boundaries.** One thread per log record reached the process limit; an unbounded seen set grows forever; a
  direct-file GET can hit loopback; checking only the final redirect URL runs too late. Bound queues, threads and sets; validate every hop;
  use `not ip.is_global`, not an incomplete flag list.
- **Keep optional integrations out of the critical path.** A dead proxy or one failing worker must not wedge the relay, refresher or queue:
  per-platform exception containment, per-jar proxy choice and circuit breakers exist for that. If a feature is removed (Bale, a
  player-client pin), remove its traces too.
- **Upstream assumptions rot.** `curl_cffi` pins, kurigram's `pyrogram` namespace, instagrapi patch points, twikit's transaction bootstrap
  and emusks' decryption are external facts. Pin ranges where required, keep one regression test per incident, and re-verify patch points
  after every bump. Prefer extending or shadowing an extractor over forking it.
- **Deploys expose the next bug.** A fix can unlock a previously unreachable failure (pk then carousel; bridge reconnect then cursor
  persistence), and a refactor can add a deterministic NameError that a strike cap turns into data loss. Check the log and the destination
  after every deploy; replay from append-only sources when something was skipped.
- **Fixes need ground truth, recovery tools and honest notes.** Compare logs with chat/API history, prefer read-only probes, and write
  targeted replay tools (ids/watermarks, no blanket dedupe clearing). State in docs what is current and what was removed; a claim that
  survives a removal is a docs bug. Never write secrets, tokens, IPs or operator-identifying values into docs or logs.
- **Many small audits beat one big guess.** The recurring 15-day audits were useful not because every window held a new failure class but
  because each window was classified (ours / upstream / deliberate silence / by design) against current code. Keep that classification
  honest and leave the quiet items quiet.

## Removed features / reference clones

Deliberately gone (or deliberately not part of the runtime). Do not restore any of these without an explicit operator request.

| Removed thing | When | What replaced it / what remains |
|---|---|---|
| Admin WebApp console and subscription Mini App (`modules/admin_webapp/`, `modules/subscription/webapp.py`, `utils/webapp_auth.py`, webapp secret, `/admin_token`) | 2026-08-26 | Telegram admin console; FastAPI serves only streaming endpoints |
| IG password/TOTP login and its config keys (`IG_DIRECT_*` credentials) | 2026-08-26 (keys/docs 2026-09-05) | instagrapi session from the operator's jar; `tools/mint_ig_session.py` for app-native creation |
| Bale.ai frontend (`modules/bale/`, `BaleChannelHandler`, `bale_log`, `aiogram`, all `BALE_*`) | 2026-10-18 | Telegram only; extras were ported into shared modules |
| Second IG MQTToT hybrid client, `IG_DIRECT_MQTT_ENABLED`, its test tool; `friend_media_ig_session.json`; auto-relogin loops | 2026-11-06 / 2026-11-09 | same-client `ig_realtime.py` (optional) or polling; one `direct_ig_session.json`; session-dead latch |
| IG access through yt-dlp (jar handoff, format keyboard, link extraction, DM relay, shadow photo extractor `instagram_post.py`) | 2026-11-10 / removed 2026-12-17 | instagrapi native delivery; `_resolve_jar_path` returns None for Instagram |
| X username/password config, separate bot account, `direct_x_cookies.json`, twikit login sessions; old X pairing rows | 2026-08-08 onward | shared `xcookies.txt`, self-DM, XChat bridge; peers only through the link handshake |
| Rich messages with inline media (album/collage helpers) | 2026-11-08 | normal media message plus a text-only rich follow-up |
| Root `generate_session.py`; old single-file modules (`modules/admin.py`, `modules/direct_forward.py`, `utils/downloader.py`, `utils/logger.py`) | 2026-08-30 / 2026-08-10 | in-chat session generation; split packages |
| Git-tracked empty per-site cookie jars; operator usernames and absolute host paths in canonical docs | 2026-09-01 / 2026-12-17 | untracked and gitignored; generic placeholders and variable names |

### `reference/` research clones

`reference/` was a set of four **gitignored** clones used only for Instagram anti-detection research: instagrapi (also the live Python
dependency), instaharvest_v2, insta-wizard and okgram. They were never imported by the bot and are **excluded from the runtime** — the bot
runs without the directory, and it must never be treated as a dependency or committed. The research informed TLS impersonation, echo-header
capture, stable per-account identity and paced polling, but the design has moved beyond those notes (app-native sessions, one device, zero
retry). `docs/reference/*.md` and the old `docs/REFERENCE.md` were historical notes about those clones (with outdated versions and pins),
not current documentation; they were retired in the 2026-12-17 consolidation and remain only in git history. Delete `reference/` freely.
