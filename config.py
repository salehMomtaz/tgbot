import os

# Load secrets from a .env file (if present) BEFORE reading any env vars.
# python-dotenv never overwrites real environment variables, so an explicit
# `export FOO=bar` (or systemd EnvironmentFile) always wins over .env. Putting
# load_dotenv() here (instead of only in main.py) makes config.py self-contained
# no matter which module imports it first.
from dotenv import load_dotenv

load_dotenv()


def get_env_int(key: str, default: int) -> int:
    """Read an integer env var, tolerating negative IDs (e.g. channel IDs)."""
    val = os.getenv(key, "")
    if val.isdigit() or (val.startswith("-") and val[1:].isdigit()):
        return int(val)
    return default


def _proxy_url() -> str | None:
    """Return a single SOCKS5/HTTP proxy URL from legacy or conventional env vars.

    Only set this if your VPS cannot reach YouTube/X/Instagram/TikTok directly
    (e.g. a regional block). On a normal foreign VPS, leave it unset.
    """
    for key in ("SOCKS5_PROXY", "ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY"):
        val = os.getenv(key, "").strip()
        if val and val.lower() != "none":
            return val
    return None


# =========================================================================
# Telegram API credentials (from https://my.telegram.org)
# =========================================================================
API_ID = get_env_int("API_ID", 0)
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Hardcoded Creator ID (your numeric Telegram user ID)
SYSTEM_CREATOR_ID = get_env_int("SYSTEM_CREATOR_ID", 0)

# Private Telegram Log Channel ID (e.g. -100123456789).
# To find it: add the bot to your private channel as admin, then read the chat ID.
LOG_CHANNEL_ID = get_env_int("LOG_CHANNEL_ID", 0)  # Leave 0 if not used

# Your Premium Account Session String. Generated IN-CHAT via
# Admin -> 👑 Premium Uploads -> 🔑 Generate Session (see utils/premium_session.py).
# There is deliberately no terminal generator script — the login code must be
# entered on the console's dial pad, because a code typed as a chat message is
# instantly invalidated by Telegram's anti-account-sharing detection.
# Leave empty ("") if you do not want 4 GB uploads via a Premium Userbot client.
PREMIUM_STRING_SESSION = os.getenv("PREMIUM_STRING_SESSION", "")

# ---------------------------------------------------------------------------
# FastAPI / Streaming configuration
# Example: "https://yourdomain.com/tgbot" (behind an Nginx reverse proxy) or
#          "http://YOUR_VPS_IP:8080" (direct).
# This base URL is embedded into the streaming links the bot hands out.
# ---------------------------------------------------------------------------
DOMAIN = os.getenv("DOMAIN", "http://YOUR_VPS_IP:8080")

# SSL Certificate Paths (optional). Leave both empty ("") to run the stream
# server over plain HTTP on port 8080. If both are provided, Uvicorn hosts the
# streaming links over native HTTPS.
SSL_CERT_PATH = os.getenv("SSL_CERT_PATH", "")
SSL_KEY_PATH = os.getenv("SSL_KEY_PATH", "")

# ---------------------------------------------------------------------------
# Optional proxy configuration (only needed on VPS in blocked networks).
# On a normal foreign VPS where YouTube/X/Instagram/TikTok are reachable, leave
# all of these unset.
# Examples:
#   SOCKS5_PROXY=socks5://127.0.0.1:10808
#   ALL_PROXY=socks5://127.0.0.1:10808
#   HTTP_PROXY=http://127.0.0.1:10809
# ---------------------------------------------------------------------------
PROXY_URL = _proxy_url()
AIOHTTP_PROXY = PROXY_URL   # Used by direct-URL aiohttp downloads
YTDLP_PROXY = PROXY_URL     # Passed to yt-dlp's 'proxy' option
REQUESTS_PROXY = PROXY_URL  # Used by utils.logger (Telegram log channel)
YTDLP_USER_AGENT = os.getenv("YTDLP_USER_AGENT", "")

