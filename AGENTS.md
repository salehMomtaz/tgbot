# AGENTS.md — working rules for tgbot

This is the repository-level guide for contributors and AI agents. The
authoritative documentation set is **this file**, [`README.md`](README.md),
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md),
[`docs/OPERATIONS.md`](docs/OPERATIONS.md) and
[`docs/HISTORY.md`](docs/HISTORY.md). Update the matching canonical doc in the
same change as the code; do **not** create per-session reports, handoff notes,
memory snapshots or progress logs. `apiDocuments/` is a raw API dump and
`learn/README.md` is a retired pointer — neither is current documentation.

## Orientation

- **Telegram only.** The framework is **kurigram** (drop-in fork; the import
  namespace is still `pyrogram`). Bale and the Admin/Subscription WebApp were
  removed in 2026 — never re-add them without an explicit ask.
- **Config**: `config.py` calls `load_dotenv()` at import time and reads
  everything from `.env`/environment. `.env.example` is the template, `.env`
  is git-ignored. `.env` must be parsed dotenv-style (never `source`); values
  can contain shell metacharacters. `run.sh` owns `.env` parsing because
  systemd intentionally has no `EnvironmentFile`.
- **Entry point**: `main.py` → `main_engine()`. It wires logging → cookie
  init + locking → disk guard → pyrogram clients → PO provider → FastAPI →
  background tasks (updaters, cache cleaner, PO supervisor, direct-forward,
  friend media, keyboard expiry). SIGTERM maps to `KeyboardInterrupt` for
  graceful teardown. Keep `if __name__ == "__main__":` at the very bottom and
  keep `sys.modules.setdefault("main", sys.modules[__name__])` right after the
  imports: `from main import X` must never execute a second main module.
- **Handler groups** (dispatcher orders numerically):
  - `-2` log interceptors (every private message + callback; end in
    `continue_propagation()`)
  - `-1` security gate (all private messages)
  - `0` default: admin handlers/state machine, extras, subscription commands,
    stream interceptor, Stars pre-checkout raw handler, most callback
    dispatchers (`admin_`, `fm_`, `dl:`, `pl:`, `pln:`, `plx:`, `sub:`)
  - `1` text router: admin start text and downloader `text_link_handler`
  - `2` secondary callbacks: `chkjoin:`, `gh:`
  A group-0 extra that calls `stop()` (e.g. a GitHub link) preempts the
  downloader's group-1 link handler. `stop_propagation()` /
  `continue_propagation()` / `raise ContinuePropagation` are control flow —
  never wrap them in a broad `try/except Exception`.
- **Raw updates**: any `RawUpdateHandler` matches every update. A raw handler
  in group 0 must end with `raise ContinuePropagation` (outside any caught
  try) or it starves every later group-0 handler.

## File map

| Want to change… | Edit |
|---|---|
| config / env defaults | `config.py`, `.env.example` |
| download/extract | `utils/downloader/` (`download.py`, `formats.py`, `cookies.py`, `sizing.py`, `errors.py`, `playlists.py`, `supported_sites.py`, `split.py`, `thumbnails.py`, `tiktok_photo.py`, `url_normalize.py`) |
| upload / split / Premium copy-through | `utils/uploader_handler.py` |
| cookie snapshots, merge, history | `utils/cookie_manager.py`, `cookie_history.py`; shared Netscape line parser `utils/netscape.py` |
| PO provider | `utils/pot_provider.py` |
| link routing / downloader UI | `modules/downloader_handler.py` |
| streaming | `modules/stream_handler.py`, `modules/stream_interceptor.py` |
| admin console | `modules/admin/` (`register.py` routing, `callback_dispatch.py`, `keyboards.py`, `cookies.py`, `pot_menu.py`, `premium_gen.py`, `state.py`) |
| subscriptions / quotas | `modules/subscription/`, `utils/subscription/` |
| direct-forward relay | `modules/direct_forward/` + `xchat_bridge.mjs` + `tools/start_xchat_bridge.sh` |
| Friend Media Archiver | `modules/friend_media/` |
| GitHub / YouTube / Translate / Web extras | `modules/github|youtube|translate|web/` |
| logging | `utils/logger/` |
| system monitor | `cmd/tgbot-monitor/` + `utils/system_monitor.py` |
| install / deploy | `install.sh`, `run.sh`, `uninstall.sh`, `deploy/` |

