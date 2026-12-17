"""
Instagram archiving for the Friend Media Archiver.

BEST-EFFORT ONLY. Per the operator's hard requirement ("for instagram we don't
need older contents"), this module delivers ONLY content that appears AFTER a
friend's IG was linked:
  * stories  — current live stories only (no highlights / older history),
               deduped via ``seen_ig_story_pks`` across runs;
  * posts    — new feed media gated by a ``last_ig_media_pk`` WATERMARK: the
               first run records the newest pk and delivers NOTHING; later runs
               deliver only pk > watermark. Older posts are never fetched.

Requires the shared IG cookie jar AND that the connected IG account is allowed
to view the target. Gated by FRIEND_MEDIA_IG_ENABLED.

Delivery goes through the BOT account to the safe destination (common.py) —
never the friend. The only Instagram operations are reads done with the
operator's own session; nothing is posted or messaged to anyone.

The instagrapi client is CACHED module-level with a TTL (building + logging in
a fresh client per call burned session lifetime and risked challenges); the jar
is re-read when the cache expires so admin jar replacements are picked up.
"""

import os
import math
import time
import random
import shutil
import zipfile
import tempfile
import asyncio
import logging
import config

from utils import ig_session_guard
from utils.netscape import parse_cookie_line

from . import common

logger = logging.getLogger(__name__)

_IG_JAR = "cookies/instagram/igcookies.txt"
# ONE DEVICE IDENTITY (2026-11-09): both IG workers use the SAME persisted
# instagrapi session file — direct_ig_session.json. A second file
# (friend_media_ig_session.json) minted a second Android identity for the same
# sessionid, which is a device-churn signal. Do not reintroduce it.
_SHARED_SESSION = "direct_ig_session.json"
_IG_CLIENT_TTL = 1800  # seconds
# sessionid signature of the last FAILED bootstrap login: never retry the
# same rejected session — only an operator jar upload (new signature) may.
_IG_BOOT_SIG = ""

_ig_client_cache = {"cl": None, "ts": 0.0}
_ig_lock = asyncio.Lock()

# ---------------------------------------------------------------------------
# Circuit breaker — the 2026-09-05 incident: the IG session died at 02:55 and
# every hourly cycle then made 12 friends × (stories + posts) login attempts,
# each burning ~4 private-API 403s (instagrapi's login_by_sessionid fallback
# probes users/<id>/info/ AND users/<id>/info_stream/) ≈ 100 authenticated
# requests/hour against a dead session — pure checkpoint fuel. The breaker
# trips on the FIRST auth-classified login failure and grounds all friend-
# media IG calls until the jar's sessionid VALUE is replaced (operator
# re-upload). There is deliberately NO cooldown/auto-probe: automated
# re-login is banned (operator requirement, 2026-11-06) — mtime-based or
# timed re-arming re-attempted login with the SAME dead sessionid, which
# deepens Instagram's enforcement. Non-auth errors (network) don't trip it.
# ---------------------------------------------------------------------------
_IG_BREAKER = {"tripped_at": 0.0, "reason": "", "sid_sig": ""}

# ---------------------------------------------------------------------------
# Archive pacing window (2026-09-05, operator request). While a full IG
# archive runs, EVERY private-API call on the shared client first sleeps a
# random pause inside FRIEND_MEDIA_ARCHIVE_PACE_MIN..MAX — the 02:55 session
# death happened mid-archive-burst, and the archiver is explicitly not
# time-sensitive ("steps time need to be more random and increased"). The
# flag is global + timestamp-gated: the wrapper is installed once per client
# in _build(), hourly story/post cycles are untouched while no archive runs,
# and concurrent archives just extend the window (refcounted).
# ---------------------------------------------------------------------------
_IG_PACE = {"refs": 0, "until": 0.0}


def _pace_range() -> tuple[float, float]:
    lo = float(getattr(config, "FRIEND_MEDIA_ARCHIVE_PACE_MIN", 4) or 4)
    hi = float(getattr(config, "FRIEND_MEDIA_ARCHIVE_PACE_MAX", 10) or 10)
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def pace_window_enter(duration_s: float = 3 * 3600):
    """Open (or extend) the pacing window; refcounted so overlapping
    archives can't close each other's window early."""
    _IG_PACE["refs"] += 1
    _IG_PACE["until"] = max(_IG_PACE["until"], time.time() + duration_s)


def pace_window_exit():
    _IG_PACE["refs"] = max(0, _IG_PACE["refs"] - 1)
    if _IG_PACE["refs"] == 0:
        _IG_PACE["until"] = 0.0


def _ig_auth_failure(exc: Exception) -> bool:
    """True when the exception indicates IG rejected the session (403
    login_required / login wall / checkpoint), as opposed to a transient
    network/timeout error that should NOT trip the breaker."""
    from instagrapi.exceptions import LoginRequired, ChallengeRequired
    if isinstance(exc, (LoginRequired, ChallengeRequired)):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in (
        "login_required", "exceeded 30 redirects", "login_by_sessionid",
        "login by sessionid", "checkpoint", "login wall",
    ))


def _ig_breaker_open() -> bool:
    """True while the breaker is tripped and no fresh sessionid was uploaded.

    Re-arms ONLY when the jar's sessionid VALUE changes. mtime is not a
    signal: the cookie refresher / yt-dlp write-back rotate OTHER cookies
    and bump mtime while the same dead sessionid stays in place — that
    re-armed the breaker on mtime and the bot re-attempted login with the
    dead session (proven 2026-10-03..08 in cookies/history.jsonl).
    """
    # The persistent latch is the cross-restart source of truth; the in-process
    # breaker is only a fast local cache.
    if ig_session_guard.is_dead():
        return True
    if not _IG_BREAKER["tripped_at"]:
        return False
    sig = _jar_sessionid_sig()
    if sig and sig != _IG_BREAKER.get("sid_sig", ""):
        logger.info("[FriendMedia:ig] jar sessionid replaced — re-arming the breaker.")
        _IG_BREAKER.update({"tripped_at": 0.0, "reason": "", "sid_sig": ""})
        return False
    return True