# -----------------------------------------------------------------------------
# PO-token provider (bgutil-ytdlp-pot-provider) for YouTube.
#
# YouTube now requires a proof-of-origin (PO) token. The provider is ALWAYS ON
# by default: it is started at bot launch and every YouTube extraction uses
# cookies + PO token. There is no cookies-only or no-auth fallback for YouTube.
#
# The provider runs on the Deno runtime (no Node.js/npm). Deno >= 2.0 must be
# installed (./install.sh installs it). The yt-dlp plugin that talks to this
# provider is pulled in via requirements.txt (bgutil-ytdlp-pot-provider), so no
# symlink hack is needed.
# -----------------------------------------------------------------------------
YTDLP_POT_ENABLED = os.getenv("YTDLP_POT_ENABLED", "true").lower() in ("true", "1", "yes")
YTDLP_POT_PORT = get_env_int("YTDLP_POT_PORT", 4416)
YTDLP_POT_PROVIDER_PATH = os.getenv("YTDLP_POT_PROVIDER_PATH", "bgutil-provider/server")
# bgutil git ref to clone (pinned for reproducible deploys; bump deliberately).
YTDLP_POT_PROVIDER_REF = os.getenv("YTDLP_POT_PROVIDER_REF", "2.0.2")
YTDLP_POT_DENO_BIN = os.getenv("YTDLP_POT_DENO_BIN", "deno")
# yt-dlp player client for YouTube extractions. EMPTY = let yt-dlp pick its
# own default client set (the only supported mode). Do NOT pin `mweb`: as of
# 2026-12 it returns storyboard-only responses when requested alone, which
# silently removed every video/audio format (the "no audio options" bug).
# An explicit client is honoured only for forensics/debugging.
YTDLP_POT_PLAYER_CLIENT = os.getenv("YTDLP_POT_PLAYER_CLIENT", "")

# =========================================================================
# Database and Cookie paths
# =========================================================================
DB_FILE = "database.json"
COOKIE_DIR = "cookies"
YT_COOKIES = "cookies/youtube/ytcookies.txt"
YT_COOKIES_BACKUP = "cookies/youtube/ytcookies.backup"
IG_COOKIES = "cookies/instagram/igcookies.txt"
TT_COOKIES = "cookies/tiktok/ttcookies.txt"
X_COOKIES = "cookies/twitter/xcookies.txt"
YTDLP_COOKIES_DIR = "cookies/ytdlp"
COOKIES_FILE = "cookies/ytdlp/cookies.txt"

# ---------------------------------------------------------------------------
# Playlist safety cap (videos per playlist). Protects the VPS from someone
# pasting a 1,000-video list. The bot downloads the first N and warns the user.
# ---------------------------------------------------------------------------
PLAYLIST_MAX_VIDEOS = get_env_int("PLAYLIST_MAX_VIDEOS", 50)

# ---------------------------------------------------------------------------
# Cookie lifecycle (utils/cookie_manager.py)
# COOKIE_WRITEBACK_ENABLED: merge rotated session cookies back into the real
#   jar after every successful authenticated yt-dlp run. THIS is what keeps
#   Instagram/Google/TikTok/X sessions from going stale — sites rotate
#   session cookies on every response, and discarding those rotations (the
#   old snapshot-only design) is what killed jars within days. Keep it on.
# COOKIE_STALE_WARNING_DAYS: warn (log + admin channel) when a jar hasn't had
#   a successful authenticated run in this many days.
# ---------------------------------------------------------------------------
COOKIE_WRITEBACK_ENABLED = os.getenv("COOKIE_WRITEBACK_ENABLED", "true").lower() in ("true", "1", "yes")
COOKIE_STALE_WARNING_DAYS = get_env_int("COOKIE_STALE_WARNING_DAYS", 21)
# Headless browser refresh for DM-only jars (utils/cookie_refresher.py):
# When yt-dlp write-back cannot keep a jar warm (DM-only account), this visits
# each site sequentially with Playwright (1 Chromium at a time, ~300 MB) every 24h.
# 4 tabs at once would be ~1.2 GB → OOM on 4 GB box, so sequential is mandatory.
COOKIE_REFRESH_ENABLED = os.getenv("COOKIE_REFRESH_ENABLED", "true").lower() in ("true", "1", "yes")
COOKIE_REFRESH_HOURS = get_env_int("COOKIE_REFRESH_HOURS", 24)
# Instagram is EXCLUDED from the headless refresher by default (2026-11-09).
# Each headless run launches a fresh Chromium profile, so the operator's
# sessionid is presented from a NEW device fingerprint every cycle — device
# churn on a session that is also used by the Android private API and yt-dlp.
# instagrapi's write-back already keeps sessionid/csrftoken/ds_user_id/mid/rur
# warm. Set COOKIE_REFRESH_IG=true only if you deliberately want the browser
# visit (and accept the extra device signal).
COOKIE_REFRESH_IG = os.getenv("COOKIE_REFRESH_IG", "false").lower() in ("true", "1", "yes")