## Non-negotiable invariants

Each item is a real production failure or a security boundary; preserving the
reason matters more than preserving the wording. Historical evidence is in
[`docs/HISTORY.md`](docs/HISTORY.md).

### Runtime, queue and upload

1. **No `ulimit -v` anywhere**, and keep the systemd unit a template
   (`__USER__`, `__GROUP__`, `__PROJECT_DIR__`, `__MEMORY_MAX__`). V8's
   pointer-compression cage needs virtual address space even when RSS is low.
   RAM protection = swap + `MemoryMax=`.
2. **`utils/queue_manager.py`**: exactly one worker downloads/uploads at a
   time; metadata fetches bypass the queue via `modules/downloader_handler.py::_spawn_fetch`.
   Keep `MAX_QUEUE_DEPTH` enforced, preserve priority **0** (free tier last)
   without truthiness coercion, and make the worker's `finally` clear active
   state and respawn exactly one worker when work remains. A cancelled worker
   must never wedge the queue. Regression: `tests/test_queue_manager.py`.
3. **Playlist vs single are distinct**: `list=` on YouTube → playlist tier
   flow; `extract_playlist_meta` is flat and deliberately takes no PO token;
   per-video downloads receive a yt-dlp **selector** string, not a `format_id`.
   `noplaylist=True` stays for single-video extraction. Non-YouTube
   multi-entry results are unwrapped to the first playable entry. A bad
   playlist entry is skipped, never fatal. `PLAYLIST_MAX_VIDEOS` caps it.
4. **Fetches are concurrent, downloads serialize**: `show_format_selection`,
   `begin_playlist_flow` metadata, and playlist `single`/`plx` picks must use
   `_spawn_fetch` / `run_in_executor`, never the queue. Downloads go through
   `queued_transfer_job`, `playlist_job`, `direct_upload_job`.
5. **Button size must match the selected and downloaded file.** Video buttons
   include the merged best-audio stream; pass `best_audio_format_id`, the
   muxed flag and the height cap into `download_media` so the selector cannot
   collapse to `/best`. Keep the fragment-size guard (`_sane_filesize`) and
   HLS exclusion from CDN probes; CDN size probes apply only to tbr-less,
   non-HLS button-visible formats (never YouTube/TikTok).
   Prefer the original-language audio track (`best_audio_format_id`). Estimate
   display is `~`; exact is unmarked.
6. **Filename bytes are bounded everywhere.** Any untrusted name (title, URL
   basename, transcript, zip entry, custom filename) goes through
   `utils/filenames.sanitize_filename`; keep the 255-byte budget, stable hash,
   traversal stripping, control/bidi cleanup and Windows device checks
   (`NUL.tar.gz` is a device too). Never reintroduce unbounded `outtmpl`
   names. Regression: `tests/test_filenames.py`.
7. **Media routing is content-based** (`classify_media_file` /
   `probe_media_info`, not the `(320,320)` sentinel). Images → photo
   (`ensure_photo_path` normalizes WebP/GIF/BMP), audio → audio, video →
   splitter/video, other → document. Direct-file `action='d'` uses extension
   class to pick audio vs video and sends non-playable files as documents.
8. **Captions are ≤ Telegram's 1024-char media limit.** If the relay header or
   post text is longer, truncate the media caption on a line boundary and send
   the full text as a follow-up. Never drop the download because a caption is
   too long.
