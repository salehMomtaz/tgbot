# Architecture — how tgbot works and why

**Read this when** you are changing routing, the download/upload pipeline, cookie or session handling, the DM relay, subscriptions, or a background worker — or when you need the design contract behind an incident. Start with [README.md](../README.md) for the overview, [AGENTS.md](../AGENTS.md) for the contributor checklist and complete invariant list, [docs/OPERATIONS.md](OPERATIONS.md) for provisioning, configuration and recovery, and [docs/HISTORY.md](HISTORY.md) for the dated incident ledger. This file explains how the pieces fit; it is current as of **2026-12-17**.

**Design principles.** (1) Telegram is the only frontend: one bot process, one log channel, one uploader. (2) Fail loudly and actionably — where correctness depends on a path, there is no silent fallback (YouTube without a PO token, Instagram without a live session). (3) Protect shared state before optimizing: read-only jars, per-run snapshots, write-back on success, merge-only cursor saves. (4) Outbound automation is human-paced and jittered; recovery is an operator action, never a retry storm. (5) Resource use is bounded: queue depth, log queues, sequential splits, disk headroom checks, swap + `MemoryMax=` instead of `ulimit -v`.

## 1. System at a glance

tgbot is a single-operator, private Telegram bot. It accepts links and forwarded files, extracts media with yt-dlp (or instagrapi for Instagram), uploads it back to Telegram, serves zero-disk stream links, and relays media from the operator's Instagram / X / TikTok DM conversations into a Telegram chat.

| Piece | Where it runs | Responsibility |
|---|---|---|
| `tgbot.service` | `run.sh` → `python main.py`; systemd template rendered by `install.sh`, `Restart=always` | Main asyncio process: clients, handlers, queue, stream server, background loops |
| PO-token provider | Deno child of the main process, loopback HTTP on `YTDLP_POT_PORT` (default `4416`) | Mints proof-of-origin tokens for YouTube; supervised by `utils/pot_provider.py` |
| Stream server | In-process uvicorn/FastAPI on `:8080` (optional TLS via cert/key paths) | 24-hour `/stream/<token>/<filename>` links backed by MTProto reads |
| `tgbot-monitor.service` | Standalone static Go binary `build/tgbot-monitor` | Samples `/proc` and reports system health to the log channel even when the bot is down |
| `tgbot-xchat-bridge.service` | Resident `tools/start_xchat_bridge.sh` supervising a Deno sidecar | Decrypts XChat-encrypted X DMs into `cache/xchat_inbox.jsonl` |

**One process, two Telegram clients.** The bot client (`app`) handles all updates, the admin console, 2 GB uploads and streaming. The optional userbot (`premium_app`, from `PREMIUM_STRING_SESSION`) lifts per-file uploads to 4 GB and performs Friend Media reads. Both are kurigram clients imported as `pyrogram`. Everything runs on one asyncio loop; blocking work (yt-dlp, instagrapi, ffmpeg, HTTP, history reads) goes to executor threads.

**Durable state is JSON on disk**, not a database: `.env` (configuration), `database.json` (authorized/blacklisted/premium users and settings), `cookies/` (jars, `meta.json`, history), `direct_forward_state.json`, `direct_ig_session.json`, `friend_media_state.json`, `cache/`, `logs/`. Writes are atomic temp+rename; secrets, jars and state files are git-ignored. `system_monitor.pid` deduplicates the monitor unit against the bot's detached spawn.

**Runtime state ownership.** Each file has one writer discipline; do not add a second writer with a different rule.

| Path | Owner / writer | Merge and protection rule |
|---|---|---|
| `.env` | Operator, admin console (`set_key`), installer | Never echoed; dotenv-style readers only; git-ignored |
| `database.json` | `utils/gate.py`, `utils/subscription/store.py` | Atomic temp+fsync+replace; corrupt file quarantined, never overwritten blind |
| `cookies/` jars | Admin replace, yt-dlp snapshot merge, instagrapi overlay, refresher | `0o444` at rest; atomic writes under one lock; backups per jar |
| `cookies/meta.json`, `history.jsonl` | `cookie_manager`, `cookie_history` | Fingerprints only; history snapshots rotated 40 per jar |
| `direct_forward_state.json` | IG/X/TikTok workers, admin pairing helpers | Merge-only per platform; cursor after relay completion |
| `direct_ig_session.json` | The single instagrapi device | `0o600`; one device identity shared by DM worker, Friend Media, native link path |
| `friend_media_state.json` | Friend Media archiver | Per-friend seen ids / cursors; advanced only after delivery |
| `cache/` | Downloads, splits, snapshots, bridge inbox | Hourly cleaner removes old entries; bridge and latch files are protected |
| `logs/` | Logger package, Go monitor | 5 MB × 3 local rotation for the bot; monitor log separate |

**Data flow, end to end.**

```text
Telegram update ─► group -2 log ─► group -1 gate ─► group 0 extras/state ─► group 1 link handler
                              ┌─────────────────────────────┼───────────────────────────────┐
                              ▼                             ▼                               ▼
                   Instagram native delivery     playlist flow (flat meta)     single-media / direct file
                              │                  tier or explorer pick                  │
                              │                             ▼                               ▼
                              └──────────────► DownloadQueue (1 worker) ◄──── format button / URL job
                                                            ▼
                              yt-dlp (+ snapshot, PO) / aiohttp ─► embed, classify, split, upload ─► Telegram
DM source (IG API / X bridge or twikit / TikTok IM WS) ──► cursor + relay Future ──► same queue ──► Telegram chat
```

