# Operations runbook

Current as of **2026-12-17**. This is the operator handbook for tgbot: provision, run, configure, recover, and handle Instagram without leaking credentials.

Canonical set: [README.md](../README.md) (overview), [AGENTS.md](../AGENTS.md) (contributor invariants), [ARCHITECTURE.md](ARCHITECTURE.md) (how it works), [HISTORY.md](HISTORY.md) (dated incidents and decisions), and this file (operations). `.env.example` is the exhaustive configuration reference. The pre-consolidation docs were deleted on 2026-12-17; git history holds them, and HISTORY.md records their durable findings.

Contents:

1. [Deployment facts and fresh provisioning](#1-deployment-facts-and-fresh-provisioning)
2. [Service lifecycle, logs and deploy](#2-service-lifecycle-logs-and-deploy)
3. [Configuration](#3-configuration)
4. [Admin console map](#4-admin-console-map)
5. [Message commands](#5-message-commands)
6. [Cookies and the Instagram hard stop](#6-cookies-and-the-instagram-hard-stop)
7. [Direct-forward (Instagram, X, TikTok)](#7-direct-forward-instagram-x-tiktok)
8. [VPS recovery, security, dependencies and backups](#8-vps-recovery-security-dependencies-and-backups)
9. [Tool scripts](#9-tool-scripts)
10. [Troubleshooting quick reference](#10-troubleshooting-quick-reference)
11. [Secret hygiene and change discipline](#11-secret-hygiene-and-change-discipline)

## 1. Deployment facts and fresh provisioning

- Local editor repo: `C:\Users\kohina\tgbot`. Runtime box: VPS `czech`, reached with `ssh czech` (key auth), user `dev`, repo `/home/dev/opencode/tgbot`.
- `tgbot.service` runs `./run.sh` (which `exec`s `venv/bin/python main.py`). `tgbot-monitor.service` is a standalone static Go binary (`build/tgbot-monitor`). `tgbot-xchat-bridge.service` supervises the Deno XChat sidecar. On czech there is also an optional, manually installed `cookie-watch.service` (`tools/cookie_watch.sh`); `install.sh` does not create it.
- Python venv: `venv/`; main log: `logs/bot.log`; state: `database.json`, `direct_forward_state.json`, `direct_ig_session.json`, `cache/`, `cookies/`.
- `.env` is parsed dotenv-style by `run.sh`, the bridge wrapper, and `config.py`. Systemd units deliberately have **no** `EnvironmentFile=`. Never `source .env`; values may contain shell metacharacters. `run.sh` owns the runtime env.
- Telegram is the only frontend and there is exactly one log channel. FastAPI on port 8080 is the streaming server only; Bale and the Admin/Subscription WebApps were removed. `Dockerfile`/`docker-compose.yml` are legacy and are not the supported deployment path.

Before provisioning, have: an Ubuntu 24.04 VPS (1 GB works with the installed 2 GB swap; 2 GB+ is comfortable); Telegram `API_ID`/`API_HASH`, a bot token, the creator's numeric user ID, and a private log channel where the bot is an admin; outbound access to Telegram and the target sites. Deno, Node/npm, Playwright Chromium and the provider are installed by `install.sh`; no Go toolchain is needed for the prebuilt monitor.

On a fresh Ubuntu 24.04 VPS:

```bash
git clone <your-repo-url> tgbot
cd tgbot
./install.sh                 # idempotent: packages, Deno>=2, venv, Playwright, npm, bgutil, monitor, swap, units
$EDITOR .env                 # API_ID, API_HASH, BOT_TOKEN, SYSTEM_CREATOR_ID, LOG_CHANNEL_ID (required)
sudo systemctl enable --now tgbot tgbot-monitor
tail -f logs/bot.log
```

`install.sh` installs the apt packages and canvas build libs, Deno, the Python venv and requirements, Playwright Chromium, XChat npm deps, the pinned bgutil provider (`YTDLP_POT_PROVIDER_REF`, default `2.0.2`), and the prebuilt monitor. It ensures a 2 GB swap file, renders the templated systemd units, copies local TLS certificates if present, and seeds `.env` from `.env.example`. It does **not** start `tgbot` or `tgbot-monitor`; it installs and enables the harmless-when-unconfigured XChat bridge. It does not create `cookie-watch.service`.

Provisioning notes:

- `install.sh` is safe to re-run. Under `sudo ./install.sh` it chowns the venv, provider and Deno to the real invoking user and creates `.env` owned by that user with mode `0600`.
- The unit files are templates (`__USER__`, `__GROUP__`, `__PROJECT_DIR__`, `__MEMORY_MAX__`). `install.sh` tunes `MemoryMax=` from RAM; do not hand-edit the rendered unit.
- If the Let's Encrypt certificate path the installer expects exists, it copies the certificates to `certs/` and installs a renewal hook; otherwise the stream server runs plain HTTP. Set `DOMAIN` to the URL users will actually reach and keep `SSL_CERT_PATH`/`SSL_KEY_PATH` consistent with it.
- `run.sh` deliberately sets only `ulimit -n`, `-u`, and `-f`; never add `ulimit -v` (it breaks Deno/V8 virtual-memory reservations). RAM protection is swap plus systemd `MemoryMax=`.

Required `.env` values: `API_ID`, `API_HASH`, `BOT_TOKEN`, `SYSTEM_CREATOR_ID`, and a private `LOG_CHANNEL_ID` with the bot as an admin that can post. The bot refuses to start with `LOG_CHANNEL_ID=0`. `DOMAIN`, `SSL_CERT_PATH`, `SSL_KEY_PATH` are optional; port 8080 is fixed. After startup, send `/start` or `console` to the bot from the creator account, open the Admin Console, and upload cookies / configure the PO provider there.

`./uninstall.sh [--yes]` reverses provisioning (units, provider, venv, Deno, swap, canvas libs, certbot hook, and the manifest-recorded XChat `node_modules`/Playwright browser cache). It deliberately leaves `.env`, `database.json`, `logs/`, `cache/`, and cookies untouched. Keep `.env` and cookies backed up separately; see §8.

## 2. Service lifecycle, logs and deploy

```bash
ssh czech
cd /home/dev/opencode/tgbot
sudo systemctl status tgbot --no-pager
sudo systemctl start tgbot
sudo systemctl stop tgbot
sudo systemctl restart tgbot
sudo systemctl restart tgbot-monitor tgbot-xchat-bridge
tail -f logs/bot.log
sudo journalctl -u tgbot -f
```

If `sudo` is unavailable, a graceful restart is `kill -TERM $(systemctl show tgbot -p MainPID --value)`; `Restart=always` relaunches it after a few seconds. Never run `./run.sh` or `python main.py` while the unit is active — a second Telegram poller conflicts with the first. Do not restart while an operator download is in flight: the queue and jobs are in memory and are lost. The Admin Console's Restart button has the same effect.

Logs: `logs/bot.log` is the primary timestamped log, rotated at 5 MB with four files (`bot.log` + `.1`–`.3`). `journalctl -u tgbot` catches stdout/stderr and startup crashes. `tgbot-monitor` logs to its journal; if the bot spawns it detached without the unit, it writes `logs/system_monitor.log` (the old file on czech is stale). The XChat wrapper and sidecar log to `journalctl -u tgbot-xchat-bridge`. The optional `cookie-watch` writes `logs/cookie_watch.log`.

Deploy (normal path):

```bash
# local
git status --short              # only intended source/docs changes
git add <paths> && git commit -m "fix: ..." && git push

ssh czech 'cd /home/dev/opencode/tgbot && git pull --ff-only && git log -1 --oneline'
ssh czech 'sudo systemctl restart tgbot'
```

Never rsync/copy `.env`, cookies, session files, caches, or `direct_forward_state.json`. Docs-only changes need no restart; code, requirements, `.env`, or unit changes do. `run.sh` installs requirements only when the sha256 of `requirements.txt` differs from `venv/.tgbot-requirements.sha256` (written by `install.sh`/successful pip), so restarts do not depend on PyPI being reachable; a changed requirements file triggers one `pip install` on the next start. Do not edit rendered `/etc/systemd/system/tgbot.service` by hand; change `deploy/tgbot.service` and re-run `install.sh`.

The standalone monitor samples `/proc` every 15 s, sends a `#system` report every 15 minutes, and warns when CPU/RAM/disk exceed 80%; it keeps reporting while `tgbot` is down. `tgbot-monitor.service` is installed but not auto-enabled by `install.sh`; enable it on a new box. The bot also tries to spawn a detached monitor when the unit is absent; the systemd unit is what survives reboot.

Post-restart checklist:

```bash
cd /home/dev/opencode/tgbot
systemctl is-active tgbot tgbot-monitor tgbot-xchat-bridge
systemctl show tgbot -p MainPID -p NRestarts
sleep 15 && tail -n 50 logs/bot.log
grep -nE '\| (ERROR|CRITICAL)|Traceback' logs/bot.log | tail -20
```

- Startup should show the Telegram logger linked, cookie jars initialised, the PO provider healthy, handlers registered, and direct-forward workers started only for enabled platforms.
- `NRestarts` counts automatic restarts and resets on a manual start/restart; a rapid climb means a startup crash loop. Check the journal, not just `is-active` (systemd can say `active` between crash-loop attempts).
- After an Admin self-restart, the bot sends an online confirmation; if it never arrives, use SSH.
- A first start without cookies/PO configuration is allowed to run, but YouTube downloads will fail until the provider and jars are ready.

## 3. Configuration

`.env.example` remains the exhaustive reference. Grouped key knobs and defaults (values are defaults unless noted; “unset” means empty):

| Group | Key knobs (default) | Notes |
|---|---|---|
| Telegram core | `API_ID=0`, `API_HASH=`, `BOT_TOKEN=`, `SYSTEM_CREATOR_ID=0`, `LOG_CHANNEL_ID=0`, `PREMIUM_STRING_SESSION=` | All required except the Premium session. Creator is the only admin. |
| Stream / TLS | `DOMAIN=http://YOUR_VPS_IP:8080`, `SSL_CERT_PATH=`, `SSL_KEY_PATH=` | Uvicorn listens on `0.0.0.0:8080`; TLS is enabled when both cert paths exist. |
| Generic proxy | `SOCKS5_PROXY`, `ALL_PROXY`, `HTTPS_PROXY`, `HTTP_PROXY` (unset), `YTDLP_USER_AGENT=` | First set var becomes `YTDLP_PROXY`/download proxy. Leave unset on a normal VPS. Separate from `DIRECT_FORWARD_PROXY`. |
| PO token | `YTDLP_POT_ENABLED=true`, `YTDLP_POT_PORT=4416` (czech `.env` overrides to 4417), `YTDLP_POT_PROVIDER_PATH=bgutil-provider/server`, `YTDLP_POT_PROVIDER_REF=2.0.2`, `YTDLP_POT_DENO_BIN=deno`, `YTDLP_POT_PLAYER_CLIENT=` | Loopback only. Leave player client empty. Keep `.env` provider ref in sync with the default; a stale override makes `install.sh` reconcile the checkout to that older tag. The 2026-12-17 audit aligned czech's override from `1.3.1` to `2.0.2`. |
| Downloads | `PLAYLIST_MAX_VIDEOS=50`; runtime `MAX_QUEUE_DEPTH=20`, cache age 2 h, disk guard 95% | Queue depth/cache age/disk guard are code constants; playlist cap is env. |
| Cookie lifecycle | `COOKIE_WRITEBACK_ENABLED=true`, `COOKIE_STALE_WARNING_DAYS=21`, `COOKIE_REFRESH_ENABLED=true`, `COOKIE_REFRESH_HOURS=24`, `COOKIE_REFRESH_IG=false` | IG stays out of the headless refresher by default. |
| Direct-forward base | `DIRECT_FORWARD_CHAT_ID=0`, `DIRECT_FORWARD_POLL_SECONDS=300`, `DIRECT_FORWARD_POLL_JITTER_PCT=40`, `DIRECT_FORWARD_PROXY=` | Chat ID 0 disables the relay. Proxy is optional but strongly advised for IG. |
| Instagram | `IG_AUTH_ENABLED=true`, `IG_DIRECT_ENABLED=false`, `IG_DIRECT_FROM_USERNAME=`, `IG_DIRECT_TRANSPORT_IMPERSONATE=chrome136`, `IG_DIRECT_COUNTRY/COUNTRY_CODE/LOCALE/TZ_OFFSET/TZ_NAME=` empty (auto), `IG_PUBLIC_USER_AGENT=`, `IG_CDN_DIRECT=true`, `IG_DIRECT_POLL_SECONDS=900`, `IG_DIRECT_MQTT_ENABLED=false`, `IG_DIRECT_MQTT_FALLBACK_SECONDS=1800`, `IG_DIRECT_MQTT_MAX_RECONNECTS=3`, `IG_DIRECT_MQTT_PING_SECONDS=15`, `IG_DIRECT_BACKFILL_MAX_ITEMS=150`, `IG_DIRECT_REACT_EMOJI=👍` | `IG_AUTH_ENABLED` is the master pause. Empty geo fields auto-detect from egress IP. |
| X / XChat | `X_DIRECT_ENABLED=false`, `XCHAT_PIN=`, `XCHAT_POLL_MIN_SECONDS=10`, `XCHAT_POLL_MAX_SECONDS=600` | X uses the shared `xcookies.txt`; no separate session file. |
| TikTok | `TIKTOK_DIRECT_ENABLED=false`, `TIKTOK_DIRECT_POLL_SECONDS=300`, `TIKTOK_DIRECT_POLL_JITTER_PCT=40`, `TIKTOK_DIRECT_RECONCILE_SECONDS=900`, `TIKTOK_DIRECT_BACKFILL_MINUTES=1440` | WS push plus HTTP reconciliation. |
| System monitor | `SYSMON_POLL_SECONDS=15`, `SYSMON_REPORT_INTERVAL=60`, `SYSMON_WARN_PCT=80`, `SYSMON_WARN_SECONDS=60`, `SYSMON_TOP_N=20`, `SYSMON_HISTORY_SAMPLES=240`, `SYSMON_DISK_PATHS=.` | Report interval is in samples. |
| GitHub | `GITHUB_TOKEN=`, `GITHUB_ZIP_MAX_FILES=750`, `GITHUB_ZIP_MAX_BYTES=536870912` | Token optional; anonymous rate-limited. |
| Subscriptions | `SUB_ENABLED=false`, `SUB_FREE_ENABLED=false`, `SUB_CHANNEL_ID=0`, `SUB_CHANNEL_USERNAME=`, `SUB_TON_ADDRESS=`, `SUB_TON_API_KEY=`, `SUB_RATE_LIMIT_SECONDS=3` | Multi-channel list lives in `database.json`; tiers/prices are code constants. |
| Friend Media | `FRIEND_MEDIA_ENABLED=true`, `FRIEND_MEDIA_DESTINATION=logchannel`, `FRIEND_MEDIA_IG_ENABLED=false`, `FRIEND_MEDIA_MAX_PHOTOS=2000`, `FRIEND_MEDIA_MAX_STORIES=100`, `FRIEND_MEDIA_MAX_POSTS_PER_RUN=10`, `FRIEND_MEDIA_IG_HIGHLIGHTS=true`, `FRIEND_MEDIA_SCHEDULE_MINUTES=60`, `FRIEND_MEDIA_SEND_DELAY=1`, `FRIEND_MEDIA_ARCHIVE_PACE_MIN/MAX=4/10`, `FRIEND_MEDIA_FRIEND_GAP_MIN/MAX=20/60` | Destination `logchannel`/`saved`/`me` or a numeric chat ID. IG is skipped while paused/latched. |

Manual `.env` edits require a restart. Admin toggles that write `.env` may live-apply and restart themselves; see §4. Do not put secrets in command arguments, logs, docs, or tracked files.

How a change is applied:

| Change | Apply |
|---|---|
| Manual `.env` edit | Restart `tgbot`; `run.sh`/`config.py` read it at startup. |
| `requirements.txt` change | Restart `tgbot` (`run.sh` runs `pip install -r` because the hash stamp changed); verify `pip check`. |
| `deploy/*.service` change | Re-run `./install.sh` (or copy/render carefully), `daemon-reload`, restart. |
| Admin → Direct-Forward enable | Writes `.env` and auto-restarts. Disable takes effect on the next restart. |
| Admin → IG Auth | Off stops the IG worker at its next check; on writes `.env` and auto-restarts. |
| Admin → PO Start/Stop | Live (provider process only); supervisor stays alive. |
| Admin → Premium Save | Writes `.env` and auto-restarts. |
| `XCHAT_PIN` / X cookies / `XCHAT_POLL_*` | Bridge wrapper picks it up within ~5 s; unit restart not needed. |
| `xchat_bridge.mjs` code change | Restart `tgbot-xchat-bridge` (the wrapper reloads env/jar, not the JS module). |

## 4. Admin console map

Open with `/start` or plain text `console` as the creator. All callbacks are creator-only. Re-tapping an open menu is harmless (`MESSAGE_NOT_MODIFIED`). Any navigation/cancel clears pending text prompts.

| Area | Buttons / inputs | Behaviour |
|---|---|---|
| Users | 👥 List Users, ➕ Add User, ➖ Remove User, 🚫 Blacklist Logs, 🔓 Unban | Whitelist/blacklist in `database.json`. Unknown senders are blacklisted in legacy mode, or shown the subscription prompt when subscription mode is enabled. |
| Doc Mode | 📄 Doc Mode | Per-user toggle: send media as documents instead of video/audio. |
| Cookie Jars | 🍪 Cookie Jars | See below. |
| Premium Uploads | 👑 Add/Remove Premium, 🔑 Generate Session, 🧹 Cleanup Stale Gen | 4 GB userbot uploads for whitelisted users (plus creator). See below. |
| PO Token | 🔐 Test Stack, Run Diagnosis, Start Provider, Stop Provider, Refresh | Shows running/available/enabled and endpoint. See below. |
| Subscriptions | 💳 Free tier, Add/Remove channel, Grant/Revoke, List subs | See below. No master on/off button. |
| Direct-Forward | 📨 Enable/Disable IG/X/TikTok, Pair/Unpair IG, Test X Cookies, Link X account, Unlink all X, Test TikTok, Set X Chat PIN | See §7. |
| Friend Media | 📸 List Friends, Telegram Contacts, Check All, Archive IG username (no add), Set check interval | See below. |
| IG Auth | 🔐 IG Auth | Master pause for **all** authenticated Instagram features. Off writes `IG_AUTH_ENABLED=false`; on writes `true` and auto-restarts. See §6. |
| Abort / Restart | 💥 Abort Operations, 🔄 Restart Bot | Abort clears pending jobs, pauses relays/archives ~30 s (then auto-resumes), and purges non-protected cache; it does not kill the active job or disable a relay. Restart asks confirmation, drops in-flight jobs, and self-restarts. |
| Close | ❌ Close Console | Deletes the console message. |

**Cookie jars.** Menu: YouTube, Instagram, TikTok, X/Twitter, Global (`cookies/ytdlp/cookies.txt`), ➕ Per-Site Jar.

- Every jar has 📤 Download, ✏️ Replace, 📜 History. **YouTube additionally has** 🧪 Test, 💾 Save Backup, ♻️ Restore Backup; do not restore another jar from YouTube's backup.
- Replace accepts a `.txt` document (or `text/*`), never pasted text. It validates real Netscape lines, writes `.autobak`, atomically replaces, re-locks primary jars `0444`, purges stale snapshots, updates meta/history, and keeps `direct_ig_session.json` for IG.
- Per-site: send the site name (`[a-z0-9][a-z0-9.-]*`), then the `.txt` document → `cookies/ytdlp/<site>.txt`.
- 📜 History shows the fingerprint timeline (newest first) and points at `cookies/history_snapshots/`; raw events are in `cookies/history.jsonl`. A jar change is recorded before/after the first IG session-death marker for correlation.
- 📤 Download sends the active jar to the creator chat as a document. Treat that message as secret and delete it after use.
- Saving a backup does not purge live yt-dlp snapshots. Backups are per jar (`ytcookies.backup`, otherwise `<jar>.backup`); the current keyboard exposes Save/Restore only on YouTube.

**Premium session generation.** Phone must be international (`+...`). Enter the login code with the inline **dial pad** (never as chat text — Telegram invalidates shared codes); a typed code is rejected. Enter the 2FA password if asked, then Save to `.env` (writes `PREMIUM_STRING_SESSION` and auto-restarts) or Discard. A temp login client expires after 15 minutes; Abort disconnects it. The displayed session string is a credential: save it via the button, never paste it into docs/chat.

**PO Token.** Shows provider running/available/enabled, endpoint `127.0.0.1:${YTDLP_POT_PORT}`, and four actions plus Refresh. **Stop** pauses the provider while the supervisor stays alive; YouTube downloads fail while it is stopped (no fallback). **Start** resumes it. Diagnosis compares no-auth / cookies-only / cookies+PO real format counts. **Test Stack** runs a live extraction.

**Subscriptions.** Free tier toggle; Add/Remove channel (numeric ID or `@username`; `0`/`clear` clears all); Grant accepts `<user_id> <tier> [days]` (tier `basic|plus|pro`, 1–3650 days); Revoke; List. Tiers are fixed in `utils/subscription/tiers.py`: free 5/day, Basic 100/day 100⭐, Plus 500/day 250⭐, Pro 2500/day 500⭐; priorities 0–3 (free lowest). Daily quota resets at 00:00 UTC and is checked at submission and again at queue execution. Free access requires membership in **all** configured channels when channels exist. There is no in-console master on/off; `sub_settings.enabled` in `database.json` (seeded from `SUB_ENABLED`) controls whether subscription mode is active.

**Friend Media.** `List Friends`, `Telegram Contacts`, `Check All`, `Archive IG username (no add)`, `Set check interval`. Per friend: check now / full backfill, Telegram pics/stories, IG stories/posts, archive zip, remove. Delivery goes only to `FRIEND_MEDIA_DESTINATION` (`logchannel` = user account uploads to the log channel, then bot copies to creator; `saved`/`me`/numeric chat). It never messages a friend; the only friend-touching calls are silent contact edits. Pacing is deliberately slow. IG work is skipped when `IG_AUTH_ENABLED=false` or the latch is armed.

## 5. Message commands

| Command / input | Effect |
|---|---|
| `/start`, `console` | Admin console for creator; greeting / subscription or join prompt for others. |
| `/subscription`, `/quota` | Tier/status keyboard; remaining daily quota. |
| `/yt <query>`, `/yt <limit> <query>` | YouTube search. |
| `/ytrecent @channel [n]`, `/ytch @channel <query>` | Recent channel videos; channel-scoped search. |
| `/transcript <youtube_url>` | Fetch subtitles as a text file via the queue. |
| `/search <query>`, `/user <name>`, `/trend` | GitHub repository search, user repos, weekly trend. |
| `/tr src:dst <text>`, `/web <url>` | Translate; webpage → Markdown. |
| Paste an `http(s)://` link | Format selection (or native Instagram delivery, playlist tiers, or direct-file path). |
| `https://... \| name.ext` | Download and rename the result. |
| Forward a Telegram file to the bot | 24-hour `DOMAIN/stream/<token>/<filename>` link. |

GitHub repo/issue/gist links open the GitHub panel. Only `http://`/`https://` are links; `file://`/`ftp://` are plain text. Playlists with `list=` use the tier/explore flow; per-item failures are skipped, not fatal.

## 6. Cookies and the Instagram hard stop

Jar layout and lifecycle:

- Paths: `cookies/youtube/ytcookies.txt`, `cookies/instagram/igcookies.txt`, `cookies/tiktok/ttcookies.txt`, `cookies/twitter/xcookies.txt`; per-site `cookies/ytdlp/<site>.txt`; global `cookies/ytdlp/cookies.txt`.
- Primary jars are `0444` at rest. yt-dlp never gets the real path: `cookie_manager.acquire()` gives each run a snapshot in `cache/cookies/`; `commit(success=...)` overlay-merges rotations (dedupe by `(domain,path,name)`, last wins, no deletions, empty snapshots refused) and discards failures. `#HttpOnly_` lines are real cookies; the shared parser strips the prefix before the comment check.
- Auth failures update `cookies/meta.json`. `cookies/history.jsonl` stores fingerprints, never raw values; `cookies/history_snapshots/` stores full jars (treat as secrets), rotated to 40 per jar.
- The headless refresher is sequential (one Chromium), runs roughly every 24 h, uses per-jar domain allowlists, refuses logged-out writes, and excludes device-identity cookies (`mid`/`ig_did`/`datr`, `ttwid`). Only IG/X refreshes use `DIRECT_FORWARD_PROXY`; YouTube/TikTok refresh direct. `COOKIE_REFRESH_IG=false` by default.

### 6.1 Instagram emergency: pause first

1. Open **Admin → 🔐 IG Auth** and turn it **off** (`IG_AUTH_ENABLED=false` in `.env`). For a hard guarantee, restart `tgbot` immediately after; the worker returns at its loop top. Optionally also set `IG_DIRECT_ENABLED=false`.
2. **Do not** retry the session, re-enable IG to “test”, delete the latch, or upload another session while the account is suspended/appealing. If Instagram shows a challenge, complete it in the official app; then let the account rest **24–72 h** on the same egress IP.
3. Treat `cache/ig_session_dead.json` as authoritative. It is keyed on the jar's `sessionid` **value** (not mtime), survives restarts, alerts once, and auto-clears only when the sessionid changes or a successful app-native mint explicitly clears it. `IG_AUTH_ENABLED=false` is the master pause; the latch is the defense-in-depth stop.

**What zero traffic means.** No `i.instagram.com`/`direct_v2` requests, no `account_info`, no `login_by_sessionid`, no MQTT socket, no Friend Media IG calls, no headless Instagram visit, and no yt-dlp Instagram handoff. Telegram Instagram links fail with an actionable message while paused; they never fall through to yt-dlp. The relay watchdog intentionally does not alert for paused/latched IG.

Expected log lines while paused or latched:

- `IG worker will NOT start` / `IG worker idle` / `IG_AUTH_ENABLED is false`.
- `session latched dead — no polling and no push connects`.
- `FriendMedia ... paused` / `IGUnavailable`.
- `CookieRefresh skip igcookies.txt` (paused or latched).
- `DirectForward/IG ... waiting for fresh igcookies.txt` — one alert per dead session, not a retry loop.

**Latch lifecycle.** Auth-classified rejection or challenge arms it; transient timeouts and plain network errors do not. A changed `sessionid` in `igcookies.txt` makes the next read clear the stale latch and allows exactly one bootstrap login (serialized by the shared bootstrap lock). `mint_ig_session.py` clears it explicitly on a successful deliberate login, even when the sessionid value did not change. Never clear the file by hand as a “retry”.

### 6.2 Fresh session procedure (app-native, one attempt)

The only supported way to create an Android app session is `tools/mint_ig_session.py`. A Chrome-exported web `sessionid` driven through the Android private API is the “browser session used by a different device” pattern and is not a supported substitute. The bot has **no password/TOTP login fallback** and **no automated re-login**.

```bash
# on czech, from the repo root, with IG_AUTH_ENABLED=false and the bot paused
venv/bin/python tools/ig_proxy_preflight.py          # no flags: tests exact .env proxy; expect CZ exit
venv/bin/python tools/mint_ig_session.py --yes       # prompts username, hidden password, 2FA if asked
```

The mint tool reuses the persisted Android device, applies identity/geo/TLS, performs **one** login attempt (no retries; a challenge or 429 aborts), writes `direct_ig_session.json` (`0600`) and live cookies to `igcookies.txt`, and clears the latch on success (even if Instagram reused the same sessionid). It prints only fingerprints. On success, turn **Admin → 🔐 IG Auth** on (writes `IG_AUTH_ENABLED=true` and auto-restarts) and verify one clean startup. Keep the first day quiet: `FRIEND_MEDIA_IG_ENABLED=false`, poll at 900–1800 s, MQTT optional. If mint fails, do not retry immediately; keep IG paused, let the account rest, and complete any challenge in the official app.

Checklist before pressing “enable”:

- `IG_AUTH_ENABLED=false` was in effect for the whole mint; no other IG worker was running.
- `ig_proxy_preflight.py` passed with the intended country; no proxy/geo change is planned.
- The account rested after any warning/checkpoint; the official app shows no pending challenge.
- `FRIEND_MEDIA_IG_ENABLED=false` and poll 900–1800 for the first day; do not run another poller or log in from a browser concurrently.

### 6.3 Identity, geo, proxy and device rules

- **One device identity:** `direct_ig_session.json` is the one persisted Android identity for DM, native link delivery, Friend Media and MQTT. Same account + fresh jar: keep it. Different account (`ds_user_id` mismatch): do not reuse it; archive/move the old file before minting so the fresh account gets its own device. Never recreate `friend_media_ig_session.json`, a second `IGClient()`, or a second MQTT client.
- **No auto-login:** a login is allowed only after the jar's `sessionid` value changes (or via the deliberate mint). mtime changes, other rotated cookies, restarts and transient timeouts are never login triggers. Auth rejection/challenge arms the latch; transient network errors do not.
- **Identity coherence:** after every `load_settings()` / `login_by_sessionid()`, `apply_identity()` re-applies geo, the Chrome-136 public UA, transport and app version. Echo headers are captured/replayed; shortcodes decode locally; challenge auto-resolution stays disabled.
- **Geo:** auto-detected from the egress IP (`ipinfo.io`, `ip-api.com` fallback, cached 7 days in `cache/ig_geo.json`); explicit `IG_DIRECT_*` values override one field each. A failed live lookup is negatively cached for 30 minutes (last good / fallback values stay in use), and detection is offloaded to the executor from the worker/refresher so its two 8 s HTTP probes never block the event loop. Do not leave US headers on a CZ connection. Keep the browser/app and bot on the same egress when possible.
- **Proxy:** one **stable** residential proxy per account, close to the account's home region; never per-request rotation. `DIRECT_FORWARD_PROXY` covers authenticated API/MQTT and the mint; `IG_CDN_DIRECT=true` sends signed CDN bytes direct. Use `ig_proxy_preflight.py` before minting; replace a dead sticky session with a new sticky session of the same country, not a different country. Sticky sessions can expire (the current provider uses ~7-day sessions).
- **What the DM proxy covers:** `DIRECT_FORWARD_PROXY` is for authenticated fetches/API/MQTT (and the IG mint), not bulk media. X tweet downloads use yt-dlp (`YTDLP_PROXY`, unset → direct); X DM attachments use a direct throwaway client; the XChat bridge runs direct; IG CDN is direct when `IG_CDN_DIRECT=true`. The cookie refresher uses the DM proxy only for the IG/X jars (X falls back direct while its breaker is open).
- **MQTT (optional):** `IG_DIRECT_MQTT_ENABLED=true` reuses the **same** authenticated client, never logs in, retries at most `IG_DIRECT_MQTT_MAX_RECONNECTS`, then falls back to the jittered poll. The old independent MQTT client is gone.
- **Backfill:** `IG_DIRECT_BACKFILL_MAX_ITEMS=150` spreads a large gap over later polls. Cursors advance only after the relay completes; process oldest→newest and stop at the first failure.

## 7. Direct-forward (Instagram, X, TikTok)

Set `DIRECT_FORWARD_CHAT_ID` to the numeric Telegram chat that receives relays; `0` disables the relay. Jobs use the shared single-worker download queue behind interactive downloads. State is `direct_forward_state.json`, written merge-only per platform; never edit it while the bot is running except through the tools below. First run primes cursors and skips backlog. Each platform runs in its own worker; the supervisor's watchdog DMs the operator once if an enabled, non-paused platform has no completed poll for 30 minutes (15-minute boot grace).

### 7.1 Instagram

- Auth/enable: `IG_AUTH_ENABLED=true` (master) and `IG_DIRECT_ENABLED=true`; upload/mint a working `igcookies.txt`; set `DIRECT_FORWARD_CHAT_ID`. Use **Pair IG** (6-digit code, 10 min; DM it from your personal account to the bot account) or a static `IG_DIRECT_FROM_USERNAME`. Self-DM (the operator's own account) is also supported and uses a separate `self_last_id`; a pair pointing at the account's own uid is ignored.
- The worker polls at `IG_DIRECT_POLL_SECONDS` (default 900, jittered), with `delay_range [2,4]`, per-thread activity watermarks and burst caps. No auto-login; rejected sessions latch. Fresh jars are picked up without restart and get one bootstrap login. MQTT is optional and same-client.
- Delivery is instagrapi-native for links and DM shares: posts, carousels, reels, stories, share previews; photos/videos are content-classified. Telegram IG links never use yt-dlp.

### 7.2 X / Twitter and XChat

- Auth/enable: `X_DIRECT_ENABLED=true` plus `xcookies.txt` (`auth_token` + `twid`); no separate session file. **Self-DM** always relays. **Link X account** issues a 6-digit code (10 min); send it from any other X account to the bot account to add that peer. Unlink is effective next poll. The worker live-reloads the jar each poll; a changed `twid` rebuilds the client and re-primes cursors/peers. X sequence ids are per conversation: self-DM uses `x.last_id`, linked peers use `x.cursors[conv]`; never collapse them.
- Tweet videos use the normal yt-dlp pipeline at highest quality; if the top format exceeds the ceiling, the format keyboard is posted instead of silently lowering quality. Photo-only tweets use the focal `tweet_detail` GraphQL fallback. DM photo/video attachments use a throwaway `httpx` client with session cookies; payloads are validated by magic bytes. Removed/deleted/suspended tweets get a notice. Three failed attempts skip a poison message and advance the cursor.
- **XChat E2EE bridge:** `XCHAT_PIN` (4 digits, set in-chat) + `X_DIRECT_ENABLED=true` + `xcookies.txt` gate the Deno sidecar. The bridge is primary whenever `cache/xchat_inbox.jsonl` or `cache/xchat_bridge_state.json` exists; legacy twikit polling is only the no-bridge fallback. It seeds `client.user` from `account.viewer()` when X's home page lacks the viewer payload, and derives v1 per-message keys (`HKDF-SHA256(conversation_key, salt="xchat-message-key", info="{sender_id}:{message_id}", 32)`) when `contents_encryption_version >= 1`.

  `tgbot-xchat-bridge.service` runs `tools/start_xchat_bridge.sh`, a resident supervisor that re-reads `.env` every ~5 s, restarts on PIN/jar/config change, and backs off 5→10→…→300 s on fast exits. The sidecar polls on a random 10 s–10 min window. Its first boot primes to newest; later boots resume from `last_seq`. Check it with:

  ```bash
  sudo systemctl status tgbot-xchat-bridge --no-pager
  sudo journalctl -u tgbot-xchat-bridge -n 80 --no-pager
  ls -l cache/xchat_bridge_state.json cache/xchat_inbox.jsonl
  ```

  Never delete the bridge state/inbox files during debugging; both are protected from cache purge and Abort. Deleting state re-primes `last_seq` and silently skips the backlog. The sidecar also restarts when the cookie jar mtime changes; that is expected.

### 7.3 TikTok

- Auth/enable: `TIKTOK_DIRECT_ENABLED=true` plus `ttcookies.txt`; no pairing. Send videos to your own TikTok **self-DM** (“Message Yourself”). The worker holds the IM WebSocket (`wss://im-ws-sg.tiktok.com/ws/v2`), sends the cmd-1001 connect frame, and consumes cmd-500 `NEW_MSG_NOTIFY` pushes. Push is exactly-once, so every connect and every `TIKTOK_DIRECT_RECONCILE_SECONDS` (900, jittered) it also reconciles the HTTP IM history from `history_watermark_us`, deduping by `server_message_id` and itemId. First run primes (15 s) and seeds the watermark; it skips history rather than dumping the thread.
- Shares relay as `https://www.tiktok.com/embed/<itemId>`; author lookup is cosmetic and must never block delivery. A failed share stays retryable for up to three strikes. For a known missing batch, use targeted replay (§9); `--since` is a window replay that can duplicate already-delivered posts.
- **Photo mode:** yt-dlp sees only the soundtrack. `utils/downloader/tiktok_photo.py` fetches the embed hydration JSON, downloads slides + soundtrack + cover, and `deliver_tiktok_photo` sends the album then audio. Since Nov 2026 TikTok serves a JS shell with empty hydration (`[TikTokPhoto] ... hydration JSON not found`, INFO); the normal yt-dlp fallback then delivers audio only for true photo posts. A photo post that delivers nothing is not marked relayed. Videos and shortlinks still relay normally.

### 7.4 State, reset and pairing rules

- `direct_forward_state.json` is shared by all three workers and saved merge-only per platform. Do not edit it by hand while the bot is running; `tiktok_replay.py` uses `cache/tiktok_replay_request.json` as its IPC channel, and `recover_x_gap.py` must run with the bot stopped.
- Deleting the whole state file clears every platform's cursor and pairing and re-primes all relays (backlog is skipped). Prefer **Unpair IG** / **Unlink all X** / targeted tools. Back it up first; never reset state merely to “make messages appear”.
- Changing an account (for example a new X `twid` or a different IG `ds_user_id`) must not reuse the old identity/cursors. X rebuilds and re-primes when `twid` changes; IG gets a fresh device when `ds_user_id` differs. For an intentional clean switch, archive the old state and device file first.
- Pairing/link codes are one-time, six digits, valid 10 minutes, and are consumed only from the expected account. Self-DM is always allowed for X/TikTok; for IG, self-DM uses `self_last_id`, separate from the paired thread's `last_id`.
- Watchdog alerts are one per silent streak and only for enabled, non-paused platforms. IG pause/latch is exempt; TikTok and X should complete a poll within 30 minutes or they alert.

### 7.5 Direct-forward failure signatures

| Signature | Meaning / action |
|---|---|
| `DirectForward/IG ... waiting for fresh igcookies.txt`; one alert | Expected hard stop. Do not retry or flip IG Auth on; follow §6.2. A repeated retry storm is a regression. |
| `IG_AUTH_ENABLED is false — IG worker idle` / `Instagram relay is enabled but ... false` | Intentional pause. Upload/mint a fresh session first, then enable IG Auth. |
| `IG` `403 login_required` / `Exceeded 30 redirects` / challenge | Session rejected; latch should arm. Zero IG traffic until fresh session. Never reuse the dead session. |
| X `proxy marked DOWN` / `410 Gone` / `ReadTimeout` | Dead sticky proxy. X breaker logs one warning and relays direct, re-probing every 30 min. Replace/renew `DIRECT_FORWARD_PROXY`; test with `ig_proxy_preflight.py`; never rotate per request. |
| X `Couldn't get KEY_BYTE indices` / `ClientTransaction ... key` / `OnDemandFileUrlResolutionError` / `Failed to initialize CycleTLS` | X frontend/twikit transaction or bridge transport change; verify `/i/jf` host patch and `x-client-transaction-id`/`emusks` versions. |
| XChat `failed to extract logged-in user` / `xchat.recover: log in first` | Viewer-id fallback or emusks floor regressed; check `xchat_bridge.mjs` viewer fallback and `package.json` (`emusks ^2.3.27`). |
| XChat cursor stalls with no errors; `decryptFail` / `would_emit 0` | XChat contents-encryption v1; verify per-message HKDF path and bridge version. |
| X `CookieConflict ... __cf_bm` | Shared httpx jar polluted; worker rebuilds from disk and retries once. Verify throwaway client for `_x_fetch_auth_bytes`. |
| `No video could be found in this tweet` | Photo-only, deleted or media-403 tweet; native fallback/removed notice; after 3 strikes it is skipped. Do not confuse with a relay outage. |
| TikTok WS `3003 ... ping timeout` | Transient; reconnect and history reconcile. Cursors only advance after relay. |
| TikTok shares not arriving / stale | Check `TIKTOK_DIRECT_ENABLED`, jar `sessionid`, `WS connected + cmd-1001`, `history_watermark_us`, and `relayed_item_ids`; run `tiktok_replay.py` to inspect/replay. |
| `[TikTokPhoto] ... hydration JSON not found` | Known TikTok JS-shell change; INFO, not a crash. Videos relay; true photo posts degrade to audio-only. |

## 8. VPS recovery, security, dependencies and backups

### 8.1 Health check

```bash
ssh czech
cd /home/dev/opencode/tgbot
date -u; uptime; df -h /; free -h
systemctl is-active tgbot tgbot-monitor tgbot-xchat-bridge
systemctl show tgbot -p MainPID -p NRestarts
grep -nE '\| (ERROR|CRITICAL)' logs/bot.log | tail -20
grep -n 'Traceback' logs/bot.log | tail -5
PORT=$(grep -E '^YTDLP_POT_PORT=' .env | tail -1 | cut -d= -f2- | tr -d "'\""); PORT=${PORT:-4416}
ss -ltnp | grep -E ":${PORT}\b|:8080\b"
```

Also check `cache/ig_session_dead.json` presence, `direct_forward_state.json` growth, cookie mtimes, and `journalctl -u tgbot-xchat-bridge -n 50 --no-pager`. The provider port is deployment-specific: read `YTDLP_POT_PORT`; do not copy a port from old notes. On czech the provider must listen only on `127.0.0.1`; port 8080 is the public stream server. The XChat CycleTLS helper uses `XCHAT_CYCLETLS_PORT` (default 19220) and may listen on `0.0.0.0`; restrict that helper port at the host firewall rather than exposing it.

Benign/expected: `MESSAGE_NOT_MODIFIED`, Telegram `FloodWait`/`SaveBigFilePart` pacing, transient Pyrogram connect/reset timeouts, IG paused/latch lines, X proxy-breaker warning, cookie-refresher guards, a single X 3-strike skip. Real: new `Traceback`, repeated retry storms, repeated 403/429, queue wedged, startup crash loop. A CPU ≥80% warning while an agent runs on this small box is often the agent itself; check the monitor's top-process list.

### 8.2 Disk, queue and logs

`Abort Operations` clears pending jobs (not the active job), pauses relays/archives ~30 s, and purges `cache/` except `PROTECTED_CACHE_FILES` (`xchat_bridge_state.json`, `xchat_inbox.jsonl`, `friend_media_state.json`, `ig_session_dead.json`, `ig_geo.json`). **Never** `rm -rf cache/*`: deleting XChat state makes the bridge re-prime and skip the backlog. The hourly cleaner removes files older than 2 h, skipping the same protected set. The disk guard refuses new downloads above 95% used or when free space is less than the estimated peak (2× final size + 500 MB); `MAX_QUEUE_DEPTH=20`. For a full disk, abort, inspect `du -sh cache/* logs/*`, and remove only clearly disposable cache; do not delete state or cookies.

### 8.3 Security checks

```bash
git ls-files | grep -E '\.(env|session)$|cookies/'   # must print nothing
stat -c '%a %n' .env direct_ig_session.json cookies/youtube/ytcookies.txt cookies/instagram/igcookies.txt
ss -ltnp | grep -E ":${PORT}\b|:8080\b|:19220\b"
```

- PO provider must bind **127.0.0.1 only**; a `0.0.0.0` listener is a security regression.
- SSRF guard applies to direct files and every route: only `http(s)` links; non-global IPs (loopback/private/link-local/CGNAT/etc.) refused; redirects are validated hop by hop. Probe from the bot with `http://127.0.0.1:${PORT}/`, `http://169.254.169.254/latest/meta-data/`, and `file:///etc/passwd` — expect refusal/plain text.
- Stream URLs are unauthenticated bearer links by design: 128-bit random token, 24 h expiry, in-memory (a restart invalidates them), filename-checked. Treat them as secrets and do not post them publicly.
- Telegram gate: creator-only admin callbacks; non-creators cannot reach admin state. `.env` should be `0600`, `direct_ig_session.json` `0600`, primary cookie jars `0444`; cookie history snapshots are full secrets.
- The XChat CycleTLS helper (19220) is a local transport helper, not an auth boundary; restrict it. Keep the private log channel private.

### 8.4 Dependency policy

Auto-updates:

- **yt-dlp nightly every 6 h**: `pip install -U --pre "yt-dlp[default,curl-cffi]" "curl_cffi==0.16.3" "curl-adapter==1.2.3"`.
- **kurigram daily**: `pip install -U kurigram`; new code applies on the next restart.

Pins and floors:

- `requirements.txt`: `kurigram>=2.2.28`, `instagrapi==3.2.26`, `curl_cffi==0.16.3`, `curl-adapter==1.2.3`, `bgutil-ytdlp-pot-provider>=2.0.2`, `playwright>=1.66.0`.
- `package.json`: `emusks ^2.3.27`, `x-client-transaction-id ^0.3.2`; provider ref `2.0.2`.
- Never drop yt-dlp's `[default,curl-cffi]` extras, never pin a single YouTube client, and do not bump `curl_cffi` past `0.16.3` while `curl-adapter 1.2.3` caps it below 0.17.

`install.sh`/`npm install` reconcile the provider tag and npm deps. Rollback with a previous commit and `pip install -r`/`pip freeze` snapshot; `/tmp` snapshots are ephemeral.

Upgrade checklist:

1. Record the current commit and `venv/bin/pip freeze > /tmp/pip-freeze-$(date +%F).txt`; keep the previous `requirements.txt`/`package.json`.
2. Read the upstream changes and check the lockstep constraints: `curl-adapter 1.2.3` caps `curl_cffi<0.17`; instagrapi 3.x needs `>=0.15`; yt-dlp needs `[default,curl-cffi]`; XChat needs emusks and the transaction-id package.
3. Apply on the VPS with the bot idle, then run `venv/bin/pip check`, `venv/bin/python -m compileall -q modules utils tools main.py config.py`, and the standalone tests (`for f in tests/test_*.py; do venv/bin/python "$f" || break; done`).
4. Restart and verify startup; smoke YouTube video + audio, TikTok, X self-DM/bridge, and the PO provider on loopback. If a platform regressed, roll back the package and code, not just the UI.
5. Keep `requirements.txt` floors current after a verified upgrade; do not exact-pin kurigram. Revisit `curl_cffi` only when `curl-adapter` supports 0.17; re-test TikTok on every bump.

### 8.5 Backup and restore

No automated full backup exists. With the bot stopped (or at least the queue idle), back up:

- Config/auth: `.env`, `database.json`, `direct_ig_session.json`, and optionally `telethon_session.txt`.
- Cookies: `cookies/` including `meta.json`, `history.jsonl`, `history_snapshots/`, per-site jars, `.backup`/`.autobak`.
- Relay state: `direct_forward_state.json`, `cache/friend_media_state.json`, `cache/ig_geo.json`, `cache/ig_session_dead.json`, `cache/xchat_bridge_state.json`, `cache/xchat_inbox.jsonl`.

Store the archive `0600` outside the repo (e.g. `/home/dev/` with restricted perms), never in git or chat. Restore the same set while stopped, reapply modes (`chmod 600 .env direct_ig_session.json`, `0444` primary jars), then start and verify. Code rollback is a revert/reset to a known-good commit plus restart. Existing per-jar backups: `cookies/youtube/ytcookies.backup` and `<jar>.backup`; every Replace also writes `<jar>.autobak`; history snapshots are under `cookies/history_snapshots/` (40/jar).

Suggested procedure:

1. Stop `tgbot` (and optionally the bridge) so state/cookies are quiescent; do not interrupt an upload.
2. Create a restricted archive of the files above outside the repo; never include `venv/`, `node_modules/`, `bgutil-provider/`, or logs unless needed for forensics.
3. Verify the archive with `tar -tzf` and store its hash separately; keep at least one copy off the VPS.
4. Restore only with the same account/device mapping; mismatched `direct_ig_session.json` or `database.json` can corrupt pairing/identity.
5. Start `tgbot` and the bridge, then run the health check and one small test flow.

The admin **Save Backup** button (currently exposed on YouTube's jar) is a convenience for one jar, not a full backup. Per-jar backups are `ytcookies.backup` (YouTube) and `<jar>.backup` for other jars; automatic `.autobak` files are written before each Replace. Do not use a backup from one platform/account for another.

## 9. Tool scripts

Run from the repo root on the VPS with `venv/bin/python` (or `bash` for shell tools). They read `.env` and the git-ignored state files; never paste their secret-bearing output.

| Tool | Use / key flags | Cautions |
|---|---|---|
| `tools/telethon_login.py` | One-time interactive login for the operator's user account; writes `telethon_session.txt`. | User session, not the bot token; keep the file `0600`, never commit. |
| `tools/telethon_bot.py "text" [--press ...] [--watch 20]` | Quick probe: send one message/link, optionally press one button, print replies. | Prints replies; clean up test messages. |
| `tools/telethon_drive.py` | Workhorse: `--url` or `--message`; repeatable `--press` chain (label/callback substring, `*` wildcard); `--pick v\|a`; `--size-min-mb`/`--size-max-mb`; `--timeout`. Handles new messages and edits. Example: `--message console --press admin_cookies_menu --press admin_main --timeout 90`. | Keep `--timeout` below the shell timeout. Verify in `logs/bot.log`; delivery can land after the driver exits. |
| `tools/recover_x_gap.py` | Rewind one X peer cursor: `--conv uid:peer --resume <last-delivered-seq> [--drop-from <seq>] [--dry-run]`. Writes timestamped `.pre-recover.<stamp>` backups. | Stop bot (and ideally bridge) first; bridge cursor is separate; restart after. Only for a known dropped range. |
| `tools/tiktok_replay.py` | Read-only listing (`--pages N`); safe targeted replay `--ids id1,id2 [--dry-run]`; window replay `--since YYYY-MM-DD [--dry-run]`. Writes `cache/tiktok_replay_request.json`. | `--since` rewinds watermark/clears dedupe and can duplicate; always dry-run. Worker applies request on next history pass/restart. |
| `tools/mint_ig_session.py` | App-native IG session: `--yes` (still prompts hidden password), optional `--proxy`, `--username`. | Requires IG paused; one attempt only; wait 24–72 h after warning; never run concurrently with IG worker. |
| `tools/normalize_cookie_jar.py` | Deduplicate/allowlist repair: `ig`, `tt`, `x`, `yt` preset, `--all`, or `--path <jar> --domains a.com,b.com`. | Apply to a copy first; use after corruption/shrinkage; preserves allowlisted domains only. |
| `tools/check_browser_cookies.py <export.txt>` | Offline IG export validator: requires `sessionid`, `ds_user_id`, `csrftoken`, `mid`, `rur`; rejects the latched sessionid; warns on account/device mismatch. Exit 0/1/2. | Legacy/forensics only; it does not make a web export app-native. Use `mint_ig_session.py` for the supported path. |
| `tools/ig_proxy_preflight.py` | Tiny IG proxy check: default tests exact `.env` proxy; `--api-token` (or `IPROYAL_API_TOKEN`) shows balance; rebuild flags `--session/--country/--city/--scheme/--port/--host/--lifetime`; `--no-check`. Expects CZ exit. | Rebuild mode prints the full proxy URL (secret) — never paste it into chat/docs. Default mode spends one tiny probe. |
| `tools/cookie_watch.sh` | Optional inotify tamper monitor; watches repo root + `cookies/` and logs `logs/cookie_watch.log`; czech runs it as manually installed `cookie-watch.service`. | Not created by `install.sh`; hardcoded for `/home/dev/opencode/tgbot`; log contains process names and hashes, not cookie values. |

`tools/start_xchat_bridge.sh` is the resident systemd wrapper; do not run it by hand or start a second copy. `telethon_drive.py`/`telethon_bot.py` use the bot username hardcoded in the tool and `telethon_session.txt`; keep them out of docs/chat. Clean up test messages and stale keyboards, leaving delivered media.

## 10. Troubleshooting quick reference

| Symptom | Check / fix |
|---|---|
| YouTube keyboard has no audio, only 360p, or “storyboard-only” | `YTDLP_POT_PLAYER_CLIENT` must be empty. If set to `mweb`/`web`/etc., unset it and restart. Check PO provider via Admin → PO Token (Test/Diagnosis/Start); YouTube is cookies + PO, no fallback. Storyboard-only after fixing the client points at cookies — replace the YouTube jar and re-test. |
| YouTube PO provider down / port wrong | `ss -ltnp \| grep ":${YTDLP_POT_PORT}"` must show `127.0.0.1` only; Admin → PO Token → Test Stack/Diagnosis/Start. Check Deno, `bgutil-provider/server/src/main.ts`, `YTDLP_POT_PROVIDER_REF`. Stop pauses the provider; YouTube fails until resumed. |
| Cookie jar stale/auth failure warning | Admin → Cookies → jar status; replace via `.txt` document; inspect History for death/first-write correlation. Do not reuse a dead session; for IG follow §6.2. Never headless-refresh IG. |
| `OSError [Errno 36] File name too long` | Regression in filename byte budget. Every untrusted name must pass `utils/filenames.sanitize_filename`; check the caller/outtmpl, run `tests/test_filenames.py`. Clear only disposable cache. |
| `PHOTO_EXT_INVALID` / wrong media type | Content classification regressed; `classify_media_file`/`ensure_photo_path` must use magic bytes, not the old 320×320 sentinel. TikTok photo soundtrack is audio, not a photo. |
| Disk full / queue not draining | Abort Operations (clears pending, not active), inspect `df -h` and `du -sh cache/* logs/*`; preserve protected state. Restart only after queue is idle. A wedged `_active` is a bug; check `tests/test_queue_manager.py`. |
| `NameError` / new traceback / startup crash loop | Real bug. Capture file:line from `logs/bot.log`/journal, fix, syntax gate, run standalone tests, deploy, restart, re-drive the same flow. A startup banner repeating every few seconds means it never reached polling. |
| `MESSAGE_NOT_MODIFIED`, FloodWait, transient socket/timeout | Benign/expected; no action unless repeated or paired with real failures. Re-tapping an admin menu is harmless. |
| XChat bridge CPU/journal spam | Fast-exit backoff should prevent hot loops. Check journal for the actual fatal line; ensure `emusks ^2.3.27`, viewer fallback, v1 key path. Never delete bridge state to “reset”. |
| Stream link 404/410 | Tokens are in-memory and expire after 24 h; restart invalidates them. Forward the file again. |
| Backup restore breaks cookies/device | Restore while stopped; preserve perms; do not mix accounts/devices; verify `direct_ig_session.json` belongs to the same `ds_user_id`. |

## 11. Secret hygiene and change discipline

- Never print, echo, paste, commit, or log `.env`, `BOT_TOKEN`, `API_HASH`, `API_ID` pairs, `PREMIUM_STRING_SESSION`, `XCHAT_PIN`, `telethon_session.txt`, `direct_ig_session.json`, cookie values, cookie history snapshots, `DIRECT_FORWARD_PROXY` with credentials, or `database.json`. Reference **environment variable names** only; inspect presence/length/fingerprint, not values.
- Prefer tools that read `.env` themselves (`ig_proxy_preflight.py`, `mint_ig_session.py`). Do not pass a proxy URL in argv, enable shell `set -x`, or `cat .env` in a shared session. `git ls-files | grep -E '\.(env|session)$|cookies/'` must stay empty; `.gitignore` covers `.env`, `*.session`, cookies/history, state, logs and cache.
- `.env` and device/session files: `0600`; primary jars `0444`; backups/snapshots: restricted, outside git. Treat `cookies/history_snapshots/` as full secrets even though `history.jsonl` stores fingerprints.
- Update the matching canonical doc in the same commit as a behavior change. Do not create new per-session reports, handoff notes, memory snapshots or progress logs. Keep `AGENTS.md` invariants, `ARCHITECTURE.md`, `HISTORY.md` and this runbook consistent.
