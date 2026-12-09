# 2026-12-09 — 15-day health audit + YouTube audio fix + XChat bridge recovery

Operator request: YouTube links showed no 🎵 audio options; audit the last 15
days of logs and the whole bot (sub-services, side services, dependencies,
upgrades).

Window: `logs/bot.log` covers **2026-11-18 08:01 → 2026-12-09 14:25** (the
5 MB rotation), so the full 15 days were scanned. 578 WARNING/ERROR lines in
35 normalised groups; 9 tracebacks (all one X media-fetch incident).

## 1. YouTube lost its audio column (primary bug)

`YTDLP_POT_PLAYER_CLIENT=mweb` pinned a single player client. YouTube now
answers an isolated client with **storyboard-only** formats, so `audios == []`
and often `videos == [18]`. Full bisect and fix in
`docs/memory/tgbot-2026-12-09-youtube-audio-formats.md`.

Verified after the fix (live VPS):

```
VIDEOS: 2160p, 1440p, 1080p, 720p, 480p
AUDIOS: 129k (140), 128k (251), 61k (250), 48k (139), 46k (249)
download_media audio 140 -> 3.45 MB m4a OK
download_media video 232 + 140 -> 30.0 MB mp4 OK
```

## 2. XChat bridge was in a 5-second crash loop (side service)

`tgbot-xchat-bridge.service` (the Deno/emusks E2EE sidecar) had been exiting
every ~5 s: `[emusks] failed to extract initial state from response` →
`xchat.recover: log in first`. The wrapper supervisor restarted it every 5 s,
which burned **1h25m CPU in 8h** and flooded the journal (the relay itself kept
working through twikit, so the failure was easy to miss).

Root cause: X rolled the Rolldown frontend out to `/` (the same change that
broke twikit, 2026-11-23). emusks 2.3.15 only parsed `window.__INITIAL_STATE__`;
2.3.25 adds a `kind:"Result.Ok"` viewer fallback.

Fix:
- `emusks` **2.3.15 → 2.3.25** (`package.json`), installed on the VPS.
- `tools/start_xchat_bridge.sh` now backs off on fast exits
  (5→10→…→300 s, reset after a 30 s healthy run) instead of hot-looping.
- Live verification: `logged in as @therabenschwarz (…)` + `XChat identity
  recovered` + `watching self-DM + other direct conversations`; the bridge
  replayed the 213 messages missed while it was down (at-least-once by design).

## 3. Cookie refresher was blind behind the dead proxy

`DIRECT_FORWARD_PROXY` returns **410 Gone** (provider-side dead; the X breaker
has been relaying direct since 2026-11-22). The refresher sent ALL four site
visits through it, so every YouTube/TikTok/X visit died after the 45 s goto
timeout (18+18+11 failures in the window) and those jars silently stopped
rotating.

Fix: `utils/cookie_refresher.py::_proxy_for_jar` — only the IP-bound DM jars
(`igcookies.txt`, `xcookies.txt`) use the proxy; YouTube/TikTok refresh direct
because their real download traffic is direct; X refreshes direct while its
breaker is open. Test: `tests/test_cookie_refresher_proxy.py`.

Operator action still required: renew/replace `DIRECT_FORWARD_PROXY`.

## 4. Dependency audit (2026-12-09)

| Package | Installed | Latest | Action |
|---|---|---|---|
| yt-dlp (nightly) | 2026.12.08.232658 | same | up to date (auto loop) |
| kurigram (pyrogram ns) | 2.2.28 | 2.2.28 | up to date |
| instagrapi | 3.2.9 | 3.2.26 | **upgraded to 3.2.26** |
| curl_cffi | 0.16.3 | 0.17.1 | held: `curl-adapter 1.2.3` caps `<0.17` (AGENTS #5) |
| curl-adapter | 1.2.3 | 1.2.3 | latest |
| twikit | 2.3.3 | 2.3.3 | latest (unmaintained upstream) |
| emusks | 2.3.15 | 2.3.25 | **upgraded to 2.3.25** |
| playwright | 1.65.0 | 1.65.3 | patch available; deferred (no functional need) |
| fastapi / uvicorn | 0.162.2 / 0.54.0 | 0.166.0 / 0.56.0 | deferred (pure-python patch drift) |
| websockets | 17.4 | 17.4 | latest |
| Pillow | 13.0.0 | 13.0.0 | latest |
| Telethon | 1.45.0 | 1.46.0 | not used by the bot runtime |

instagrapi 3.2.26 re-verified against `utils/ig_anti_detect.py`: all patch
points matched (`_configure_private_session_retry`, `base_headers`,
`get_settings`, challenge guard, curl transport), geo CZ / cs_CZ / Prague,
private UA 449, `pip check` clean. IG stays paused/latched, so no live login
was attempted.

## 5. X bridge cursor was only saved at batch end (found during the replay)

The 213-message XChat replay exposed a second bug: `_twitter_worker` advanced
the cursor in memory per relayed line but wrote `direct_forward_state.json`
only **after the whole batch**. A restart mid-batch (a deploy, a crash) re-ran
every line already sent — observed live: five duplicate relays after the
2026-12-09 restart. Fixed: save after each completed relay (and after a
3-strike skip), so a restart resumes from the last delivered message.

## 6. Log audit — everything else is known/benign

- `SaveBigFilePart` FloodWait ×416 — Telegram pacing, normal.
- Pyrogram connect timeouts ×44 — transient network, self-recovered.
- X proxy breaker warnings ×27 — by design while the proxy is dead.
- X “No video could be found” / removed / suspended tweets — photo-only or
  deleted posts, native fallback worked.
- TikTok WS 3003 ping timeouts ×2, backlog fetch ×1 — reconnected, cursor-safe.
- One queue task failed ×3 (X video 403) — 3-strike cap skipped it.
- IG links + Friend Media IG skips — IG is paused (`IG_AUTH_ENABLED=false`) +
  session latch, awaiting a fresh jar; by design.
- 9 tracebacks = the single X 403 media-fetch incident above.
- No new YouTube extraction errors besides the Dec 5 bad URL
  (`youtube.com/YAaOrB9wCMk` without `/watch?v=`, user error; the correct link
  worked).

## 7. Runtime status at audit time (2026-12-09 ~14:30 UTC)
- `tgbot`, `tgbot-monitor`, `tgbot-xchat-bridge`, `cookie-watch` all active;
  monitor reporting every 16 min (98,000+ samples), 28.8 MB RSS.
- Uptime 18 days; load 1.09; RAM 1.16/3.9 GB; disk 22% (21G/96G).
- PO provider on **127.0.0.1:4417** (loopback only), FastAPI on :8080.
- yt-dlp nightly + kurigram auto-updaters ran clean.
- Timers: certbot, logrotate, sysstat, apt-daily all healthy.
- State files present (database.json, direct_forward_state.json,
  friend_media_state.json, ig_session_dead.json, ig_geo.json).

## Rollback

- instagrapi: `venv/bin/pip install instagrapi==3.2.9`; emusks:
  `npm install emusks@2.3.15`.
- Full freeze snapshot: `/tmp/opencode/pip-freeze-2026-12-09.txt`.
- Code: `git revert` the audit commit; restart via
  `kill -TERM $(systemctl show tgbot --property=MainPID --value)`.
