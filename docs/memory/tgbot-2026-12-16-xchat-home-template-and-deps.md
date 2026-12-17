# 2026-12-16 — XChat home-page template fix + dependency refresh + audit

Operator request: absorb the OpenCode skills into DeepSeek Harness, check the
Czech VPS bot status/logs, investigate X/TikTok direct-forward site-template
breakage and the YouTube "few formats" report (e.g.
`https://youtu.be/80cDOn-XrMo`), and update tgbot + dependencies to latest.

## OpenCode → DeepSeek Harness absorption

- Global OpenCode skills copied (not moved) into `~/.agents/skills/`
  (`kommunikation`, `symbolic-mathematics`; `xray`, `xray-cdn`,
  `windows-environment` were already identical there).
- Project `.opencode/skills` copied into `~/.agents/skills/` as
  `tgbot-telethon-loop`, `remote-vps-ssh`, `web-research` (frontmatter added
  for the flat Markdown files; `web-research` notes the DSH
  `web_search`/`web_fetch` tools). Originals in `~/.config/opencode/skills/`
  and `.opencode/skills/` were left untouched and hash-verified identical.
- `~/.dsh/AGENTS.md` gained the absorbed-context and tgbot/czech pointers.

## VPS snapshot (2026-12-16 13:03–13:24 UTC)

- Host `czech` (`ubuntu`, 38.45.80.233), repo `/home/dev/opencode/tgbot`
  at `67aa72a` → `e7dc99d`; all four units (`tgbot`, `tgbot-monitor`,
  `tgbot-xchat-bridge`, `cookie-watch`) active; disk 22% (74.5 GB free);
  mem ~1.4/3.9 GB; `tgbot` NRestarts 0 before and after our restart.
- Ports: PO provider Deno on **127.0.0.1:4417 only** (v2.0.2, upstream
  already loopback); FastAPI streaming on `0.0.0.0:8080`; no traceback or
  new error since the final restart.

## 1. XChat bridge crash-loop (the active breakage)

**Symptom** — `tgbot-xchat-bridge.service` started failing at **09:16 UTC**
(supervisor backed off 5→…→300 s): every start logged

```
[emusks] failed to extract the logged-in user from the home page
[xchat_bridge] fatal: Error: xchat.recover: log in first
    at Emusks.recover (.../emusks/src/helpers/xchat.js:328:22)
```

**Root cause** — X rolled out a new server-rendered home page. A live probe
with the real cookies returned 138,418 bytes titled `Home / X` with **zero**
occurrences of `window.__INITIAL_STATE__` or `kind:"Result.Ok"`; the viewer
is now in a different payload (`viewerId":"1743868576920928256"`,
`viewerScreenName":"therabenschwarz"`). emusks 2.3.25's `login()` leaves
`client.user` unset; `xchat.recover(PIN)` requires `this.user.id` — the
identity/keys themselves are fine (GraphQL `account.viewer()` returned the
viewer). emusks 2.3.27's parser still lacks the new template (only
optional `cycleTLS=false` fetch-mode/other changes), so only bumping emusks
would **not** have fixed it.

**Fix**

- `xchat_bridge.mjs`: after `account.viewer()`, if `client.user?.id` is
  missing, seed `client.user = me` before `client.xchat.recover(PIN)` (log
  `home-page viewer not parsed — seeded client.user from account.viewer()`).
- `package.json`: emusks floor `^2.3.25` → `^2.3.27` (latest; `npm install`
  on VPS changed 2.3.25 → 2.3.27, `x-client-transaction-id` stays 0.3.3).
- `tests/test_xchat_bridge_identity.py`: offline ordering + fallback + floor
  guard (3/3).
- Deployed: bridge restarted, logged `logged in as @therabenschwarz
  (1743868576920928256); XChat identity recovered.` and emitted **78**
  queued messages from the linked peer conversation
  `1743868576920928256:2095053127040876548`.
- Bot relayed the backlog live: cursor advanced to `2132932920629166080`
  (matches `cache/xchat_bridge_state.json` conv cursor), `fail_counts {}`,
  78 lines drained by 13:22:09 UTC. Photo-only/removed/suspended cases
  followed the existing native-fallback/removed-notice paths.
- Bridge's cookie-jar mtime watcher restarted the sidecar at 13:16:51 and
  13:17:01 (cookie rotation), resumed cleanly with the fallback.

## 2. YouTube "not many options"

The operator's `https://youtu.be/80cDOn-XrMo` was logged twice:

- **2026-12-05 19:37:54 UTC** (`logs/bot.log.1`): only `🎥 360p (3M)` + `—`
  audio + Cancel — the pinned `YTDLP_POT_PLAYER_CLIENT=mweb` symptom. Fixed
  in `463009c` (2026-12-09, see
  `tgbot-2026-12-09-youtube-audio-formats.md`); the current tree has the
  fix and `YTDLP_POT_PLAYER_CLIENT` empty.