**Boot (`main.py::main_engine`).** (1) Refuse to start without `LOG_CHANNEL_ID`; logging and alerts go there. (2) Attach the root logger: rotating `logs/bot.log` (5 MB × 3) and the queued Telegram channel. (3) `initialize_cookie_jars()` migrates legacy root jars into `cookies/<site>/`, ensures Netscape headers, restores a missing/empty YouTube jar from backup, locks the four primary jars read-only, stamps `startup` history, and logs freshness warnings. (4) Refuse to start above 95% disk. (5) Bind `modules.stream_handler.tg_client = app`, register all handler modules, `app.start()`, start `premium_app` if configured. (6) Start `PotProviderManager` and mirror state into `utils.shared` (`POT_AVAILABLE`, `pot_manager_instance`); a failed start is loud but only disables YouTube. (7) Start uvicorn. (8) `asyncio.gather` the stream server, 6-hour yt-dlp nightly updater, 24-hour kurigram updater, hourly cache cleaner, PO health loop, keyboard-expiry loop, direct-forward supervisor, Friend Media watcher, cookie refresher, and the detached Go-monitor spawn. `SIGTERM` becomes `KeyboardInterrupt` so the PO provider stops; systemd restarts `run.sh`. If `data/.restart_pending` exists (admin pressed Restart), send one "bot is online" confirmation and clear it.

**Module identity.** `main.py` aliases itself into `sys.modules["main"]` before importing submodules so `from main import app` never executes a second copy (which would carry unstarted `Client` objects). Keep that alias at the top and `if __name__ == "__main__":` at the very bottom.

**Concurrency rules.** There is one asyncio loop shared by handlers, the stream server, the queue and the background workers. Never block it: yt-dlp, instagrapi, ffmpeg, cookie/geo lookups and DM history/inbox reads run in executors; sleeps use `asyncio.sleep`; jar locks are thread locks because executor threads perform merges. `DOWNLOAD_CACHE` is in-memory, so format keyboards do not survive a restart (a tapped stale button answers "Session expired").

**Background tasks and failure posture.**

| Task | Cadence | If it fails |
|---|---|---|
| `auto_update_ytdlp` | First after 30 s, then 6 h | Logs the error; keeps the current yt-dlp. Installs with `[default,curl-cffi]` and the held `curl_cffi` pin |
| `auto_update_kurigram` | First after 60 s, then 24 h | Logs; the running process keeps its imported module. `requirements.txt` holds only the floor |
| `auto_clean_cache_directory` | 1 h | Logs and continues; protected files are skipped |
| `expiry_loop` (keyboards) | Periodic | Best-effort; stale keyboards are cosmetic |
| PO `health_check_loop` | Supervised | Restarts the provider with backoff; only YouTube degrades |
| `_direct_forward_supervisor` | Continuous workers | Each worker contains its own errors; the watchdog alerts on silence |
| Friend Media watcher | Self-gated, jittered interval | Logs; next cycle retries; never messages friends |
| `auto_refresh_cookies_loop` | ~24 h, jittered | Per-site refusal records `refresher_refused`; other jars continue |
| Go monitor | 15 s sampling; periodic reports | Independent process/unit; survives bot restarts |

## 2. Handler topology

kurigram's dispatcher runs groups in numeric order:

| Group | Content |
|---|---|
| `-2` | Log interceptors for every private message and callback query, each ending `continue_propagation()`; callback interceptor also refreshes keyboard expiry |
| `-1` | Security gate over all private messages (`modules/admin/register.py`): blacklist / authorization / subscription policy |
| `0` | Admin state-machine text handler, GitHub/YouTube/Translate/Web extras, subscription commands, Stars pre-checkout raw handler, stream interceptor, and most callback dispatchers (`admin_`, `fm_`, `dl:`, `pl:`, `pln:`, `plx:`, `sub:`) |
| `1` | Greeting/command router and the downloader link handler (`text_link_handler`) |
| `2` | Secondary callbacks only: `chkjoin:` and `gh:` |

A group-0 handler that calls `stop_propagation()` (e.g. the GitHub repo link handler) reliably preempts the group-1 downloader. Use `utils/propagation.py` (`stop()` / `continue_()`) or the native methods; they re-raise control-flow after committing the decision so a broad `except` cannot swallow it. Any `on_raw_update` handler in group 0 must end with `raise ContinuePropagation` outside any caught `try`, or it starves later group-0 handlers.

**Link request path.** The group-1 downloader validates in order: tier-aware flood limit, URL sanity (http/https, ≤ 2048 chars), the **SSRF gate on every routed URL**, subscription/quota (`gate_and_quota_check`), then legacy authorization. It splits `url | custom_filename` and branches to the playlist flow, single-media format flow, or direct-file job. Queued jobs reserve quota atomically at execution start (`try_consume_quota`) because a wait can cross midnight UTC; a job that delivers nothing refunds it.

**Request walkthroughs.** These are the four paths to keep in mind when tracing a change:

- *Single link:* `text_link_handler` → gate checks → `show_format_selection` (or native IG / TikTok photo) → `extract_formats` in executor → `DOWNLOAD_CACHE[cache_id]` → format keyboard → `dl:` callback → disk headroom check → `queued_transfer_job` on the queue → reserve quota → `download_media` → `process_split_and_upload` → caption follow-ups if needed → delivered (refund only on failure before delivery).
- *Playlist:* plain URL with `list=` → `begin_playlist_flow` flat metadata → decision keyboard → tier selector or explorer → `playlist_job` iterates capped entries, each its own download/upload/skip, quota reserved per entry.
- *Direct file:* URL not yt-dlp-supported → `direct_upload_job` on the queue → reserve quota → `download_direct_file` (manual redirects + SSRF + size gates) → sanitize name → `process_split_and_upload(action='d')` → delivered.
- *DM relay:* poll/read source → ignore stale/de-duped items → per item `_enqueue_relay` on the queue and await the Future → download/classify/send → after the await resolves, advance the platform cursor (and persist) → next item; a failure leaves the cursor before that item.

## 3. Download pipeline

### 3.1 Routing gate and direct files