# =========================================================================
# Direct-forward: relay media you DM to the bot's own Instagram / X accounts
# =========================================================================
# The bot runs dedicated accounts on Instagram and/or X. From your personal
# account you DM a post / reel / story / photo / video (or just a link) to the
# bot's account; the bot polls its inbox and delivers the media to your
# Telegram chat. No third-party APIs: Instagram uses the local `instagrapi`
# library (bootstrapped from your igcookies.txt sessionid when possible),
# X/Twitter uses the local `twikit` library.
DIRECT_FORWARD_CHAT_ID = get_env_int("DIRECT_FORWARD_CHAT_ID", 0)
DIRECT_FORWARD_POLL_SECONDS = get_env_int("DIRECT_FORWARD_POLL_SECONDS", 300)
# Humanization: Instagram flags machine-perfect fixed-cadence polling far more
# easily than jittered, several-minute intervals. The effective delay between
# inbox sweeps is POLL_SECONDS ± JITTER_PCT (0 disables jitter).
DIRECT_FORWARD_POLL_JITTER_PCT = get_env_int("DIRECT_FORWARD_POLL_JITTER_PCT", 40)
# Optional dedicated proxy for the DM sessions (http://user:pass@host:port or
# socks5h://...). One STABLE residential proxy per account is far safer than a
# datacenter IP; rotating proxies per request will get the account flagged.
# When unset, falls back to nothing (direct connection).
DIRECT_FORWARD_PROXY = os.getenv("DIRECT_FORWARD_PROXY", "").strip() or None

# Master switch for EVERY Instagram feature that needs an authenticated session
# (IG direct-forward DM relay, Friend Media IG archives, and the headless IG
# cookie refresh). Set it false (Admin → 🔐 IG Auth) while the account is
# suspended/appealing or the sessionid is dead: the IG worker never starts, no
# login is ever attempted, and no authenticated IG API call is made. Turn it
# back on after uploading a fresh igcookies.txt. Defaults to true so a fresh
# install behaves exactly as before.
IG_AUTH_ENABLED = os.getenv("IG_AUTH_ENABLED", "true").lower() in ("true", "1", "yes")