9. **Every video upload carries a thumbnail**; discovery uses magic bytes, not
   `Content-Length`. CHANNEL logs and local logs are bounded (queued channel
   handlers); never spawn a thread per log record. The channel handler must
   stay idempotent (module double-execution once duplicated every record).

### Security and routing

10. **Only `http://`/`https://` URLs are links**; `file://`, `ftp://` etc are
    plain text. The yt-dlp routing predicate (`supported_sites.py`) uses
    patterned **`match()`**, not `search()` over the full URL — otherwise a
    URL in the query string matches an extractor and bypasses the direct-file
    guard. Host checks use hostname equality/subdomain, never substring
    (`notinstagram.com` is not Instagram; `netflix.com` is not X).
11. **SSRF guard on every route**, not just the direct-file branch:
    `_is_ssrf_target` rejects non-global IPs (loopback/private/link-local/
    multicast/reserved/CGNAT). Direct HTTP redirects are followed manually,
    validating scheme + SSRF at every hop; never rely on the final
    `response.url` after `allow_redirects=True`.
12. **YouTube = cookies + PO token, no fallback.** `_apply_pot_options` raises
    when the provider is down; do not add a cookies-only/no-auth YouTube path.
    The provider must bind **only 127.0.0.1** (the `// TGBOT_LOCALHOST_PATCH`
    marker / upstream native loopback for current bgutil). Default endpoint
    port comes from `YTDLP_POT_PORT` (default `4416`; czech's `.env` overrides
    it to `4417`). Don't hardcode either — always read config.
    **Never pin a single YouTube player client** — `YTDLP_POT_PLAYER_CLIENT`
    ships empty; `mweb`/`web` alone return storyboards only. Regression:
    `tests/test_pot_player_client.py`.
13. **Cookie lifecycle** (`utils/cookie_manager.py`): primary jars
    (`cookies/youtube|instagram|tiktok|twitter/*.txt`) are `0o444` at rest;
    every yt-dlp attempt uses a per-run snapshot from `acquire()` and ends
    with `commit(snapshot, success=...)`. Success overlay-merges rotations
    (never deletes keys, refuses empty snapshots); failure discards; auth
    failures are recorded. All jar read-modify-write paths — including
    `utils/cookie_manager.py::overlay_cookies`, `_merge_snapshot_into` and
    `modules/admin/cookies.py::_write_cookie_jar` — hold the same `_LOCK`
    (`RLock`). Admin replace/restore are atomic and re-apply `0o444`.
    Every jar edit/history event is appended via `cookie_history` with
    fingerprints only (never raw values). Never lower these invariants to a
    plain write.
14. **Netscape parsing is centralized in `utils/netscape.py::parse_cookie_line`.**
    `#HttpOnly_`-prefixed lines are real cookies (they often carry
    `sessionid`/`auth_token`); strip the prefix *before* the comment check.
    Every reader (IG guard/sig, X/TikTok readers, refresher, history, admin
    validation, bridge JS) must handle it. Dedup key is
    `(domain, path, name)`, last value wins, stable order. Overlay updates all
    matching lines.
15. **Cookie refresher domain discipline**: per-site allowlists; never overlay
    foreign-domain cookies; never overwrite a jar after a logged-out visit —
    require the site-specific logged-in gate (`sessionid` + no login URL/form)
    before writing, otherwise record `refresher_refused`. Do not overlay IG
    device identity (`mid`/`ig_did`/`datr`) or TikTok `ttwid`. Only IP-bound
    DM jars use the DM proxy; check the current `_proxy_for_jar` tests.
16. **Instagram is instagrapi-only.** `_resolve_jar_path` returns `None` for
    every instagram.com URL; `extract_formats` / `download_media` refuse IG;
    the link path calls `deliver_instagram_link_native` (highest rendition, no
    format keyboard). Never give the IG jar to yt-dlp.
    The old yt-dlp IG photo extractor (`utils/downloader/instagram_post.py`)
    and its dead no-auth→cookies ladder branches were removed 2026-12-17.