- **Only `http://` / `https://` are links** (`utils/url_validator.is_link`).
- **yt-dlp sites** are matched by `utils/downloader/supported_sites.py`, which compiles every yt-dlp extractor `_VALID_URL` except `generic` and applies the pattern with an anchored `match()` on the full URL. This is the current meaning of the historical name `is_social_media_link`. An extractor regex embedded in a query string must not make `http://127.0.0.1:.../?u=https://vimeo.com/...` look like a yt-dlp URL.
- **TikTok** routes the whole domain into the media flow because `/@user/photo/<id>` posts are in no extractor regex; `show_format_selection` probes for a photo post first.
- **Instagram is instagrapi-only.** `deliver_instagram_post` handles every Instagram link natively at highest rendition with no format keyboard. `_resolve_jar_path` returns `None`, and both `extract_formats` and `download_media` raise on an `instagram.com` URL. The old yt-dlp no-auth→cookies ladder, shadow IG extractor module and its tests were removed on 2026-12-17; no IG extraction path exists in the yt-dlp downloader.
- **Playlists:** any YouTube URL with `list=` enters the playlist flow; `watch?v=…&list=…` also offers "just this video", `/playlist?list=…` does not. Plain videos keep `noplaylist=True`.
- **Everything else** is a direct HTTP file: `aiohttp` streams to `cache/<id>/`, follows redirects manually (≤ 6 hops), revalidates scheme and SSRF on every hop, checks `Content-Length` against free disk before streaming and rechecks unknown-size files afterwards, then uploads through the splitter. Custom filenames are sanitized.

**SSRF guard.** `_is_ssrf_target` refuses any host resolving to a non-global IP (loopback, RFC1918, link-local, CGNAT, multicast, reserved) and unresolvable hosts. It runs on every routed URL before branching and on every direct-file redirect, protecting the loopback PO provider and internal services. Host checks (`url_normalize.host_matches`) compare hostname equality or subdomain — never substrings (`notinstagram.com` is not Instagram; `netflix.com` is not X).

### 3.2 Metadata fetches vs the download queue

The single-worker `DownloadQueue` (`utils/queue_manager.py`) serializes only real download+upload jobs: `queued_transfer_job`, `playlist_job`, `direct_upload_job`, and relay jobs. Format extraction and playlist metadata are spawned concurrently with `_spawn_fetch` and run in `run_in_executor`; they must never go through `queue.add_task`, or a second link would wait behind the first download just to show its buttons.

Priority runs 0 (free) through 3 (pro), stable within a priority. `MAX_QUEUE_DEPTH = 20`: rejections edit the status message and resolve the relay Future as aborted. The worker's `finally` clears `_active` and respawns exactly one worker if work remains, so a cancelled or crashed worker never wedges the queue. Priority `0` must never be truthiness-coerced to 1.

### 3.3 Strategy ladder and error classification

`formats.extract_formats` walks a per-site ladder:

- **YouTube:** `cookies+pot` only. `_apply_pot_options` raises when the provider is unavailable; no cookies-only or no-auth fallback exists.
- **Other sites:** cookies first when a usable jar exists (header-only counts as absent), then no-auth. TikTok gets one extra no-auth retry because its interstitial is stochastic.
- A winning cookie-backed attempt commits its snapshot as success; every failed attempt discards its snapshot and records auth-classified failures.
- A multi-video tweet can return `_type == "playlist"` even with `noplaylist=True`; it is unwrapped to the first playable entry (keeping the tweet title) before the storyboard check. The YouTube-worded storyboard hint appears only for YouTube URLs.
- `errors.py` maps exceptions to actionable messages: sign-in required, geo-blocked, rate-limited, private/deleted, live/storyboard-only, network, layout change.

`download_media` repeats the safety net at download time: a vanished `format_id` falls back to equivalent selectors, TikTok retries no-auth then fresh cookies, and format-type fallbacks resolve to the real on-disk file. TikTok embed URLs skip cookies (the embed page bypasses the interstitial).

### 3.4 Playlists

`extract_playlist_meta` uses flat extraction and deliberately **no PO token** — reading a playlist page needs none, so the pass stays resilient. Metadata is cached as a `type: "playlist"` entry and the user gets a decision keyboard: download the whole playlist (choose a `PLAYLIST_TIERS` selector string), explore videos page by page and pick individual ones, or take the single-video escape on `watch?v=&list=`. `PLAYLIST_MAX_VIDEOS` (default 50) caps the list.

Per-video downloads call `download_media(..., format_selector=<selector>)` because format ids differ per video; `format_id` is only for the single-video flow. A playlist job checks quota before each entry, sends each video as its own message with its own caption, and catches per-entry failures as "skipped" while continuing. A bad entry is never fatal.

### 3.5 Formats and size estimation

`extract_formats` keeps real video streams (with a height) and audio-only streams, estimates size, dedupes videos by height and audios by bitrate, and shows at most five of each.

- **Exact vs estimate.** Only a real `filesize` (content-length) is exact. `filesize_approx`, `tbr`/`vbr`/`abr × duration`, and bitrate/height heuristics are estimates that tend to overshoot and display with a `~` prefix. `_sane_filesize` discards fragment-sized artifacts so the estimator falls through to its bitrate chain.
- **Merged video size.** Video-only streams download as `{video}+bestaudio` merged to mp4, so the button shows video bytes plus the best audio stream. Muxed streams (TikTok, Twitter progressive `http-*`) already carry audio: they download as-is, never with `+bestaudio`, and their own exactness decides the prefix. Multi-audio videos sort by `language_preference` first, then bitrate, so the original-language track wins the merge.
- **CDN probe.** Blind-guess formats — no exact size and no usable duration/bitrate, and not HLS (whose URL is a manifest) — get a HEAD/Range-GET `Content-Length` probe, only for the ≤ 5 displayed options. YouTube and TikTok report stream metadata and are never probed.
- **Protecting the tap.** Videos over 2 GB are marked ⚠️ and locked for non-Premium users. The callback passes `max_height`, `best_audio_format_id`, `muxed`, and expected size into `download_media`, keeping the selector chain merged and height-capped so it cannot collapse to a low-res `/best`. Expected size also drives the early `required_merge_headroom` disk check (~2× merge peak).

### 3.6 Download, classification and thumbnails