# Instagram direct-forward
IG_DIRECT_ENABLED = os.getenv("IG_DIRECT_ENABLED", "false").lower() in ("true", "1", "yes")
# Backfill burst cap: the max DM items one IG worker run may actually deliver
# before stopping cleanly. A 36h backlog delivered in one scrape-shaped burst
# was suspected to deepen account flags; remaining backlog resumes on later
# polls (the cursor stays behind unprocessed items).
IG_DIRECT_BACKFILL_MAX_ITEMS = get_env_int("IG_DIRECT_BACKFILL_MAX_ITEMS", 150)
# NOTE (2026-09-05): there is deliberately NO username/password/TOTP login
# fallback — removed 2026-08-26 because password login hammered
# accounts/login/ and deepened Instagram's rate-limit on the VPS IP. The
# private API is sessionid-only: a dead sessionid means the operator uploads
# a fresh igcookies.txt, nothing else. The old IG_DIRECT_USERNAME /
# IG_DIRECT_PASSWORD / IG_DIRECT_TOTP_SEED keys are gone from config; stale
# values left in a local .env are inert.
IG_DIRECT_FROM_USERNAME = os.getenv("IG_DIRECT_FROM_USERNAME", "")  # YOUR IG handle (whose DMs to accept)
# Anti-detection (utils/ig_anti_detect.py). The private API previously rode a
# plain Python requests TLS fingerprint (a dead giveaway); these pin the
# session to a real Chrome fingerprint and the account's home region.
IG_DIRECT_TRANSPORT_IMPERSONATE = os.getenv("IG_DIRECT_TRANSPORT_IMPERSONATE", "chrome136") or "chrome136"
# Geo/locale/timezone are AUTO-DETECTED from the box's egress IP by
# utils/ig_geo.py (country code, locale, timezone + UTC offset). An explicit
# value here OVERRIDES detection for that one field. Leave empty for auto —
# a CZ VPS with US headers is a visible mismatch Instagram correlates on.
IG_DIRECT_COUNTRY = os.getenv("IG_DIRECT_COUNTRY", "").strip()
IG_DIRECT_COUNTRY_CODE = os.getenv("IG_DIRECT_COUNTRY_CODE", "").strip()
IG_DIRECT_LOCALE = os.getenv("IG_DIRECT_LOCALE", "").strip()
IG_DIRECT_TZ_OFFSET = os.getenv("IG_DIRECT_TZ_OFFSET", "").strip()
IG_DIRECT_TZ_NAME = os.getenv("IG_DIRECT_TZ_NAME", "").strip()
# Public-web User-Agent used by instagrapi's public helpers (e.g. the rare
# /share/ redirect resolver). Empty = a current Chrome 136 UA matching the
# curl_cffi impersonation. This prevents the 2017-Safari public identity that
# instagrapi 2.x otherwise sends alongside the Android private session.
IG_PUBLIC_USER_AGENT = os.getenv("IG_PUBLIC_USER_AGENT", "").strip()
# Split egress for Instagram: authenticated API/MQTT calls use
# DIRECT_FORWARD_PROXY (small JSON, the account's identity IP), while the
# signed CDN media downloads go DIRECT from the VPS (large bytes, no session).
# Keep true to make an expensive residential proxy affordable; set false only
# if the CDN rejects direct downloads.
IG_CDN_DIRECT = os.getenv("IG_CDN_DIRECT", "true").lower() in ("true", "1", "yes")
# IG inbox poll cadence (seconds, jittered ±DIRECT_FORWARD_POLL_JITTER_PCT%).
# 900 = one authenticated request every ~15 min when idle; the self-DM thread's
# activity watermark already makes an unchanged thread cost ZERO extra calls.
IG_DIRECT_POLL_SECONDS = get_env_int("IG_DIRECT_POLL_SECONDS", 900)
# MQTT (MQTToT/IRIS) push: the real app's DM channel. When enabled, the worker
# holds one push connection using the SAME authenticated client/device identity
# and polls only when a push arrives (plus a reconciliation poll every
# IG_DIRECT_MQTT_FALLBACK_SECONDS). The push path NEVER logs in and NEVER
# creates a second device. A failed connection is retried at most
# IG_DIRECT_MQTT_MAX_RECONNECTS times, then falls back to polling.
IG_DIRECT_MQTT_ENABLED = os.getenv("IG_DIRECT_MQTT_ENABLED", "false").lower() in ("true", "1", "yes")
IG_DIRECT_MQTT_FALLBACK_SECONDS = get_env_int("IG_DIRECT_MQTT_FALLBACK_SECONDS", 1800)
IG_DIRECT_MQTT_MAX_RECONNECTS = get_env_int("IG_DIRECT_MQTT_MAX_RECONNECTS", 3)
IG_DIRECT_MQTT_PING_SECONDS = get_env_int("IG_DIRECT_MQTT_PING_SECONDS", 15)
# (IG_YTDLP_AUTH_ENABLED was REMOVED 2026-11-10: the Instagram jar is
# instagrapi-only. yt-dlp can never receive it — see
# utils/downloader/cookies.py::_resolve_jar_path, which returns None for every
# instagram.com URL. Instagram links are delivered by the native instagrapi
# path, highest quality, no format selection.)
# The 2026-11-06 MQTToT hybrid was REMOVED because it created a SECOND
# instagrapi client that logged in on its own with a freshly randomized device
# identity. The 2026-11-09 push path (IG_DIRECT_MQTT_ENABLED above) is
# different and safe: it reuses the ALREADY authenticated client (same
# sessionid/phone_id/user_agent), never calls a login method, and has a bounded
# reconnect policy. Do NOT reintroduce a second client or any auto-login.
# (IG_DIRECT_CHALLENGE_FREEZE_TEST was removed 2026-11-09: a checkpoint now
# arms the persistent session-dead latch in utils/ig_session_guard.py — zero
# retries, one notification, wait for a fresh jar. There is no timed freeze.)
# Emoji the bot's Instagram account reacts with on each DM it receives from the
# paired contact (acknowledges receipt in the IG thread). Instagram supports a
# fixed reaction set (❤ 👍 😂 😮 😢 😡 🎉 🔥 💯 …); "✅" is NOT a valid IG DM
# reaction, so the default is the thumbs-up. Set empty to disable reacting.
IG_DIRECT_REACT_EMOJI = os.getenv("IG_DIRECT_REACT_EMOJI", "👍")