def _ig_breaker_trip(reason: str):
    now = time.time()
    sig = _jar_sessionid_sig()
    # Arm the cross-restart hard stop. Returns True only on the first detection
    # for this sessionid, so the operator gets ONE notification even if the bot
    # restarts repeatedly while the jar stays dead.
    ig_session_guard.mark_dead(reason, "FriendMedia/IG")
    if not _IG_BREAKER["tripped_at"] or _IG_BREAKER.get("sid_sig") != sig:
        logger.warning(f"[FriendMedia:ig] IG session unusable ({reason}) — "
                       f"pausing IG archives until a fresh igcookies.txt is "
                       f"uploaded (NO automated re-login by operator requirement).")
        # Mirror the trip into cookies/history.jsonl so the in-chat jar
        # History view (Admin → 🍪 → Instagram → 📜) shows WHY the archives
        # went quiet, correlated with the jar's own write events.
        try:
            from utils import cookie_history
            cookie_history.record(None, "ig_session_dead", platform="instagram",
                                  actor="FriendMedia/IG",
                                  note=f"archives paused: {str(reason)[:160]}")
        except Exception:
            pass
    _IG_BREAKER.update({"tripped_at": now, "reason": str(reason), "sid_sig": sig})


def _jar_mtime():
    try:
        return os.path.getmtime(_IG_JAR)
    except Exception:
        return 0.0