`download_media` runs yt-dlp with `noplaylist=True`, configured proxy and user agent, a byte-bounded `outtmpl` title, PO options where applicable, a cookie snapshot when the attempt authenticates, and `writethumbnail=True`. Video merges to mp4; audio keeps the source stream as m4a without re-encode bloat. `embed_metadata_ffmpeg` writes title/artist/cover metadata (`-c copy`); thumbnails convert to JPEG. When no thumbnail sidecar exists (raw CDN or relay attachments), a video frame is extracted so every upload carries a cover. Leftover `.part`/fragment files are purged. The result carries title, uploader, duration, thumbnail, and the post's `description` for captions.

**Classification is content-based** (`utils/downloader/thumbnails.py`): image magic bytes plus `ffprobe` stream kinds (ignoring attached cover art for "has video"). `classify_media_file` returns `image` / `video` / `audio` / `other`. Never use `probe_video_dimensions`' `(320, 320)` sentinel as a photo test — it is returned for both a real 320×320 video and a file with no video stream. `ensure_photo_path` renames JPEG/PNG to match their magic and transposes WebP/GIF/BMP to JPEG; if that fails, send a document. Direct-file uploads (`action='d'`) use extension classes to pick audio vs video and send everything else as a document.

### 3.7 Filenames

Every untrusted name — yt-dlp title, URL basename, custom filename, transcript name, zip entry — passes through `utils/filenames.sanitize_filename`: directory components and traversal stripped, control/bidi characters cleaned, Windows reserved device names rejected even with extensions (`NUL.tar.gz`, `CON.foo.bar`), length bounded in bytes with stable hash + fallback so the component stays under `NAME_MAX` after `_partN` suffixes. yt-dlp's title field is separately byte-capped (yt-dlp does not bound names). `utils.security.safe_task_filename` is a strict-ASCII 150-byte wrapper for user-supplied names.

### 3.8 Upload, ceilings and splitting

Telegram allows **2 GB** via the Bot API and **4 GB** via a Premium user account. `utils/uploader_handler.py` picks per file: bot target 1900 MB / hard 2000 MB; Premium target 3900 MB / hard 4000 MB.

- **On-demand sequential splitting.** Video/audio containers split with ffmpeg `-c copy` on keyframes so each part plays independently; arbitrary files are binary-chunked. Generators yield one part at a time, so only one extra segment exists on disk, and the next chunk is clamped to the hard ceiling.
- **> 2 GB Premium path.** Used only when a Premium client exists and the recipient is Premium-whitelisted. The userbot uploads to the log channel, then the bot `copy_message`s it to the recipient (bots cannot upload > 2 GB themselves). `copy_message` is deliberate: `forward_messages` adds a "Forwarded from" header. Staging failure falls back to a direct Premium send; failures surface to the user.
- `send_single_media` dispatches audio vs video vs document (an `.mp3` with `action='d'` must use `send_audio`, not `send_video`), honors document mode, and attaches captions/reply targets. Task directories are removed in `finally`.

## 4. Cookies, sessions and tokens

### 4.1 Jar layout and write-back lifecycle

Jars live under `cookies/`: four primaries — `youtube/ytcookies.txt`, `instagram/igcookies.txt`, `tiktok/ttcookies.txt`, `twitter/xcookies.txt`; per-site jars `ytdlp/<site>.txt` (first hostname label, e.g. `reddit.com` → `reddit.txt`); and `ytdlp/cookies.txt` as global fallback. The four primaries are `0o444` at rest. yt-dlp never sees those paths: every attempt gets a disposable snapshot copied to `cache/cookies/` by `cookie_manager.acquire()`, and the caller must finish with `cookie_manager.commit(snapshot, success=...)`.

- **Success:** the snapshot is overlay-merged into the real jar — dedupe by `(domain, path, name)`, last value wins, keys are never deleted, new cookies are appended, a refused/empty snapshot is ignored — then written atomically and re-locked. This captures session rotation and keeps jars alive.
- **Failure:** discard the snapshot; auth-classified error text is recorded against the jar in `cookies/meta.json` for the freshness watchdog.
- A missing or header-only jar counts as absent. A shared `RLock` guards all read-modify-write paths (merge, overlay, admin replace).
- **Parsing is centralized in `utils/netscape.parse_cookie_line`.** Netscape exports encode HttpOnly cookies as `#HttpOnly_.domain` lines — real cookies, often `sessionid`/`auth_token`. Readers (IG guard/sig, refresher, history, admin validation, DM workers, bridge JS) strip the prefix *before* the comment check. Regression coverage: `tests/test_audit_regressions.py` and the IG/bridge suites.

`cookies/meta.json` tracks last success/failure/upload per jar; `freshness_warnings()` feeds boot logs and the admin status line. `cookies/history.jsonl` is the append-only audit trail (fingerprints only, never raw values) with snapshot copies for content-changing events under `cookies/history_snapshots/`, rotated to 40 per jar. Events include `startup`, `admin_replace`, `overlay`, `merge`, `commit_failure`, `refresher_refused`, `refresher_write`, and IG login health; view them in Admin → Cookie Jars → History.

**Admin jar writes** (`modules/admin/cookies.py::_write_cookie_jar`) hold the same lock: atomic unlock-by-replace, re-lock primaries, purge stale snapshots, touch metadata, append history, record the actor. Backups are **per jar** (`backup_path_for`: YouTube uses its `.backup`; others `<jar>.backup`); saving a backup never purges live snapshots. Navigation/cancel callbacks clear admin state so a stale prompt cannot capture a later document.

### 4.2 Headless refresher

`utils/cookie_refresher.py` visits sites sequentially (one Chromium, ~24 h jittered) to rotate cookies yt-dlp does not. Safety rules are design:

- only each jar's allowlisted domains — never cross-domain cookies;
- a site-specific **logged-in gate** must pass before any write; otherwise record `refresher_refused` and write nothing (never replace a live jar with a logged-out set);
- writes are overlays, never full replaces, and exclude **device-identity** cookies (IG `mid`/`ig_did`/`datr`, TikTok `ttwid`) because a fresh browser profile is a new device;
- per-jar proxy (`_proxy_for_jar`): only the IP-bound DM jars (`igcookies.txt`, `xcookies.txt`) use `DIRECT_FORWARD_PROXY`; YouTube and TikTok refresh direct, and X refreshes direct while its proxy breaker is open;
- Instagram visits are off by default (`COOKIE_REFRESH_IG=false`) and skipped while IG is paused or latched — instagrapi's write-back keeps that jar warm.