# X / Twitter direct-forward (self-DM method). The X worker boots from the
# shared xcookies jar (config.X_COOKIES) that yt-dlp keeps warm via write-back
# — no username/password, no separate bot account, no pairing.
X_DIRECT_ENABLED = os.getenv("X_DIRECT_ENABLED", "false").lower() in ("true", "1", "yes")
# XChat bridge (cache/xchat_inbox.jsonl) is consumed when present. The Deno
# sidecar reads the XChat-encrypted self-DM (twikit's legacy DM API cannot);
# the Python worker relays every canonical line past its own cursor. The PIN
# (the passcode set in the X app) is only meaningful to the Deno sidecar, but
# the admin console reads it here to report set/unset status and writes it via
# dotenv.set_key when the operator enters it in-chat.
XCHAT_PIN = os.getenv("XCHAT_PIN", "")
XCHAT_INBOX = os.getenv("XCHAT_INBOX", "cache/xchat_inbox.jsonl")

# TikTok direct-forward (web IM self-DM). The worker holds a persistent WS to
# the TikTok IM store (im-ws-sg.tiktok.com) and ingests cmd 500 NEW_MSG_NOTIFY
# pushes for the OWN self-DM conversation (0:1:{uid}:{uid}); every video share
# is resolved to @author/video/<itemId> via oEmbed and relayed through the
# normal yt-dlp pipeline with a fresh cookie snapshot. There is no pairing and
# no separate bot account — the session is the same web login as the ttcookies
# jar yt-dlp downloads with. Anti-detection is the same as X: a RANDOM poll
# window, never a fixed short cadence (that is what flags accounts).
TIKTOK_DIRECT_ENABLED = os.getenv("TIKTOK_DIRECT_ENABLED", "false").lower() in ("true", "1", "yes")
TIKTOK_DIRECT_POLL_SECONDS = get_env_int("TIKTOK_DIRECT_POLL_SECONDS", 300)
TIKTOK_DIRECT_POLL_JITTER_PCT = get_env_int("TIKTOK_DIRECT_POLL_JITTER_PCT", 40)
TIKTOK_DIRECT_RECONCILE_SECONDS = get_env_int("TIKTOK_DIRECT_RECONCILE_SECONDS", 900)
TIKTOK_DIRECT_BACKFILL_MINUTES = get_env_int("TIKTOK_DIRECT_BACKFILL_MINUTES", 1440)
TIKTOK_DIRECT_BACKFILL_MINUTES = get_env_int("TIKTOK_DIRECT_BACKFILL_MINUTES", 1440)