17. **Instagram session hard rules** (operator, do not weaken):
    one authenticated client/session path (`direct_ig_session.json` is the ONE
    device identity; never recreate `friend_media_ig_session.json` or a
    second client/MQTT login); no auto-login retries; a login is allowed only
    when the jar's `sessionid` **value** changes. A rejected/challenged
    session arms `utils/ig_session_guard.py`'s persistent latch
    (`cache/ig_session_dead.json`), which blocks ALL authenticated IG traffic
    (DM, Friend Media, refresher, yt-dlp) until a fresh sessionid. Never gate
    on jar mtime. Transient timeouts must not burn a fresh-jar login attempt
    and must not mark a session dead. After every `load_settings()` /
    `login_by_sessionid()` call `ig_anti_detect.apply_identity(cl)` (geo,
    UA, transport are restored from stale settings otherwise). MQTT push (if
    enabled) reuses the same client. Challenge auto-resolution stays disabled.
    The guard lock is an `RLock` because `mark_dead()` reads/clears stale
    latches. Regression: `tests/test_ig_session_guard.py`,
    `test_ig_login_no_retry.py`, `test_ig_realtime.py`.
18. **Instagram cursors/watermarks are at-least-once**: advance an item cursor
    only after its relay Future resolves; process oldest→newest and **stop at
    the first failure** (never let a later success advance past a failed
    item). Persist the per-thread activity watermark only after the whole
    thread batch was consumed; a failure or the backfill cap must leave the
    thread eligible on the next poll. `IG_DIRECT_BACKFILL_MAX_ITEMS` spreads
    backlogs; `burst_pace` caps per-run deliveries. Self-DM uses
    `self_last_id`, paired thread uses the global IG cursor, and reactions
    are skipped in self-DM.
19. **Direct-forward state is merge-only per platform.** `direct_forward_state.json`
    is shared by IG/X/TikTok workers; always persist via
    `_state_save_owned(state, {own_platform})` (async) or
    `_merge_state_save` (sync admin): never call `_save_state` from a worker.
    A full stale snapshot clobbers other platforms. On account switch reset
    that platform's last id, cursors, peers and failure counters. Cursor
    advances only after the relay actually completes — `_enqueue_relay`
    returns a Future that is awaited; enqueue does not count as delivery.
20. **X specifics**: `xcookies.txt` from `twid`; self-DM + linked peer
    conversations; per-conversation cursors and failure counters (message
    sequence ids are per-conversation); 3-strike cap unblocks a poison message
    but never skip on first failure. Persist the cursor after each relayed
    line. The XChat Deno bridge is primary when `cache/xchat_inbox.jsonl` or
    `cache/xchat_bridge_state.json` exists; legacy twikit polling is only a
    fallback when the bridge has never produced output. Bridge canonical lines
    carry real sender; ignore our own outgoing echoes in peer conversations.
    `cache/xchat_bridge_state.json` and `cache/xchat_inbox.jsonl` are protected
    from cache cleaner — deleting state re-primes `last_seq` and loses the
    backlog. XChat v1 (contents-encryption version ≥ 1) derives a per-message
    key: HKDF-SHA256(ikm=conversation key, salt=`xchat-message-key`,
    info=`{sender_id}:{message_id}`, 32). Keep the home-page viewer-id
    fallback (`client.user = me` from `account.viewer()` when emusks' login
    cannot parse the template) and the twikit `/i/jf` transaction-host patch.
    The bridge pages the full inbox and message-requests tray (deduped by
    conversationId) and emits numeric `media_type` on every media line
    (1 image, 2 gif, 3 video, 4 audio, 5 file, 6 svg); Python dispatches
    photo/animation/video/audio/document, with `is_photo` fallback for legacy
    lines. The bridge-first worker branch honors `wait_if_stopped()` too.
    `DIRECT_FORWARD_PROXY` has a circuit breaker; do not turn a dead proxy
    into an X outage. Regression: `tests/test_x_removed.py`,
    `test_xchat_bridge_identity.py`.