### 4.3 Instagram identity, sessions and the hard stop

- **instagrapi only.** The same authenticated client (`cl`) serves the DM worker, native Telegram link delivery, and Friend Media uses the same persisted session — one device identity in `direct_ig_session.json`. Never create a second client, a second session file, or a fresh `IGClient()` on rebuild. No password/TOTP fallback exists; those settings were removed.
- **No automated re-login.** A login is allowed only when the jar's `sessionid` **value** changes — never on mtime (rotation bumps mtime while the same dead sessionid remains). A rejected or challenged session arms `utils/ig_session_guard`'s persistent latch (`cache/ig_session_dead.json`). While armed, **zero** authenticated Instagram requests occur from the DM worker, Friend Media, the refresher or the yt-dlp handoff; the operator is notified once and uploads a fresh jar. Replacing the `sessionid` auto-clears the latch and permits exactly one bootstrap login under a shared lock. Network/timeout failures are transient (bounded backoff, no latch).
- **Identity coherence.** After every `load_settings()` / `login_by_sessionid()`, `ig_anti_detect.apply_identity(cl)` re-applies geo, UA, transport and app version (instagrapi init restores stale session values otherwise). Geo defaults to the egress IP (`utils/ig_geo.py`, 7-day cache; a failed live lookup is negatively cached for 30 min, and detection runs in the executor from the refresher and worker so two 8s HTTP probes never block the event loop) with optional `.env` overrides. Shortcodes decode locally; challenge auto-resolution is disabled; TLS impersonation and echo-header replay are best-effort. A fresh jar keeps the persisted device only when `ds_user_id` matches; a different account gets a fresh device.
- **Master pause.** `IG_AUTH_ENABLED=false` keeps the IG worker from starting, makes Friend Media raise `IGUnavailable`, skips IG refresher visits, and tells the relay watchdog that IG silence is intentional.
- **Optional push.** With `IG_DIRECT_MQTT_ENABLED=true`, `modules/direct_forward/ig_realtime.py` wraps the *same* `cl` with bounded reconnect (default 3) and falls back to polling; it never logs in or performs HTTP on the reader thread. The old independent MQTT client was removed for device churn.
- **Split egress.** Authenticated API/MQTT calls ride `DIRECT_FORWARD_PROXY`; signed CDN media is fetched direct by default (`IG_CDN_DIRECT=true`) so the metered proxy is not spent on bytes.

Telegram Instagram links go through `deliver_instagram_link_native` with the worker's published live client; if paused or latched, delivery fails with an actionable message and never falls through to yt-dlp.

### 4.4 PO-token provider

YouTube requires cookies plus a proof-of-origin token. `install.sh` clones `bgutil-ytdlp-pot-provider` at a pinned ref (`bgutil-provider/`), builds Deno deps, and the matching yt-dlp plugin is pip-installed. `PotProviderManager` ensures the provider binds **loopback only** (idempotent `// TGBOT_LOCALHOST_PATCH`; current upstream already defaults to loopback), launches it on `YTDLP_POT_PORT` (default `4416`; never hardcode a deployment port), waits for `/ping`, and supervises it with restart backoff. The admin PO menu can pause (supervisor stays alive), resume, restart and diagnose; state is mirrored in `utils.shared`.

**Never pin a single YouTube player client.** `YTDLP_POT_PLAYER_CLIENT` ships empty; pinning `mweb` (or any single client) makes YouTube return storyboard-only formats and drops the audio column. Leaving `extractor_args.youtube` unset lets yt-dlp merge multiple clients. Guarded by `tests/test_pot_player_client.py`.

## 5. Direct-forward DM relay

`modules/direct_forward/` relays the bot accounts' own DM streams into `DIRECT_FORWARD_CHAT_ID`. Each platform runs its own worker inside `supervisor.py`; one crash is logged without killing the others. Workers are gated by `DIRECT_FORWARD_CHAT_ID` and their enable flags; relay jobs run on the shared download queue behind interactive work.

**State and merge-only saves.** All workers write `direct_forward_state.json` through `_state_save_owned(state, {platform})` (async) or `_merge_state_save` (sync admin helpers): the freshest on-disk file is re-read, only the caller's platform section is replaced, and the write is atomic. Never call the raw full-dict save from a worker — a stale snapshot once reverted another platform's cursor and replayed the X backlog. Each platform section holds its cursors, pairing, activity watermarks and failure counters.

**Completion drives cursors.** `_enqueue_relay` returns a Future resolved only when the queued job has actually run (or failed/been dropped); workers await the batch before advancing any cursor. A dropped queued relay raises `_RelayAborted`, leaving the item unmarked for the next poll. That keeps the relay at-least-once across restarts. Each worker stamps an in-memory heartbeat; the watchdog DMs the operator once when an enabled, non-paused platform is silent for 30 minutes (15-minute boot grace). **Abort Operations is a transient pause**: the flag self-clears after 30 seconds and loops call `wait_if_stopped()` instead of exiting.

### 5.1 Instagram DM worker

The account is either a dedicated bot account the operator DMs, or the operator's own account in self-DM mode. Pairing comes from a static `IG_DIRECT_FROM_USERNAME` pre-pair or the admin handshake; self-DM is the thread with no other participant (or a persisted opaque thread id adopted from the inbox), with its own `self_last_id` cursor separate from the paired thread's `last_id`. First sighting primes to the newest item and skips history. A pair pointing at the account's own uid is ignored.

Polling is human-paced: jittered intervals (`IG_DIRECT_POLL_SECONDS`, default 900 s), `[2, 4]` s pacing per private-API call, cold-start warmup and jitter. Each poll lists threads and skips any whose `last_activity_at` stamp is unchanged (persisted activity watermark), so an idle poll costs only the inbox listing. A changed thread is paginated backwards (25/page, ≤ 8 pages / 200 items) until it closes the gap behind the cursor; messages process oldest→newest. The worker **stops at the first failed item** (a later success must not advance past it) and advances the activity watermark only after the whole thread was consumed cleanly. `IG_DIRECT_BACKFILL_MAX_ITEMS` and `burst_pace` cap bursts; the remainder resumes on later polls. An auth failure arms the hard stop; other failures retry on the jittered cadence, and a fresh jar is picked up without a restart.