# =========================================================================
# System monitor (utils/system_monitor.py) — a lightweight, bot-independent
# watcher that reports CPU/RAM/swap/disk + top processes to the log channel
# and warns when usage exceeds a threshold.
# =========================================================================
# Sample cadence in seconds.
SYSMON_POLL_SECONDS = get_env_int("SYSMON_POLL_SECONDS", 15)
# Send a full "#system" report every N samples (15s * 60 = 15 min).
SYSMON_REPORT_INTERVAL = get_env_int("SYSMON_REPORT_INTERVAL", 60)
# Warning threshold (percent) for CPU / RAM / disk.
SYSMON_WARN_PCT = get_env_int("SYSMON_WARN_PCT", 80)
# While any metric is above the threshold, repeat the warning every N seconds.
SYSMON_WARN_SECONDS = get_env_int("SYSMON_WARN_SECONDS", 60)
# Top-N processes by CPU and by RAM in each report.
SYSMON_TOP_N = get_env_int("SYSMON_TOP_N", 20)
# Number of samples kept for time-frame averages (15s * 240 = 1 hour).
SYSMON_HISTORY_SAMPLES = get_env_int("SYSMON_HISTORY_SAMPLES", 240)
# Comma-separated list of paths whose filesystems are reported.
SYSMON_DISK_PATHS = os.getenv("SYSMON_DISK_PATHS", ".")

# =========================================================================
# GitHub explorer (pure HTTP API)
# =========================================================================
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
# Caps for the "zip a repo folder" action (protects the bot from trying to
# archive an enormous tree and blowing up memory/disk).
GITHUB_ZIP_MAX_FILES = get_env_int("GITHUB_ZIP_MAX_FILES", 750)
GITHUB_ZIP_MAX_BYTES = get_env_int("GITHUB_ZIP_MAX_BYTES", 512 * 1024 * 1024)

# =========================================================================
# Subscription system (toggleable, 3 tiers + optional free with channel)
# =========================================================================
SUB_ENABLED = os.getenv("SUB_ENABLED", "false").lower() in ("true", "1", "yes")
SUB_FREE_ENABLED = os.getenv("SUB_FREE_ENABLED", "false").lower() in ("true", "1", "yes")
SUB_CHANNEL_ID = get_env_int("SUB_CHANNEL_ID", 0)
SUB_CHANNEL_USERNAME = os.getenv("SUB_CHANNEL_USERNAME", "")
# Stars prices are in tiers.py (XTR). TON address for Gram/TON payments.
SUB_TON_ADDRESS = os.getenv("SUB_TON_ADDRESS", "")
SUB_TON_API_KEY = os.getenv("SUB_TON_API_KEY", "")
# Rate-limit for subscription callbacks (per user, seconds)
SUB_RATE_LIMIT_SECONDS = get_env_int("SUB_RATE_LIMIT_SECONDS", 3)