21. **TikTok**: IM WebSocket cmd-500 `NEW_MSG_NOTIFY` is exactly-once — mark
    `seen` only after relay succeeds; reconcile missed/expired pushes via the
    HTTP IM history endpoint on connect and on the jittered interval, keyed on
    `server_message_id`; backlog pacing/caps; never make the author lookup
    fatal (build `https://www.tiktok.com/embed/<itemId>`); unquote `ttwid`;
    tolerate proto3 wire-type quirks with the byte-walker; blocking calls run
    in the executor; use the TikTok-specific jitter interval, not
    `_poll_interval()`. Regression: `tests/test_tiktok_backlog.py` +
    `docs/ARCHITECTURE.md`.
22. **Friend Media never messages a friend.** The only friend-touching call
    is a silent `add_contact`; all delivery goes to the safe destination
    (`logchannel` = user uploads to the log channel then bot `copy_message`
    to creator; `saved`/`me`/int = connected USER account sends, never the
    bot). `copy_message` (no forward header), never `forward_messages`.
    Advance `last_ig_media_pk` only through the contiguous delivered prefix;
    mark `seen_*` ids only after successful delivery. Highlights 403 after a
    working profile/posts phase skips highlights but still delivers the zip.
    Pacing is deliberately slow (pacing window on every private API call,
    inter-friend gaps); don't tighten it. Keep IG paused when
    `IG_AUTH_ENABLED=false`. Regression: tests under `tests/` for filenames,
    media, captions + real archive paths.
23. **Admin console state**: every navigation/cancel click (`admin_main`,
    `admin_cookie_select:*`, any `fm_*` callback) clears the user's
    `USER_STATES`/`ACTIVE_PROMPTS`; otherwise a cancelled text prompt captures
    a later document/message. Cookie backup/restore is **per jar**
    (`backup_path_for`: YouTube uses `YT_COOKIES_BACKUP`, others
    `<jar>.backup`) — never the shared YouTube path. Saving a backup must not
    purge live yt-dlp snapshots.
24. **PO provider lifecycle**: health supervisor lives for the whole bot;
    admin Stop is a `pause()` (process stopped, supervisor alive and idle),
    admin Start is `resume()`. Never let one failed restart/start kill the
    supervisor; `_ping` has a bounded timeout; a failed start stops the
    spawned process. Installer/provider-ref and `config.py`/`.env.example`
    default agree (`2.0.2`); `install.sh` reconciles an existing checkout's
    tag if `YTDLP_POT_PROVIDER_REF` changes.
25. **Config/subscription/admin**: `run.sh` must keep dotenv-style parsing;
    systemd unit is a template; `install.sh` run under sudo must leave `.env`
    owned by the real user (`0600`) and chown with the real primary group.
    Subscription expiry/revocation must not leave paid-only extras authorized;
    `set_subscription`/`remove_subscription` remain the single source for
    `authorized`/subscriptions; the group-0 extras (`/yt*`, `/tr`, `/web`,
    GitHub) gate through `utils.subscription.access.can_use_extras` (the same
    `check_access` as the downloader), not the legacy `is_authorized`
    shortcut. `/start` free-tier greeting uses the single `chkjoin:` flow.
    Cookie backups and the current audit regressions are covered in
    `tests/test_audit_regressions.py`.
26. **`.env` values are secrets; never echo/commit.** `.gitignore` must keep
    `.env`, `*.session`, `cookies/` (incl. history snapshots),
    `direct_forward_state.json`, `direct_ig_session.json`,
    `telethon_session.txt`, `cache/`, `logs/`, reference clones and
    `.opencode/memory` ignored. Cookie history stores fingerprints only.
    `database.json` writes are atomic temp+fsync+replace; never revert to
    plain `open('w')` (it once wiped whitelists on a crash).