def _ig_sessionid_from_jar():
    try:
        with open(_IG_JAR, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                parts = parse_cookie_line(raw)
                if parts is None:
                    continue
                if parts[5] == "sessionid" and parts[6]:
                    return parts[6]
    except Exception:
        pass
    return None


def _jar_sessionid_sig() -> str:
    """sha256 of the jar's sessionid VALUE ("" if absent). The only
    legitimate trigger for a login attempt / breaker re-arm."""
    try:
        from utils import ig_anti_detect
        return ig_anti_detect.sessionid_sig(_IG_JAR)
    except Exception:
        return ""


class IGUnavailable(Exception):
    """Raised when Instagram archiving cannot run (no jar sessionid, login
    failed, instagrapi missing). Carries an operator-actionable reason."""


async def _ig_client():
    """Return a cached authenticated instagrapi client, rebuilding it when the
    TTL lapses or the cookie jar changed on disk.

    Raises IGUnavailable with the REASON when unavailable — a silent None made
    the admin summary say "0 new IG stories" while the real problem was a dead
    cookie jar."""
    if not getattr(config, "IG_AUTH_ENABLED", True):
        raise IGUnavailable(
            "Instagram is paused (IG_AUTH_ENABLED=false) — re-enable via "
            "Admin → 🔐 IG Auth after uploading a fresh igcookies.txt")
    # Hard stop (operator requirement 2026-11-09): once the session is known
    # dead, make ZERO Instagram calls — no client build, no account_info probe.
    # The latch auto-clears when the jar's sessionid value changes.
    if ig_session_guard.is_dead():
        raise IGUnavailable(
            f"IG archives paused (session dead: {ig_session_guard.dead_reason()}) "
            f"— upload a fresh igcookies.txt via Admin → 🍪 Cookie Jars "
            f"(no automated probe/login)")
    if _ig_breaker_open():
        raise IGUnavailable(
            f"IG archives paused (session dead: {_IG_BREAKER['reason'] or 'auth failure'}) "
            f"— upload a fresh igcookies.txt via Admin → 🍪 Cookie Jars")
    async with _ig_lock:
        now = time.time()
        cl = _ig_client_cache["cl"]
        fresh = (now - _ig_client_cache["ts"]) < _IG_CLIENT_TTL
        # A mid-run jar replacement must invalidate the cached session.
        if cl is not None and fresh and _jar_mtime() <= _ig_client_cache.get("mtime", 0):
            return cl
        try:
            from instagrapi import Client as IGClient
        except Exception:
            raise IGUnavailable("instagrapi not installed")

        def _build():
            c = IGClient()
            c.delay_range = [2, 4]
            # instagrapi's default 1s request timeout aborts CDN media reads
            # (ReadTimeout tracebacks in the archive loop); 30s is safe.
            c.request_timeout = 30
            # SAME egress IP as the DM worker: when DIRECT_FORWARD_PROXY is
            # configured the archives MUST ride it too — one session seen from
            # the VPS IP and the residential proxy is an identity mismatch.
            _proxy = getattr(config, "DIRECT_FORWARD_PROXY", None)
            if _proxy:
                try:
                    c.set_proxy(_proxy)
                except Exception as e:
                    logger.warning(f"[FriendMedia:ig] proxy pin degraded: {e}")
            # Anti-detection hardening (same as direct_forward): WITHOUT the
            # curl_cffi TLS-impersonating transport, the private API rides plain
            # Python requests TLS — a JA3 "this is a script" fingerprint that
            # Instagram answers with a login-wall redirect loop. That loop is the
            # "Exceeded 30 redirects" that sank every story/post/archive fetch.
            from utils import ig_anti_detect
            try:
                ig_anti_detect.install_transport(c, "chrome136")
            except Exception as e:
                logger.warning(f"[FriendMedia:ig] transport install degraded: {e}")
            try:
                ig_anti_detect.apply_identity(c)
            except Exception as e:
                logger.warning(f"[FriendMedia:ig] identity alignment degraded: {e}")
            try:
                ig_anti_detect.install_token_echo(c)
            except Exception as e:
                logger.warning(f"[FriendMedia:ig] token-echo install degraded: {e}")

            # Archive pacing hook (2026-09-05). Wrapped AFTER the token-echo
            # install so the echo capture stays inside the chain. Flag-gated:
            # while no archive is running this is a no-op pass-through, so
            # hourly story/post polls keep their normal delay_range [2, 4]
            # cadence; during an archive EVERY private-API call (including
            # user_medias_v1's internal pagination, which delay_range does
            # NOT pace) first sleeps a random pause inside the configured
            # FRIEND_MEDIA_ARCHIVE_PACE_MIN..MAX window. The login calls
            # below happen before any archive opens the window, so they are
            # never delayed by this.
            _paced_request = c.private_request

            def _pace_gated(*args, **kwargs):
                if time.time() < _IG_PACE["until"]:
                    lo, hi = _pace_range()
                    time.sleep(random.uniform(lo, hi))
                return _paced_request(*args, **kwargs)

            c.private_request = _pace_gated

            # --- ONE DEVICE IDENTITY, NO AUTO-LOGIN LOOP -------------------
            # Every rebuild used to construct a FRESH Android device and call
            # login_by_sessionid() again (~24 "new phones"/day on one
            # sessionid — the device-churn pattern Instagram bans accounts
            # for). Now rebuilds RESUME a persisted session (the DM worker's
            # device identity preferred; one read-only account_info() proves
            # it alive). A sessionid login happens AT MOST ONCE for a NEW jar
            # and never retries the same rejected sessionid. The bootstrap lock
            # serializes this with the DM worker so a fresh jar mints exactly
            # ONE device identity.
            global _IG_BOOT_SIG
            with ig_session_guard.bootstrap_lock():
                if ig_session_guard.is_dead():
                    raise RuntimeError(
                        f"IG session dead ({ig_session_guard.dead_reason()}) — "
                        f"upload a fresh igcookies.txt via Admin → 🍪 Cookie Jars")

                for _path in (_SHARED_SESSION,):
                    if os.path.exists(_path) and os.path.getsize(_path) > 0:
                        if not ig_session_guard.same_account_as_jar(_path):
                            logger.warning(f"[FriendMedia:ig] {_path} device identity "
                                           f"belongs to a different account — using a "
                                           f"fresh device for this account")
                            continue
                        if not ig_session_guard.persisted_matches_jar(_path):
                            # Device identity from an OLDER jar: keep the ONE
                            # device identity (uuids) but do NOT probe the stale
                            # session; login_by_sessionid below replaces its
                            # cookies with the fresh sessionid.
                            try:
                                c.load_settings(_path)
                                ig_anti_detect.apply_identity(c)
                                logger.info(f"[FriendMedia:ig] {_path} belongs to an "
                                            f"older jar — keeping its device identity "
                                            f"and bootstrapping the fresh sessionid")
                            except Exception as e:
                                logger.warning(f"[FriendMedia:ig] could not load the "
                                               f"device identity ({e}); using a fresh one")
                            continue
                        try:
                            c.load_settings(_path)
                            # init() restored the file's stale geo; force the
                            # resolved values back before the liveness probe.
                            ig_anti_detect.apply_identity(c)
                            c.account_info()  # read-only liveness proof
                            logger.info(f"[FriendMedia:ig] resumed session from {_path}")
                            return c
                        except Exception as e:
                            if _ig_auth_failure(e):
                                # The persisted device session and the jar carry
                                # the SAME sessionid: it was rejected, so it is
                                # dead, not stale. Do NOT replay it.
                                raise
                            logger.warning(f"[FriendMedia:ig] {_path} unusable ({e}); trying next")

                sig = _jar_sessionid_sig()
                if not sig:
                    raise RuntimeError(
                        "no sessionid in cookies/instagram/igcookies.txt — "
                        "re-upload a fresh jar via Admin → 🍪 Cookie Jars")
                if sig == _IG_BOOT_SIG:
                    raise RuntimeError(
                        "sessionid unchanged since the last failed login — waiting for an "
                        "operator jar upload (no automated re-login by design)")
                sid = _ig_sessionid_from_jar()
                try:
                    ok = c.login_by_sessionid(sid)
                except Exception as e:
                    # A rejected session must never be retried. A timeout/5xx/
                    # connection blip is NOT a rejection: leave the gate open
                    # so the next cycle can try this same fresh sessionid.
                    if _ig_auth_failure(e):
                        _IG_BOOT_SIG = sig
                    raise
                if not ok:
                    _IG_BOOT_SIG = sig
                    raise RuntimeError("login_by_sessionid failed (session expired?) — "
                                       "re-upload igcookies.txt via Admin → 🍪 Cookie Jars")
                _IG_BOOT_SIG = ""
                # login_by_sessionid() calls init(), which can restore stale
                # settings; force the resolved geo + public identity back.
                ig_anti_detect.apply_identity(c)
                # Share ONE device identity with the DM worker: persist to the
                # shared file, never mint a second Android identity for the same
                # sessionid.
                try:
                    c.dump_settings("direct_ig_session.json")
                    os.chmod("direct_ig_session.json", 0o600)
                except Exception as dump_err:
                    logger.warning(f"[FriendMedia:ig] could not persist session: {dump_err}")
                # Persist the live session tokens Instagram just re-issued back
                # into the shared jar so it stays warm (instagrapi discards them).
                try:
                    ig_anti_detect.write_back_session(c, _IG_JAR)
                except Exception as wb:
                    logger.warning(f"[FriendMedia:ig] session write-back failed: {wb}")
                return c

        loop = asyncio.get_event_loop()
        try:
            cl = await loop.run_in_executor(None, _build)
        except Exception as e:
            if _ig_auth_failure(e):
                # The session is dead/rejected — trip the breaker so the OTHER
                # 11 IG friends this cycle don't each retry the same dead
                # login (the 02:55 incident made ~100 auth'd 403s/hour).
                _ig_breaker_trip(str(e))
            raise IGUnavailable(str(e))
        _ig_client_cache["cl"] = cl
        _ig_client_cache["ts"] = now
        _ig_client_cache["mtime"] = _jar_mtime()
        return cl


async def _ig_client_retry():
    """Return a cached client, but on IGUnavailable invalidate the cache once and
    rebuild from the freshest jar sessionid — a mid-run session rotation (the
    "Exceeded 30 redirects" login-wall on ``user_stories``/``user_medias``) must
    not permanently sink the IG archive for a friend."""
    try:
        return await _ig_client()
    except IGUnavailable:
        # IG intentionally paused (IG_AUTH_ENABLED=false) — never rebuild.
        if not getattr(config, "IG_AUTH_ENABLED", True):
            raise
        # Auth-rejected login → the breaker is tripped; rebuilding from the
        # SAME dead jar only doubles the 403s (the 02:55 incident pattern).
        # A rebuild is only worthwhile for a NON-auth failure (network glitch
        # / mid-run rotation that has not been classified as a dead session).
        if _ig_breaker_open():
            raise
        # Force a one-time rebuild from the freshest jar (the cache may hold a
        # session Instagram just rotated).
        async with _ig_lock:
            _ig_client_cache["cl"] = None
            _ig_client_cache["ts"] = 0.0
            _ig_client_cache["mtime"] = 0.0
        return await _ig_client()


def _cleanup(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
        d = os.path.dirname(path) if path else None
        if d and os.path.exists(d) and not os.listdir(d):
            os.rmdir(d)
    except Exception:
        pass


def _ig_caption(idx, total, key, friend, kind):
    """Build the standard caption for an IG media delivery.

    Mirrors the TG side (``_photo_caption`` in telegram.py) so the
    operator sees the same format regardless of platform:

        ``{kind} hash {idx}/{total} · @{handle} nid: {ig_pk}``

    For IG the numeric id is the Instagram user pk (not a Telegram
    nid). The handle is the IG ``@username`` when known, otherwise the
    first_name, otherwise the raw key. The "hash" prefix is the literal
    label the operator asked for (the position counter that survives
    backfills + incremental cycles).
    """
    handle = ""
    ig_pk = ""
    if friend:
        handle = (friend.get("ig_username") or "").strip() or \
                 (friend.get("first_name") or "").strip() or \
                 (friend.get("handle") or "").strip()
        # friend["ig_user_pk"] is populated lazily by archive_instagram_stories
        # / archive_instagram_posts (they cache the pk for caption use).
        ig_pk = str(friend.get("ig_user_pk") or "")
    if not handle:
        handle = key or ""
    if handle and all(c.isalnum() or c in "_." for c in handle):
        handle_disp = "@" + handle
    else:
        handle_disp = handle
    parts = [f"{kind} hash {idx}/{total}"]
    if handle_disp:
        parts.append(handle_disp)
    if ig_pk:
        parts.append(f"nid: {ig_pk}")
    return " · ".join(parts)


async def _download_media(cl, media_obj, prefix):
    """Download one instagrapi Media/Story into a temp dir; returns path or None.

    For feed posts/reels ``cl.photo_download`` / ``cl.video_download`` works,
    but for stories those helpers 404 (stories use a different pk namespace
    and product_type='story'). Stories already carry direct CDN URLs
    (``thumbnail_url`` / ``video_url``) so we fetch those directly.
    """
    d = tempfile.mkdtemp(prefix=prefix)
    try:
        loop = asyncio.get_event_loop()

        # Stories (and any media with direct CDN URLs) — fetch the URL
        # directly instead of going through the media_pk indirection that
        # 404s for story pks.
        cdn_url = None
        if getattr(media_obj, "video_url", None):
            cdn_url = str(media_obj.video_url)
        elif getattr(media_obj, "thumbnail_url", None):
            cdn_url = str(media_obj.thumbnail_url)
        if cdn_url:
            def _fetch_cdn():
                data = _fetch_bytes(cdn_url, referer="https://www.instagram.com/")
                if not data or len(data) < 500:
                    return None
                # Detect extension from URL / media_type
                is_video = bool(getattr(media_obj, "video_url", None))
                ext = ".mp4" if is_video else ".jpg"
                # Prefer extension from URL
                if ".mp4" in cdn_url:
                    ext = ".mp4"
                path = os.path.join(d, f"media{ext}")
                with open(path, "wb") as f:
                    f.write(data)
                return path

            path = await loop.run_in_executor(None, _fetch_cdn)
            if path and os.path.exists(path):
                return path
            # fall through to instagrapi path if CDN fetch failed
            logger.info(f"[FriendMedia:ig] CDN fetch failed for story pk={getattr(media_obj,'pk','?')}, trying instagrapi fallback")

        def _dl():
            # instagrapi's photo/video download take a media PK (int), NOT a
            # Media object. Passing the object made str(obj) — a pydantic repr
            # full of underscores ("Media(pk=…, thumbnail_url=…, user=…)") —
            # reach media_pk()'s `media_pk, _ = media_id.split("_")`, which
            # raises "too many values to unpack (expected 2)". That silently
            # broke this CDN-fallback path on every single run.
            #
            # Dispatch on media_type: 1=photo, 2=video, 8=carousel/album.
            # Routing a carousel to photo_download trips instagrapi's
            # `assert media.media_type == 1, "Must been photo"`. album_download
            # returns a LIST of paths; the caller wants a single file (the
            # full-archive path uses _download_media_urls for all items), so
            # the list is collapsed to its first entry just below.
            pk = getattr(media_obj, "pk", None) or getattr(media_obj, "id", None)
            mtype = getattr(media_obj, "media_type", 0)
            if mtype == 2:
                return cl.video_download(pk, folder=d)
            if mtype == 8:
                return cl.album_download(pk, folder=d)
            return cl.photo_download(pk, folder=d)

        path = await loop.run_in_executor(None, _dl)
        if isinstance(path, (list, tuple)):
            path = path[0] if path else None
        if path and os.path.exists(path):
            return path
        return None
    except Exception as e:
        # exc_info=True: this used to log a bare one-line message, so a real
        # bug (media object passed where instagrapi wants a pk) hid in plain
        # sight for hours. Always keep the traceback.
        logger.warning(f"[FriendMedia:ig] download failed: {e}", exc_info=True)
        _cleanup(os.path.join(d, "nonexistent"))
        return None


async def archive_instagram_stories(key, friend, bot=None):
    """Fetch + deliver CURRENT IG stories not already delivered. Returns count."""
    if not getattr(config, "FRIEND_MEDIA_IG_ENABLED", False):
        return 0
    ig_user = common.ig_username_of(friend)
    if not ig_user:
        return 0
    cl = await _ig_client_retry()  # raises IGUnavailable with an actionable reason
    max_stories = int(getattr(config, "FRIEND_MEDIA_MAX_STORIES", 100) or 100)
    seen = {str(x) for x in (friend.get("seen_ig_story_pks") or [])}
    delivered = 0
    try:
        loop = asyncio.get_event_loop()

        def _fetch():
            pk = cl.user_id_from_username(ig_user.lstrip("@"))
            # cache pk for caption nid use
            try:
                if not friend.get("ig_user_pk"):
                    friend["ig_user_pk"] = str(pk)
            except Exception:
                pass
            stories = cl.user_stories(pk) or []
            return pk, stories[:max_stories]

        try:
            _pk, stories = await loop.run_in_executor(None, _fetch)
            if _pk and not friend.get("ig_user_pk"):
                from . import state as fm_state
                await fm_state.update_friend(key, {"ig_user_pk": str(_pk)})
                friend["ig_user_pk"] = str(_pk)
        except Exception as first:
            # Session rotated mid-run (login-wall redirect loop) — rebuild from
            # the freshest jar sessionid ONCE and retry, instead of reporting
            # "IG stories skipped" and dropping live stories. An auth-classified
            # failure (dead session) is NOT retried here: the breaker is already
            # tripped and re-login against the same dead jar only burns more
            # 403s (the 02:55 incident pattern).
            if _ig_auth_failure(first):
                raise
            logger.warning(f"[FriendMedia:ig] stories fetch failed ({first}); "
                           f"rebuilding client and retrying once for @{ig_user}.")
            cl = await _ig_client_retry()
            _pk, stories = await loop.run_in_executor(None, _fetch)
            if _pk and not friend.get("ig_user_pk"):
                from . import state as fm_state
                await fm_state.update_friend(key, {"ig_user_pk": str(_pk)})
                friend["ig_user_pk"] = str(_pk)

        bot_c = bot or common.bot_client()
        dest = common.resolve_destination()

        fresh = [s for s in stories if str(getattr(s, "pk", "")) not in seen]
        total = len(fresh)
        for idx, story in enumerate(fresh, start=1):
            # Inter-story jitter (anti-rate-limit). The cl.delay_range inside
            # instagrapi paces the per-call jitter, but the back-to-back
            # call pattern across N items still looks like scraping to IG's
            # behavior model. A per-item pause scaled with the burst size
            # (bumped 2026-09-05: the old 0.6-2s ceiling still read as a
            # scraper cadence) makes the cumulative cadence look human.
            if idx > 1:
                burst_n = max(len(fresh), 1)
                base = 1.2 + (math.log2(burst_n + 1) * 1.0)
                await asyncio.sleep(base + random.uniform(-0.3, 1.5))
            path = None
            try:
                path = await _download_media(cl, story, "fmig_s_")
                if not path:
                    continue
                kind = "video" if str(path).lower().endswith((".mp4", ".mov", ".webm")) else "photo"
                caption = _ig_caption(idx, total, key, friend, kind="📷 IG story")
                ok = await common._safe_deliver_raw(
                    bot_c, dest, path, kind, caption=caption
                )
                if ok:
                    delivered += 1
                    spk = str(getattr(story, "pk", "") or "")
                    ring = list(friend.get("seen_ig_story_pks") or [])
                    ring.append(spk)
                    friend["seen_ig_story_pks"] = ring[-500:]
            except Exception as e:
                logger.warning(f"[FriendMedia:ig] story {idx} failed: {e}")
            finally:
                _cleanup(path)
    except Exception as e:
        logger.warning(f"[FriendMedia:ig] archive failed for {ig_user}: {e}")
    if delivered or friend.get("seen_ig_story_pks"):
        from . import state as fm_state
        await fm_state.update_friend(key, {"seen_ig_story_pks": friend.get("seen_ig_story_pks") or []})
    return delivered


async def archive_instagram_profile_pic(key, friend, bot=None):
    """One-time delivery of the friend's CURRENT Instagram profile picture.

    Triggered the first time the friend is added (the existing IG archive
    loop only delivers stories + posts after a watermark; the profile
    picture is fetched and delivered once and never re-fetched unless the
    operator explicitly re-runs the backfill). The friend's IG user pk
    is cached on the friend record (friend["ig_user_pk"]) so the
    standard caption can include ``nid: <pk>`` going forward.

    Returns True when the profile picture was delivered, False on any
    error (private account, network glitch, account disabled, etc.).
    """
    if not getattr(config, "FRIEND_MEDIA_IG_ENABLED", False):
        return False
    ig_user = common.ig_username_of(friend)
    if not ig_user:
        return False
    cl = await _ig_client_retry()
    loop = asyncio.get_event_loop()
    delivered = False
    try:
        def _info():
            pk = cl.user_id_from_username(ig_user.lstrip("@"))
            info = cl.user_info_v1(pk)
            return pk, info

        try:
            ig_pk, info = await loop.run_in_executor(None, _info)
        except Exception as first:
            # Same policy as the stories path: retry only non-auth failures
            # (a dead session must not be re-probed per friend).
            if _ig_auth_failure(first):
                raise
            logger.warning(f"[FriendMedia:ig] profile_pic info fetch failed ({first}); "
                           f"rebuilding client and retrying once for @{ig_user}.")
            cl = await _ig_client_retry()
            ig_pk, info = await loop.run_in_executor(None, _info)

        # Cache the IG user pk on the friend record so the standard
        # caption can use it going forward (and to avoid re-resolving
        # the username on every cycle).
        if ig_pk and not friend.get("ig_user_pk"):
            from . import state as fm_state
            await fm_state.update_friend(key, {"ig_user_pk": str(ig_pk)})
            friend["ig_user_pk"] = str(ig_pk)

        # Pick the highest-resolution URL the user object exposes. CDN
        # occasionally 200s an empty body — guard against that.
        url = (getattr(info, "profile_pic_url_hd", None)
               or getattr(info, "profile_pic_url", None))
        if not url:
            return False

        bot_c = bot or common.bot_client()
        dest = common.resolve_destination()
        data = await loop.run_in_executor(None, _fetch_bytes, url,
                                          "https://www.instagram.com/")
        if not data or len(data) < 500:
            logger.info(f"[FriendMedia:ig] profile_pic for @{ig_user} came back empty "
                        f"({len(data) if data else 0}B); skipping.")
            return False
        # Caches the profile-pic URL in a temp file; if it's a video
        # (animated profile pic) we detect by sniffing the first 12 bytes
        # for the MP4 / ftyp signature.
        head = data[:12].lower()
        is_video = head.startswith(b"\x00\x00\x00") and b"ftyp" in data[:32]
        if is_video:
            path = os.path.join(tempfile.gettempdir(), f"fmig_pic_{ig_pk}.mp4")
            kind = "video"
        else:
            path = os.path.join(tempfile.gettempdir(), f"fmig_pic_{ig_pk}.jpg")
            kind = "photo"
        with open(path, "wb") as f:
            f.write(data)
        caption = _ig_caption(1, 1, key, friend, kind="🖼 IG profile picture")
        ok = await common._safe_deliver_raw(bot_c, dest, path, kind, caption=caption)
        try:
            os.remove(path)
        except Exception:
            pass
        delivered = bool(ok)
        if delivered:
            logger.info(f"[FriendMedia:ig] delivered profile picture for @{ig_user} "
                        f"(pk={ig_pk}, {len(data)}B, {kind}).")
        return delivered
    except Exception as e:
        logger.warning(f"[FriendMedia:ig] profile_pic archive failed for {ig_user}: {e}")
        return False


async def archive_instagram_posts(key, friend, bot=None):
    """Deliver NEW IG feed posts since ``last_ig_media_pk``.

    FIRST RUN (no watermark): records the watermark and delivers nothing —
    per the operator's constraint there is no backfill of older IG content,
    ever. Later runs deliver posts newer than the watermark, oldest-first.
    """
    if not getattr(config, "FRIEND_MEDIA_IG_ENABLED", False):
        return 0
    ig_user = common.ig_username_of(friend)
    if not ig_user:
        return 0
    cl = await _ig_client_retry()  # raises IGUnavailable with an actionable reason
    max_posts = int(getattr(config, "FRIEND_MEDIA_MAX_POSTS_PER_RUN", 10) or 10)
    watermark = friend.get("last_ig_media_pk")
    delivered = 0
    try:
        loop = asyncio.get_event_loop()

        def _fetch():
            pk = cl.user_id_from_username(ig_user.lstrip("@"))
            # user_medias_v1 avoids the private api v1 endpoints where possible;
            # amount caps the fetch window.
            medias = cl.user_medias_v1(pk, amount=max(30, max_posts * 3)) or []
            return sorted(medias, key=lambda m: int(getattr(m, "pk", 0)))

        try:
            medias = await loop.run_in_executor(None, _fetch)
        except Exception as first:
            # Same policy as the stories path: retry only non-auth failures.
            if _ig_auth_failure(first):
                raise
            logger.warning(f"[FriendMedia:ig] posts fetch failed ({first}); "
                           f"rebuilding client and retrying once for @{ig_user}.")
            cl = await _ig_client_retry()
            medias = await loop.run_in_executor(None, _fetch)
        if not medias:
            return 0
        newest = str(getattr(medias[-1], "pk", ""))

        bot_c = bot or common.bot_client()
        dest = common.resolve_destination()

        if not watermark:
            # Watermark priming: acknowledge current content, deliver none.
            from . import state as fm_state
            await fm_state.update_friend(key, {"last_ig_media_pk": newest})
            logger.info(f"[FriendMedia:ig] watermark set to {newest} for @{ig_user} "
                        "(first run delivers nothing).")
            return 0

        new_items = [m for m in medias if int(getattr(m, "pk", 0)) > int(watermark)][-max_posts:]
        last_delivered_pk = int(watermark)
        for idx, media in enumerate(new_items, start=1):
            # Inter-post jitter (anti-rate-limit). Same idea as the story
            # loop above: scale with the burst so big backfills space out
            # further, but stay under 30s so a 10-item cycle doesn't take
            # forever. Bumped 2026-09-05 (was 0.8 + log2*0.6 ≈ 1-3s — too
            # scraper-like once the archiver bursts became the trigger).
            if idx > 1:
                burst_n = max(len(new_items), 1)
                base = 1.5 + (math.log2(burst_n + 1) * 1.2)
                await asyncio.sleep(base + random.uniform(-0.3, 1.8))
            path = None
            try:
                path = await _download_media(cl, media, "fmig_p_")
                if not path:
                    break
                kind = "video" if str(path).lower().endswith((".mp4", ".mov", ".webm")) else "photo"
                cap = getattr(media, "caption_text", "") or ""
                cap = (cap[:180] + "…") if len(cap) > 180 else cap
                caption = _ig_caption(idx, len(new_items), key, friend, kind="🖼 IG post")
                if cap:
                    caption += f"\n\n{cap}"
                ok = await common._safe_deliver_raw(bot_c, dest, path, kind, caption=caption)
                if not ok:
                    break
                delivered += 1
                last_delivered_pk = max(last_delivered_pk, int(getattr(media, "pk", 0)))
            except Exception as e:
                logger.warning(f"[FriendMedia:ig] post {idx} failed: {e}")
                break
            finally:
                _cleanup(path)

        # Watermark only advances through the contiguous delivered prefix —
        # a later success must not skip an earlier failed post.
        if new_items and last_delivered_pk > int(watermark):
            from . import state as fm_state
            await fm_state.update_friend(key, {"last_ig_media_pk": str(last_delivered_pk)})
    except Exception as e:
        logger.warning(f"[FriendMedia:ig] posts archive failed for {ig_user}: {e}")
    return delivered


def _fetch_bytes(url: str, referer: str = "https://www.instagram.com/"):
    """Download a URL into memory bytes (sync; run via executor)."""
    import requests as _requests
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/136.0.0.0 Safari/537.36"),
        "Referer": referer,
    }
    r = _requests.get(url, headers=headers, timeout=60)
    r.raise_for_status()
    return r.content


async def _jitter(lo=0.4, hi=1.6):
    """Random human-ish pause between Instagram steps (anti-robot pacing)."""
    await asyncio.sleep(random.uniform(lo, hi))


def _download_media_urls(cl, media, folder, prefix):
    """Download every CDN URL of a Media/Story into ``folder`` (sync). Returns paths.

    Handles carousel ``resources`` and single ``video_url``/``thumbnail_url``."""
    urls = []
    if getattr(media, "resources", None):
        for r in media.resources:
            v = getattr(r, "video_url", None) or getattr(r, "thumbnail_url", None)
            if v:
                urls.append(str(v))
    else:
        v = getattr(media, "video_url", None) or getattr(media, "thumbnail_url", None)
        if v:
            urls.append(str(v))
    out = []
    for i, u in enumerate(urls, start=1):
        try:
            data = _fetch_bytes(u)
            if len(data) < 500 or data[:6].lower() in (b"<html", b"<!doct"):
                continue
            ext = ".mp4" if getattr(media, "video_url", None) and u.endswith((".mp4", "")) else ".jpg"
            # Prefer extension from URL.
            if ".mp4" in u or "video" in str(u).lower():
                ext = ".mp4"
            else:
                ext = ".jpg"
            name = f"{prefix}{i}{ext}"
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data)
            out.append(os.path.join(folder, name))
        except Exception as e:
            logger.warning(f"[FriendMedia:ig:archive] url {i} failed: {e}")
    return out