### 5.2 X relay and the XChat bridge

**X self-DM** needs no second account: `<uid>-<uid>` is authenticated from the shared `xcookies.txt` jar (`auth_token` + `twid`), with no username/password or separate session file. Other accounts can be **linked** by a code handshake; linked peers live in `state.x.peers`. Sequence ids are per-conversation: self-DM uses `state.x.last_id`, each peer uses `state.x.cursors[<conv>]`; never collapse them. The worker re-reads the jar every poll — changed cookies are re-applied; a changed `twid` resets cursors, peers and failure counters and re-primes. Twikit's transaction bootstrap is pinned to `x.com/i/jf` because the new root frontend no longer serves the chunk map twikit parses.

**Sources.** The XChat Deno bridge is primary whenever `cache/xchat_inbox.jsonl` or `cache/xchat_bridge_state.json` exists; the legacy twikit self-DM poll is only a fallback when the bridge has never produced output. The bridge (`xchat_bridge.mjs`, run by the resident wrapper / `tgbot-xchat-bridge.service`) logs into X with the shared jar, recovers the XChat identity with `XCHAT_PIN`, polls with a random 10 s–10 min window, and appends canonical JSON lines (`id`, `at`, `kind` = `tweet`/`media`/`text`, optional `sender`/`conv`/`media_type`) to the inbox. It pages the full inbox and X's message-requests tray (both cursor-guarded, deduped by `conversationId`) so a linking code beyond page one is not missed; media lines carry X's numeric type (1 image, 2 gif, 3 video, 4 audio, 5 file, 6 svg), which Python maps to `send_photo`/`send_animation`/`send_video`/`send_audio`/`send_document` (legacy lines fall back to `is_photo`). Its `last_seq` lives in `cache/xchat_bridge_state.json`; first boot primes to newest, later boots resume. Both files are protected from the cache cleaner and Abort's purge — deleting the state makes the bridge skip the backlog. The bridge seeds `client.user` from `account.viewer()` when the home page no longer yields the viewer, and derives the v1 per-message key (`HKDF-SHA256(conversation_key, salt="xchat-message-key", info="{sender_id}:{message_id}", 32)`) when `contents_encryption_version >= 1`. Media without a URL is skipped with one log line. The wrapper restarts the bridge on PIN/jar/config changes; its jar signature includes nanosecond mtime, size and inode so a same-second replacement still triggers reload.

The worker reads bridge lines per conversation above its cursor, sorted by timestamp/sequence, gates senders (self always; linked peers only), and advances the matching cursor only after each successful relay. Failure counters are keyed per conversation and message (`bridge:<conv>:<id>`; legacy poll uses the message id); after three strikes the line is skipped and the cursor advanced. State is saved after every relayed line, not at batch end — a restart mid-backlog must not re-send delivered messages.