27. **Execution-time quota reservations.** `utils/subscription/quota.py` owns
    `try_consume_quota()` (atomic check+increment under `_QUOTA_LOCK`) and
    `refund_quota()`. Download/native-IG jobs reserve at execution start and
    refund if nothing was delivered — never reintroduce check-then-increment
    after success (concurrent handlers could exceed the daily limit). Admin
    force-join add must require a successful `get_chat()` resolution (a typo
    would lock the free tier out permanently). `/ytch` must use the channel's
    own `/@handle/search?query=` tab, not global `ytsearch`. `run.sh` skips
    `pip install` unless the `venv/.tgbot-requirements.sha256` stamp differs
    from `requirements.txt` (install.sh writes the stamp); a failed pip run
    logs and continues with the existing venv instead of restart-looping.
    Stars/TON must credit the subscription and record `sub_used_tx` in one
    `store.credit_subscription_payment()` write (a redelivery returns None,
    never extends twice and never marks a charge spent without granting).

## Dependency policy

- **kurigram**: always track newest stable (`kurigram>=2.2.28` at time of
  writing); do not exact-pin an old version. The repo identity is still
  `pyrogram`; verify the import namespace after upgrades.
- **yt-dlp** upgrades use `yt-dlp[default,curl-cffi]` plus
  `curl_cffi==0.16.3` and `curl-adapter==1.2.3` (the curl-adapter 1.2.3 caps
  curl_cffi<0.17). Check `requirements.txt` before bumping; re-test TikTok
  after any change. Nightly channel stays `--pre`.
- **instagrapi** pinned `3.2.26`; istagrapi 3.x needs curl_cffi≥0.15. Its
  patch points (`_configure_private_session_retry`, `base_headers`,
  `get_settings`) are verified by `utils/ig_anti_detect.py`; re-verify on bump.
- **XChat bridge**: `emusks` floor `^2.3.27`, `x-client-transaction-id`
  `^0.3.2`; keep the bridge-side identity fallback and `/i/jf` twikit patch
  even after future bumps unless upstream is verified fixed.

## Testing (plain scripts, no pytest dependency)

```bash
# syntax gate (use the repo venv on the VPS; local Windows may lack deps)
venv/bin/python -m compileall -q modules utils tools main.py config.py
bash -n install.sh uninstall.sh run.sh tools/start_xchat_bridge.sh
# every test is a standalone script; there is no pytest requirement
for f in tests/test_*.py; do venv/bin/python "$f" || break; done
(cd cmd/tgbot-monitor && go test ./...)
```

Add a standalone `tests/test_*.py` for every bug fix (plain `test_*` functions
plus a `__main__` runner, no external test framework). Also check:
`git ls-files | grep -E '\.(env|session)$|cookies/'` must be empty.
The VPS `czech` is the runtime box (`/home/dev/opencode/tgbot`,
`tgbot.service`, `tgbot-monitor.service`, `tgbot-xchat-bridge.service`). Deploy
via commit/push + `git pull --ff-only`, restart the service, and confirm the
log; don't start a second polling instance. Operational details and failure
signatures are in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Removed / historical

- **Bale.ai frontend removed 2026-10-18** (`modules/bale/`,
  `BaleChannelHandler`, `bale_log`, `aiogram`, all `BALE_*`). Telegram is the
  only frontend. Do not restore.
- **Admin WebApp and subscription Mini App removed 2026-08-26**. FastAPI is
  only the streaming server.
- **Password/TOTP IG login, IG_DIRECT_* credentials, second MQTT client,
  auto-relogin, `friend_media_ig_session.json`** — gone. Do not add back.
- **Old module paths** (`utils/downloader.py`, `modules/admin.py`,
  `modules/direct_forward.py`) are split packages now; update imports when
  reading older notes. `reference/` (gitignored) is research only; the bot
  must run without it. Removed features and postmortems: see
  [docs/HISTORY.md](docs/HISTORY.md).