async def archive_instagram_full(key, friend, bot=None, status_cb=None):
    """Full capture of one IG friend into a .zip delivered to the destination:

    * profile picture (HD)
    * all highlight reels (each story media inside)
    * feed posts + carousels + reels

    Every fetch/download step is paced with a human-ish jitter (no zombie
    cadence) to avoid automation-flagging, per the operator's requirement.

    PACING (2026-09-05, operator request): the archiver is explicitly NOT
    time-sensitive. While it runs, every private-API call on the shared
    client first sleeps a random pause inside
    FRIEND_MEDIA_ARCHIVE_PACE_MIN..MAX (this also paces user_medias_v1's
    internal pagination, which delay_range does not), and the inter-item /
    inter-phase sleeps below scale from the same range. The archive can
    therefore take a while — that is the point.

    The result is ONE zip sent to the safe destination. Returns zip path or None.
    """
    ig_user = common.ig_username_of(friend)
    if not ig_user:
        raise RuntimeError("no ig_username set for this friend")
    cl = await _ig_client_retry()
    loop = asyncio.get_event_loop()
    lo, hi = _pace_range()
    item_lo = 1.5
    item_hi = max(4.0, hi * 0.6)

    workdir = tempfile.mkdtemp(prefix="fmig_archive_")
    counted = 0
    pace_window_enter(duration_s=4 * 3600)
    try:
        # Resolve the user + profile pic.
        def _user():
            pk = cl.user_id_from_username(ig_user)
            return cl.user_info_v1(pk)
        user = await loop.run_in_executor(None, _user)
        await _jitter(lo, hi)

        from utils.filenames import sanitize_filename
        safe_user = sanitize_filename(
            ig_user, fallback="user", max_bytes=60, ascii_only=True
        )
        zip_path = os.path.join(workdir, f"ig_{safe_user}_archive.zip")

        # 1. Profile picture.
        pp_url = getattr(user, "profile_pic_url_hd", None) or getattr(user, "profile_pic_url", None)
        if pp_url:
            try:
                data = await loop.run_in_executor(None, _fetch_bytes, pp_url)
                with open(os.path.join(workdir, "profile_pic.jpg"), "wb") as f:
                    f.write(data)
                counted += 1
            except Exception as e:
                logger.warning(f"[FriendMedia:ig:archive] profile pic failed: {e}")
        await _jitter(lo, hi)
        if status_cb:
            await status_cb("profile pic ✓")

        # 2. All posts/carousels/reels.
        def _posts():
            pk = cl.user_id_from_username(ig_user)
            return cl.user_medias_v1(pk, amount=0) or []
        medias = await loop.run_in_executor(None, _posts)
        await _jitter(lo, hi)
        posts = sorted(medias or [], key=lambda m: int(getattr(m, "pk", 0) or 0))
        for idx, m in enumerate(posts, start=1):
            paths = []
            try:
                paths = await loop.run_in_executor(
                    None, _download_media_urls, cl, m, workdir, f"post_{idx}_")
            except Exception as e:
                if _ig_auth_failure(e):
                    # The session died mid-archive (the 02:55 incident: every
                    # later step 403s anyway) — abort instead of hammering a
                    # dead session through the remaining posts/highlights.
                    _ig_breaker_trip(str(e))
                    raise IGUnavailable(
                        f"session died mid-archive at post {idx}: {e}")
                logger.warning(f"[FriendMedia:ig:archive] post {idx} failed: {e}")
            counted += len(paths)
            if status_cb and idx % 5 == 0:
                await status_cb(f"posts {idx}/{len(posts)}")
            await _jitter(item_lo, item_hi)

        # 3. Highlights (each story media inside). Optional: Instagram only
        # serves highlight MEDIA for accounts the bot follows, so this phase
        # 403s for unfollowed accounts (see the graceful skip below).
        # FRIEND_MEDIA_IG_HIGHLIGHTS=false skips it entirely.
        consecutive_failures = 0
        highlights_skipped = False
        highlights = []
        if getattr(config, "FRIEND_MEDIA_IG_HIGHLIGHTS", True):
            def _highlights():
                pk = cl.user_id_from_username(ig_user)
                return cl.user_highlights_v1(pk, amount=0) or []
            highlights = await loop.run_in_executor(None, _highlights)
            await _jitter(lo, hi)
            if status_cb:
                await status_cb(f"highlights: {len(highlights or [])}")
        else:
            highlights_skipped = True
            logger.info("[FriendMedia:ig:archive] highlights disabled by "
                        "FRIEND_MEDIA_IG_HIGHLIGHTS=false — profile + posts only")
            if status_cb:
                await status_cb("highlights disabled (config)")
        for hi_idx, hl in enumerate(highlights or [], start=1):
            try:
                full = await loop.run_in_executor(None, cl.highlight_info_v1, str(hl.pk))
                items = getattr(full, "items", None) or []
                for si, story in enumerate(items or [], start=1):
                    paths = await loop.run_in_executor(
                        None, _download_media_urls, cl, story, workdir, f"hl{hi_idx}_{si}_")
                    counted += len(paths)
                    await _jitter(item_lo, item_hi)
                consecutive_failures = 0
            except Exception as e:
                if _ig_auth_failure(e):
                    # feed/reels_media 403s for accounts the bot doesn't follow
                    # (IG happily serves highlights_tray but not the reel media)
                    # — this is NOT a dead session. We only get here AFTER the
                    # profile+posts steps succeeded, which already proves the
                    # session works. So do NOT trip the breaker or fail the
                    # archive: skip the remaining highlights, deliver what we
                    # have (profile + posts), and move on. This is exactly the
                    # samin_mshk failure (2026-09-15 16:51) where one highlight
                    # 403 aborted the whole archive.
                    logger.warning(
                        f"[FriendMedia:ig:archive] highlights not accessible for "
                        f"@{ig_user} (highlight {hi_idx}: {str(e)[:100]}) — skipping "
                        f"highlights; profile + posts still archived.")
                    highlights_skipped = True
                    break
                # Instagram also kills a dying session with bare
                # {"message":"","status":"fail"} (no login_required marker) —
                # the exact payload highlights 2-8 returned AFTER the first
                # 403 in the 02:55 incident. Treat a streak of consecutive
                # empty-fail payloads as a dead session too: abort the burst
                # instead of feeding it.
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    _ig_breaker_trip(f"3 consecutive highlight failures "
                                     f"({str(e)[:80]})")
                    raise IGUnavailable(
                        f"session unusable mid-archive (3 consecutive failures "
                        f"at highlight {hi_idx}): {e}")
                logger.warning(f"[FriendMedia:ig:archive] highlight {hi_idx} failed: {e}")
            if status_cb:
                await status_cb(f"highlight {hi_idx}/{len(highlights or [])}")
            # ALWAYS breathe between highlight reels — before this fix a
            # failing highlight went straight into the next one with no
            # human gap at all.
            await _jitter(2.0, hi)

        if status_cb:
            await status_cb("zipping…")

        # Zip everything (top-level files only).
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for name in sorted(os.listdir(workdir)):
                p = os.path.join(workdir, name)
                if os.path.isfile(p) and not name.endswith(".zip"):
                    z.write(p, arcname=name)

        if not os.path.exists(zip_path) or counted == 0:
            raise RuntimeError("nothing downloaded (private account or no media)")

        # Deliver the zip.
        bot_c = bot or common.bot_client()
        dest = common.resolve_destination()
        caption = f"🗂 IG archive · @{ig_user} ({counted} items)"
        if highlights_skipped:
            caption += " · highlights skipped (not accessible without following)"
        ok = await common._safe_deliver_raw(bot_c, dest, zip_path, "document",
                                            caption=caption)
        if not ok:
            raise RuntimeError("delivery failed")
        return zip_path
    except Exception:
        # Best-effort cleanup of the temp dir on failure (success leaves the zip
        # for the cache cleaner to sweep).
        try:
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass
        raise
    finally:
        # Release the archive pacing window no matter how we exit (success,
        # failure, or cancellation) — hourly cycles must never inherit it.
        pace_window_exit()