**Fetching.** Tweet shares pick the highest-quality video via yt-dlp; if the top format exceeds the ceiling, the format keyboard is posted rather than silently lowering quality. Photo-only tweets deliver natively (primary: a focal `tweet_detail` GraphQL walk independent of twikit's fragile constructors). DM attachments use a throwaway `httpx` client carrying the session cookies — never the shared client, whose jar collects duplicate `__cf_bm` cookies and wedges polling. Payloads are validated by magic bytes, not minimum size (X serves legitimate tiny PNGs). A dead `DIRECT_FORWARD_PROXY` (e.g. HTTP 410) opens a circuit breaker: polling uses a direct client, logs one warning, and re-probes the proxy every 30 minutes so a renewed subscription self-heals.

**Pairing mutates the live state dict.** The handshake adds the sender to `peers` inside the worker's own state; a throwaway copy would be overwritten by the worker's next save and every peer message would be ignored as unlinked.

### 5.3 TikTok IM WebSocket worker

TikTok uses the same self-DM idea over its IM WebSocket. The worker connects to `wss://im-ws-sg.tiktok.com/ws/v2` with the shared `ttcookies.txt` jar (the `ttwid` cookie is URL-encoded and must be unquoted before building the query), derives the access key from the web-cookie-privacy `wid`, sends a cmd-1001 connect frame, and listens for cmd-500 `NEW_MSG_NOTIFY` pushes. The push protobuf carries group wire types proto3 rejects, so parsing uses a tolerant byte-walker; dedupe is on `server_message_id`.

**Push delivers each message exactly once.** A share missed while the socket was down, or whose relay failed, is never re-pushed. A push is marked seen only after its relay actually ran; an unhandled push stays unseen. On every connect and every jittered `TIKTOK_DIRECT_RECONCILE_SECONDS` (default 900), the worker reads the HTTP IM history for the self-DM conversation and replays shares newer than the persisted `history_watermark_us` that are not in `relayed_item_ids`, oldest first. A failed share is retried on later passes up to three strikes, then recorded as relayed so it cannot pin the watermark. Operator replay requests can target specific item ids. First run primes: 15 s of initial pushes are consumed without relaying and a history watermark is set so history is not dumped.

Shares relay as `https://www.tiktok.com/embed/<itemId>`; author resolution is cosmetic and must never be fatal. Blocking cookie/`wid`/history/inbox helpers always run in an executor. Reconnects use the dedicated jittered `TIKTOK_DIRECT_POLL_SECONDS` cadence, not the IG/X interval. Photo-mode posts deliver images plus caption and the soundtrack as a separate reply; when TikTok serves only a JS shell (no hydration JSON), the photo path degrades and the normal yt-dlp video/audio path runs.

### 5.4 Captions and delivery

Relay captions use two blocks: **A** is the post's own text/description, **B** is the generated header (`📥 **Platform DM** from …`, optional author and link). Short content becomes `A + B` on the media. Telegram caps media captions at 1024 characters; longer text is never dropped and never spliced onto the media — the media is sent with only the header as caption and the full `A + B` follows as one rich-text reply (up to 32,768 chars, falling back to 4,096-char chunks). If the header alone exceeds 1,024 chars, it is truncated on a line boundary with an ellipsis and the full header goes in the follow-up. `modules/direct_forward/common.py` owns `_compose_caption`, `_send_followups`, `_header_lines` and `_download_and_deliver`; the downloader reuses them for link captions. Relayed media is classified by content before sending (image → photo, video → splitter, audio → audio, unknown → document); a failed yt-dlp relay of an Instagram share may still deliver the share's preview image with a note.

## 6. Friend Media Archiver

`modules/friend_media/` archives friends' Telegram profile photos/stories (and optionally Instagram posts/stories/highlights) to a place only the operator can see. It is separate from the DM relay and uses `premium_app` to read; the bot account never messages a friend.

- **The only friend-touching calls are silent contact mutations** (`delete_contacts` / `add_contact` so the real name is stored). Delivery goes to the configured destination: `logchannel` (user account uploads to the log channel, bot `copy_message`s to the creator), `me` (Saved Messages), or an explicit chat id the operator owns. Always `copy_message`, never `forward_messages`.
- **Watermarks advance only after delivery.** `seen_*` ids are appended after the media is sent; IG `last_ig_media_pk` advances only across the contiguous delivered prefix.
- **Slow by design:** jittered pacing on Instagram private-API calls and friend-to-friend gaps — do not tighten. With `IG_AUTH_ENABLED=false` or the IG latch armed, IG work is skipped (`IGUnavailable` / `ig_paused`) while Telegram archiving continues; a highlights 403 after a working profile phase skips highlights but still delivers the archive.
- The auto watcher always starts and re-reads live enablement and interval each cycle (jittered), so console toggles need no restart.

## 7. Access control, subscriptions and the admin console

**Gate.** `utils/gate.py` owns `database.json` (atomic temp+fsync+replace): authorized users, blacklist, Premium-upload whitelist, per-user document mode, and subscription settings. In legacy mode the group-(-1) gate rejects unknown private senders by blacklisting them; with subscription mode enabled, strangers are not auto-blacklisted — they get the single self-contained greeting/subscription prompt. The creator always passes.

**Subscriptions** (`modules/subscription/`, `utils/subscription/`) are toggleable and entirely in-chat (no Mini App). Tiers in `utils/subscription/tiers.py`: free (5/day, priority 0), Basic (100/day, 1), Plus (500/day, 2), Pro (2500/day, 3). Quota resets at 00:00 UTC; admission is checked at submission, then each job reserves one unit atomically at execution (`try_consume_quota`, same `_QUOTA_LOCK` as the DB write; refunded when nothing was delivered). This closes the check-then-increment race between concurrent handlers and native IG delivery. Priority feeds `DownloadQueue.add_task`; free is genuinely lowest. Optional multi-channel force-join requires membership in every configured channel before the free path; `/start` verification re-checks live, and admin channel add (username or numeric) only stores an identifier after `get_chat()` resolves it. Payments support Telegram Stars (`sendInvoice`, raw pre-checkout handler, successful-payment handler) and TON inbound transfers with memo decoding; both credit the plan and append `sub_used_tx` in one `store.credit_subscription_payment()` write so redelivery cannot extend twice or leave a charge marked spent without a subscription. Expiry and revocation come from the store and must not leave paid-only extras authorized.

**Admin console** (`modules/admin/`, Telegram-only): `/start` or `console` as creator opens inline menus — users/blacklist, Premium-upload whitelist, cookie jars (replace, validate, per-jar backup/restore, history, per-site jar, live yt-dlp diagnosis), PO provider, Premium session generation (temporary client, dial-pad code entry — never ask for the login code in chat — and a self-restart via the sentinel), direct-forward pairing/PIN, Friend Media, subscriptions, Abort Operations and Restart. `USER_STATES` / `ACTIVE_PROMPTS` form the text-input state machine; every navigation/cancel callback clears them. Callback handlers answer the spinner on errors and treat `MESSAGE_NOT_MODIFIED` as a no-op. Toggling a feature writes its `.env` key via python-dotenv `set_key`; only explicitly coded toggles are read live, otherwise a restart applies it. Cookies must be uploaded as `.txt` documents — pasted text is rejected for primary jars because Telegram truncates it.

**Extras** (`modules/github|youtube|translate|web/`) are pure-HTTP group-0 handlers behind the security gate: GitHub link panels, search/user/trending plus `gh:` callbacks (group 2), YouTube search/transcripts, `/tr`, `/web`. `/ytch` searches inside the requested channel via its own `/@handle/search?query=` tab (not global `ytsearch`); search extraction runs in the executor. They gate through `utils.subscription.access.can_use_extras`, which delegates to the same `check_access` as the downloader (legacy `is_authorized` alone would keep an expired subscriber authorized forever). GitHub link replies call `stop()` in group 0 to preempt the downloader; file downloads use the shared queue and uploader.

## 8. Logging, monitoring and security posture

- **Logging.** Root at INFO fans out to the rotating local file and the Telegram log channel. Both channel handlers run on a bounded queue drained by a fixed small worker pool (2 workers, 1,000 records): when the remote is slow, records are dropped instead of spawning per-record threads (which once exhausted the process thread limit and crash-looped sessions). Messages are token-redacted, HTML-escaped, truncated to the rich-message limit (~32,768 chars), and sent via `sendRichMessage` with a plain `sendMessage` fallback. Upload-retry warning spam is filtered from the channel only. Handler registration is idempotent; outgoing API sends are logged by patched client methods except sends to the log channel. The log channel is mandatory.
- **Streaming.** Forwarding a private document/video/audio/voice creates a 128-bit random token valid 24 h; `/stream/<token>/<filename>` validates the filename, fetches the message via the bot client, and yields MTProto chunks with no server-side file. Expired entries are pruned lazily; `Accept-Ranges` is disabled.
- **Monitoring.** The Go monitor is a separate static binary with its own unit (installed, not auto-enabled; also launched detached by the bot when absent). It samples `/proc` at 15 s, posts averages and threshold warnings to the log channel via the raw Bot API, and needs no venv, so it survives bot crashes. `utils/system_monitor.py` only dedupes and spawns. In-process health: relay watchdog heartbeats, cookie freshness warnings, PO health loop and admin diagnostics.
- **Security.** `.env` holds every secret and is never echoed or committed; it is parsed dotenv-style in `run.sh`, the bridge wrapper and the PO path (never `source`), and units deliberately have no `EnvironmentFile`. `.gitignore` keeps `.env`, sessions, cookies/history, state and caches out of git. Logs and history carry fingerprints, never raw cookie values or tokens. URL handling enforces http/https, length, hostname matching and the every-route SSRF guard. Complete invariant list: [AGENTS.md](../AGENTS.md); deploy/recovery: [docs/OPERATIONS.md](OPERATIONS.md).

## 9. Key invariants and failure modes

Each rule maps to a real outage; break one and the failure returns.

| If you change… | Failure it re-creates |
|---|---|
| Queue worker cleanup or priority coercion | Stale `_active` wedges downloads; free tier jumps paid users; depth-cap rejections hang relay futures |
| Metadata through `DownloadQueue` | Format buttons wait behind an unrelated download (`_spawn_fetch` + executor is mandatory) |
| Cursor advanced on enqueue, or saved only at batch end | Restart re-sends backlog or skips queued relays; IG must stop at the first failed item |
| Full-dict save from a direct-forward worker | One worker clobbers another platform's cursor; use `_state_save_owned` / `_merge_state_save` |
| X failure keyed only by message id | One conversation's failures strike or clear another's; keys are per-conversation (`bridge:<conv>:<id>`) |
| XChat bridge cursor files removed by cache/abort purge | Bridge re-primes to newest and skips the backlog — files are protected |
| Cookie snapshot bypassed, or direct jar handed to yt-dlp | Concurrent writes corrupt jars; rotation write-back is lost; `0o444` jars stay stale |
| Write-back deleting keys or replacing the jar | Invalid session / logged-out visit wipes the live jar; merge only, refuse empty/no-login snapshots |
| mtime-based IG re-login or any auto re-login | Rejected session is hammered → deeper enforcement/suspension; gate on `sessionid` value and the latch |
| Second IG client, session file or credential path | Device churn triggers checkpoints (history in [HISTORY.md](HISTORY.md)); yt-dlp must never reach Instagram |
| Pinned YouTube player client, or no PO provider | Storyboard-only “360p” keyboard or total YouTube failure — there is no fallback |
| Dropping `#HttpOnly_` handling | `sessionid`/`auth_token` become invisible to guard, history, refresher and validation |
| Unanchored extractor pattern / substring host check | Query-string URL bypasses the routing gate and SSRF guard; `notinstagram.com` matches Instagram |
| SSRF guard only on the first hop | Redirect reaches loopback/private services (PO provider) |
| Media type from the 320×320 probe | Audio/photo misrouted → `PHOTO_EXT_INVALID`, dropped relay; classify by magic + ffprobe |
| Unbounded filename/title/zip entry | `OSError [Errno 36] File name too long`; traversal escapes the task dir |
| Caption spliced beyond 1,024 chars | Telegram rejects the media upload; overflow belongs in follow-ups |
| Per-record logger threads / unbounded channel queue | Thread exhaustion during network degradation takes down the bot |
| `ulimit -v` or `EnvironmentFile=` in units | Deno/V8 cage OOM; systemd mangles `.env` values (unit is a template; `run.sh` parses `.env`) |
| Bale / WebApp re-added without explicit request | Removed by operator decision; see below |

**Triage starting points.** A silent bot with a live process usually means the queue worker died (look for the queue respawn log) or a handler error before reply; a dead process is systemd/`logs/bot.log`. Silent Instagram is usually `IG_AUTH_ENABLED=false`, the latch in `cache/ig_session_dead.json`, or a dead sessionid in `cookies/instagram/igcookies.txt` — never "fix" it by re-logging in. A stalled X relay points at `tgbot-xchat-bridge` logs or the per-conversation cursor/failure keys; a stalled TikTok relay points at the WebSocket reconnect and the history reconciler. Cookie trouble shows up first in `cookies/meta.json`, `cookies/history.jsonl` and the Admin freshness line. Full runbooks are in [docs/OPERATIONS.md](OPERATIONS.md).

## 10. Removed features and legacy paths

- **Telegram only:** the Bale.ai frontend (`modules/bale/`, `BaleChannelHandler`, `aiogram`, all `BALE_*` settings) was removed 2026-10-18; the Admin and Subscription WebApps/Mini Apps were removed 2026-08-26. FastAPI is now only the stream server. Do not re-add either without an explicit ask.
- **Retired Instagram machinery:** password/TOTP login and its credentials, the independent MQTT client, automated re-login, and `friend_media_ig_session.json`. The only supported way to create an Android app session is `tools/mint_ig_session.py`; a Chrome-exported web session is not a substitute.
- **Old module paths:** `utils/downloader.py`, `modules/admin.py`, `modules/direct_forward.py` and `utils/logger.py` are split packages now. All pre-consolidation docs (`blueprint.md`, `docs/DOWNLOADER.md`, `docs/COOKIES.md`, `docs/INFRA.md`, `docs/TIKTOK.md`, `docs/memory/`, `docs/sessions/`, `docs/reference/`, the old setup guides) were retired and deleted on 2026-12-17; git history retains them. The canonical set is README.md, AGENTS.md, this file, OPERATIONS.md, HISTORY.md plus `.env.example`. `reference/` is untracked research and must never be required at runtime.
- **Reference material:** `apiDocuments/telegramAPI.md` is a raw upstream API dump; `learn/README.md` is a retired pointer to the former tutorial. Neither is current project documentation.
- **Keeping docs true:** when behaviour changes, update this file together with the matching sections of AGENTS.md, OPERATIONS.md or HISTORY.md in the same change. Do not create per-session reports, handoff notes or memory snapshots again.