- **2026-12-16 13:01 UTC** (`logs/bot.log`): the later working keyboard had
  5 video + 4 audio options. Post-upgrade live probe with the shipped
  `extract_formats()` path:

```
YouTube 80cDOn-XrMo: 5 videos ['1080p','720p','480p','360p','240p'],
                     4 audios ['129k','125k','63k','48k'], best_audio 140
YouTube dQw4w9WgXcQ : 5 videos ['2160p','1440p','1080p','720p','480p'],
                     5 audios [...], best_audio 140
```

No YouTube code change was needed. yt-dlp `2026.12.14.235905.dev0` is the
newest nightly (GitHub `yt-dlp-nightly-builds` latest release
`2026.12.14.235905`); the in-bot updater confirmed both yt-dlp and kurigram
are up to date at 13:23 UTC.

## 3. TikTok direct forwarder

No breakage found. `WS connected + cmd-1001 sent` since the Dec 13 restart
and again after the 13:22 restart; last share relayed 2026-12-15 07:35 UTC
(`tiktok.com/embed/7709132866218642695`, video). Live probe today:
`2 videos ['1280p','1024p'] + 1 audio` for both the last relayed embed and
`@scout2015/video/6718335390845095173`. The `[TikTokPhoto] hydration JSON not
found (TikTok serves a JS shell now)` log is the known 2026-11-23 INFO-level
site change (videos relay via yt-dlp; photo-mode posts degrade to audio) —
no new rework required.

## 4. Dependency refresh (live VPS venv)

Rollback snapshot: `/tmp/opencode/pip-freeze-2026-12-16-before.txt` and
`/tmp/opencode/requirements-2026-12-16-before.txt`.

| Package | Before | After |
|---|---|---|
| emusks (npm) | 2.3.25 | **2.3.27** (latest) |
| fastapi | 0.162.2 | **0.168.1** |
| uvicorn | 0.54.0 | **0.58.0** |
| pydantic | 2.14.3 | **2.14.4** (within `<2.15`) |
| httpx | 0.28.1 | **0.29.0** (X poll still HTTP 200) |
| playwright | 1.65.0 | **1.66.0** + Chromium 160.0.8195.19 headless shell |
| Telethon | 1.45.0 | **1.46.0** |
| lxml / protobuf / certifi / urllib3 / idna / webvtt-py / PyOTP / ruff / pip / etc. | — | current patches |
| kurigram / instagrapi / twikit / curl-adapter / bgutil-provider / yt-dlp / Pillow / websockets / aiohttp / starlette / Deno | current | no newer release |
| curl_cffi | 0.16.3 | **held** at 0.16.3 (0.17.1 is newest stable, but `curl-adapter==1.2.3` caps `<0.17`) |

Deliberately not bumped: `pycurl`/`pycparser` (ABI/native transitives per
2026-11-10 upgrade doc) and `magic-filter` (1.0.12 → 2.0.0 major; core
kurigram filter dependency, verify upstream first).

`requirements.txt` floors refreshed: `kurigram>=2.2.28`,
`fastapi>=0.168.1`, `uvicorn>=0.58.0`, `pydantic>=2.14.4,<2.15`,
`playwright>=1.66.0`; curl_cffi hold comment updated.

## Verification

- VPS offline suite: **21/21 test files pass** (including new
  `test_xchat_bridge_identity.py`), `import main` OK, `pip check` clean,
  Playwright headless launch `pw-ok` at Chromium 160.0.8195.19.
- `tgbot` restarted 13:22:25 UTC via `systemctl restart`: active, MainPID
  1984330, NRestarts 0; 6 HandlerTasks; POT healthy on 127.0.0.1:4417;
  X worker poll `GET .../dm/conversation/... 200 OK`; TikTok WS connected;
  zero WARNING/ERROR/CRITICAL lines since restart (at 13:24 UTC).
- Commits: `e7dc99d` (bridge fallback + emusks floor + test), plus the
  dependency/docs commit.

## Operator actions still open

1. ~~`DIRECT_FORWARD_PROXY` remains dead (proxy `410 Gone`/ReadTimeout).~~
   **Resolved 2026-12-17:** rotated to a fresh IPRoyal sticky session built
   from the current `PROXYUSER`/`PROXYPASS`; see
   `tgbot-2026-12-17-xchat-message-keys-and-proxy.md`. (A new XChat
   contents-encryption v1 breakage found the same day is fixed there too.)
2. Instagram stays paused/latched (`IG_AUTH_ENABLED=false`,
   `cache/ig_session_dead.json`); `igcookies.txt` was last warm 33 days ago.
   Upload a fresh app-native session jar (see `tools/mint_ig_session.py`)
   and re-enable via Admin → 🔐 IG Auth when ready.
