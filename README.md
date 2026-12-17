# tgbot — Telegram media downloader, streamer & DM relay

A private, single-operator Telegram bot built on **kurigram** (the maintained
drop-in fork of pyrogram; still `import pyrogram`). Paste a link and the bot
extracts it with yt-dlp (or instagrapi for Instagram), lets you choose a format,
downloads, splits as needed for Telegram's 2 GB bot / 4 GB Premium ceilings,
and uploads it back. It also runs a zero-disk HTTP stream bridge, an inline
admin console, subscriptions, a friend-media archiver, and a three-platform
DM relay (Instagram / X / TikTok → Telegram).

**Telegram only.** Bale.ai and the Admin/Subscription WebApp were removed in
2026; do not re-add them without an explicit request. See
[docs/HISTORY.md](docs/HISTORY.md) for what existed and why it was removed.

## Canonical documentation

Only these files are maintained. If you change behaviour, change the matching
doc in the same commit; do not create per-session reports, handoff notes or
memory snapshots again.

| Document | Read it for |
|---|---|
| **README.md** (this file) | overview, quick start, command map |
| **[AGENTS.md](AGENTS.md)** | contributor/agent invariants, file map, testing rules |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | how the pieces work and why (pipelines, relays, cookies, invariants) |
| **[docs/OPERATIONS.md](docs/OPERATIONS.md)** | provisioning, config, admin console, emergency and recovery runbooks |
| **[docs/HISTORY.md](docs/HISTORY.md)** | dated incident/decision ledger and durable lessons |

`apiDocuments/telegramAPI.md` is a raw upstream API dump. `learn/README.md` is
a pointer to the retired beginner Python course (written before the module
split; its lessons were removed on 2026-12-17). Prefer the canonical docs for
current behaviour.

## What it does

- **Any yt-dlp site** — extracts the current extractor set (1,700+ non-generic
  sites); unsupported HTTP(S) URLs fall through to the direct-file path.
- **YouTube** — cookies **+ local PO-token provider** (no cookies-only
  fallback for YouTube). Newest stable kurigram is auto-upgraded; yt-dlp
  tracks nightly with the required extras.
- **Instagram** — instagrapi-only native delivery (posts, carousels, stories,
  reels; highest rendition). Instagram links are *never* handed to yt-dlp.
- **TikTok** — videos, shortlinks and photo-mode slideshows + soundtrack.
- **Other yt-dlp features** — playlists with tier keyboards, audio extraction,
  subtitle-free audio preservation, thumbnails, metadata and keyframe splitting.
- **Direct HTTP files** — `aiohttp` download with the SSRF guard and
  content-based media classification.
- **Zero-disk streaming** — forward a Telegram file to get a 24-hour
  `/stream/<token>/<filename>` link served on the fly by FastAPI.
- **DM relay** — Instagram (dedicated bot account or self-DM), X self-DM with
  the optional XChat E2EE bridge, TikTok IM WebSocket self-DM. One worker per
  platform, shared merge-only state, per-platform cursors.
- **In-chat admin console** — users/blacklist, cookie jars (upload, backup,
  history, per-site jars), Premium session generation, PO-token provider,
  direct-forward pairing/PIN, Friend Media, subscriptions, abort, restart.
- **Extras** — GitHub repo explorer, YouTube search/transcript, translate and
  webpage→Markdown commands.
- **Monitoring** — local + Telegram log channel, plus a standalone Go
  `tgbot-monitor` systemd service that reports `#system` and threshold alerts
  even while the bot is down.

## Requirements

- Ubuntu 24.04 VPS (1 GB works with the installed swap; 2 GB+ comfortable).
- Telegram: `API_ID`, `API_HASH`, `BOT_TOKEN`, numeric `SYSTEM_CREATOR_ID`, and
  a private `LOG_CHANNEL_ID` (required).
- Python 3.12, ffmpeg, Deno ≥ 2 for the PO-token provider, Node/npm for the
  XChat bridge, Playwright Chromium for the optional cookie refresher.
- Optional: a Premium user session (created in-chat) for 4 GB uploads; a
  residential proxy for the DM workers; a VPS with access to the target sites.

## Quick start

```bash
git clone https://github.com/salehMomtaz/tgbot.git
cd tgbot
./install.sh                 # packages, venv, Deno, PO provider, monitor, units, swap
cp .env.example .env         # edit: API_ID etc. (install.sh can seed this)
sudo systemctl enable --now tgbot tgbot-monitor tgbot-xchat-bridge
tail -f logs/bot.log
```

Send `/start` (or `console`) to the bot as the system creator, open the Admin
Console, and configure cookies / PO-token provider / admin toggles there.
The services are `tgbot.service` (`./run.sh`), `tgbot-monitor.service` and
`tgbot-xchat-bridge.service` (harmless no-op until X is configured). See
[docs/OPERATIONS.md](docs/OPERATIONS.md) for the complete setup, config and
troubleshooting guide.

## Command & feature map

| Want to… | Command / action |
|---|---|
| Download media from a URL | paste `https://...` → pick a video/audio format |
| Whole YouTube playlist | paste a URL with `list=` → choose a tier or explore |
| Direct HTTP file | paste the URL (no yt-dlp extractor) |
| Rename the result | `https://... \| myname.mp4` |
| GitHub repo panel | paste `https://github.com/owner/repo` (also issues/gists) |
| GitHub search/user/trending | `/search <q>`, `/user <name>`, `/trend` |
| YouTube search | `/yt <query>`, `/ytrecent @channel [n]`, `/ytch @channel <query>` |
| YouTube transcript | `/transcript <youtube_url>` |
| Translate | `/tr src:dst text` |
| Webpage → Markdown | `/web <url>` |
| Subscription / quota | `/subscription`, `/quota` |
| Stream a Telegram file | forward a document/video/audio/voice to the bot |
| Admin console | `/start` (or `console`) as `SYSTEM_CREATOR_ID` |

Format buttons show exact (`123M`) or estimated (`~123M`) sizes. Videos over
the bot limit are locked unless the recipient is a Premium user; free users
have quota and priority 0 (lowest). Everything travels through one queue per
download, while metadata fetches stay concurrent. Full command details,
admin buttons and recovery flows live in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Safety & secrets

`.env`, session files, cookie jars, `database.json`, logs/cache and
`direct_forward_state.json` are git-ignored and must stay that way. Never print,
commit or paste credential values; reference environment variable names.
`git ls-files` must contain no `.env`, `*.session`, `cookies/` or cookie
history files. More in [AGENTS.md](AGENTS.md) and
[docs/OPERATIONS.md](docs/OPERATIONS.md).

## License

MIT — see [LICENSE](LICENSE).