# =========================================================================
# Friend Media Archiver (📸)
# -------------------------------------------------------------------------
# Archives YOUR FRIENDS' Telegram profile pictures + stories (and, best-effort,
# their current Instagram stories) into a place ONLY YOU can see — the connected
# user account's own Saved Messages (or a chat id you own). It NEVER messages the
# friends: the only operation that touches a friend is `add_contact` (which adds
# them to your contacts and sends nothing). All fetched media is delivered to the
# destination below, which must be "me"/"saved" or a chat id you control.
#
# Requires a connected *user* account (`PREMIUM_STRING_SESSION`): a bot account
# cannot read another user's full profile-photo history. We reuse that same
# connected kurigram user client rather than a separate telethon dependency.
# =========================================================================
FRIEND_MEDIA_ENABLED = os.getenv("FRIEND_MEDIA_ENABLED", "true").lower() in ("true", "1", "yes")
# Where archived Telegram media is delivered by the connected user account:
#   "logchannel" -> the account posts media to the operator-owned LOG_CHANNEL_ID,
#                   then forwards it to you (admin) as a DM (default; like self-DMs)
#   "saved"      -> the account's own Saved Messages
#   <chat_id>    -> a numeric chat id you own (private channel / your own chat)
FRIEND_MEDIA_DESTINATION = os.getenv("FRIEND_MEDIA_DESTINATION", "logchannel")
# Instagram current stories (best-effort). Requires a valid igcookies jar AND
# that the connected IG account is allowed to view the target's stories. No
# older/highlight history is fetched (per user request: "for instagram we don't
# need older contents").
FRIEND_MEDIA_IG_ENABLED = os.getenv("FRIEND_MEDIA_IG_ENABLED", "false").lower() in ("true", "1", "yes")
# Per-run safety caps (protect the VPS from a runaway 1927-photo fetch).
FRIEND_MEDIA_MAX_PHOTOS = get_env_int("FRIEND_MEDIA_MAX_PHOTOS", 2000)
FRIEND_MEDIA_MAX_STORIES = get_env_int("FRIEND_MEDIA_MAX_STORIES", 100)
# Max IG feed posts delivered per check (new-posts-only; watermark primed on link).
FRIEND_MEDIA_MAX_POSTS_PER_RUN = get_env_int("FRIEND_MEDIA_MAX_POSTS_PER_RUN", 10)
# Fetch IG highlight reels during a full archive. Instagram only serves
# highlight MEDIA (feed/reels_media) for accounts the bot follows — for an
# unfollowed/private account it returns 403 login_required, which used to abort
# the whole archive. Highlights are now skipped gracefully on that 403, but this
# toggle lets the operator skip the (proven session-risky) highlights phase
# entirely. Set false to archive profile pic + posts only.
FRIEND_MEDIA_IG_HIGHLIGHTS = os.getenv("FRIEND_MEDIA_IG_HIGHLIGHTS", "true").lower() in ("true", "1", "yes")
# Optional auto-archive loop (minutes). 0 = manual only. Default 60 (one hour,
# shared across both Telegram and Instagram checks).
FRIEND_MEDIA_SCHEDULE_MINUTES = get_env_int("FRIEND_MEDIA_SCHEDULE_MINUTES", 60)
# Per-item send delay (seconds) to reduce FloodWait risk when archiving hundreds.
FRIEND_MEDIA_SEND_DELAY = get_env_int("FRIEND_MEDIA_SEND_DELAY", 1)
# IG archiver pacing (seconds, 2026-09-05). The operator-triggered full IG
# archive is deliberately SLOW: every private-API call made during an archive
# sleeps a random pause inside [PACE_MIN, PACE_MAX] first, and the per-item /
# per-phase sleeps in the archive scale from the same range. The 02:55
# session death on 2026-09-05 happened mid-archive-burst — pacing is the
# operator-requested mitigation ("archiver is not something I want done in
# the least possible time").
FRIEND_MEDIA_ARCHIVE_PACE_MIN = get_env_int("FRIEND_MEDIA_ARCHIVE_PACE_MIN", 4)
FRIEND_MEDIA_ARCHIVE_PACE_MAX = get_env_int("FRIEND_MEDIA_ARCHIVE_PACE_MAX", 10)
# Extra pause (seconds) between two consecutive friends' IG archive work in
# one cycle — back-to-back per-friend scraping is exactly the pattern IG's
# automation detector keys on.
FRIEND_MEDIA_FRIEND_GAP_MIN = get_env_int("FRIEND_MEDIA_FRIEND_GAP_MIN", 20)
FRIEND_MEDIA_FRIEND_GAP_MAX = get_env_int("FRIEND_MEDIA_FRIEND_GAP_MAX", 60)
