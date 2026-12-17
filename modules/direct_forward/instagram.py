"""
Instagram DM worker (instagrapi) for direct-forward.

Mirrors the original modules/direct_forward.py Instagram worker exactly.
"""

import asyncio
import logging
import os
import random
import re
import time

import config
from utils import cookie_history
from utils import ig_anti_detect
from utils import ig_session_guard
from utils.netscape import parse_cookie_line
from utils.shared import wait_if_stopped, mark_worker_alive

from .state import (
    _load_state, _state_save_owned, _get_pair,
    _set_pair, _pending_pairs, _activity_stamp, _cursor,
    _bump_cursor,
)
from .common import (
    URL_RE, IG_POST_RE, _compose_caption,
    _send_followups, _download_and_deliver, _enqueue_relay, _await_relays, _fetch_bytes,
    _video_upload_kwargs, _header_lines,
)

logger = logging.getLogger(__name__)

_uid_cache: dict[str, str] = {}
_ig_api_lock = asyncio.Lock()   # serialize instagrapi calls across executor runs

# The ONE authenticated instagrapi client, shared with the Telegram direct-link
# handler so an Instagram link can be delivered natively (highest quality, no
# format selection, no yt-dlp). Set only after a successful login; cleared on
# pause/worker exit. `get_live_client()` refuses while the session-dead latch is
# armed, so a dead session can never be used by the link path.
_LIVE_CLIENT = None


def get_live_client():
    """Return the shared authenticated IG client, or None when unavailable."""
    if not getattr(config, "IG_AUTH_ENABLED", True):
        return None
    if ig_session_guard.is_dead():
        return None
    return _LIVE_CLIENT


def _set_live_client(cl) -> None:
    global _LIVE_CLIENT
    _LIVE_CLIENT = cl


# -------------------------------------------------------------------------
# IG DM item resolution — over the RAW direct_v2/threads payload.
#
# We deliberately do NOT use instagrapi's typed `direct_messages()` here: its
# DirectMessage model *drops* fields that matter for shares — notably
# ``original_media_igid`` (the story/post's media pk on photo shares) and
# ``auxiliary_text`` ("Sent @user's story highlight"). The raw dicts keep
# everything, so every item type can be resolved.
# -------------------------------------------------------------------------

def _ig_raw_xma_entries(item: dict) -> list[dict]:
    """Collect XMA share-entry dicts from a raw DM item, whatever key they sit
    under (``xma_share``, ``xma_story_share``, ``xma_media_share``, ...) —
    Instagram renames these between app versions and instagrapi versions."""
    entries: list[dict] = []
    for v in (item or {}).values():
        if isinstance(v, list):
            for e in v:
                if isinstance(e, dict) and any(
                        k in e for k in ("preview_url", "video_url", "target_url",
                                         "header_title_text", "xma_layout_type")):
                    entries.append(e)
        elif isinstance(v, dict) and any(
                k in v for k in ("preview_url", "video_url", "target_url")):
            entries.append(v)
    return entries


def _ig_resolve_raw(item: dict) -> dict | None:
    """Normalize one raw DM item into a relayable form:
      {"kind": "url",       url, author, preview, body}   — share with a link (XMA/legacy)
      {"kind": "ig_pk",     pk, author, preview}          — share identified only by media pk (photo stories/highlights)
      {"kind": "attachment", url, is_photo}               — photo/video uploaded straight into the chat
      {"kind": "text_urls", urls}                         — plain text containing links
    Returns None when the item carries nothing relayable."""
    item_type = (item.get("item_type") or "").lower()

    # 1) XMA containers (modern clips & post/story shares)
    entries = _ig_raw_xma_entries(item)
    for e in entries:
        link = e.get("video_url") or e.get("target_url")
        if link and "instagram.com" in str(link):
            m = IG_POST_RE.search(str(link))
            if m:
                return {"kind": "url",
                        "url": f"https://www.{m.group(1).rstrip('/')}/",
                        "author": e.get("header_title_text"),
                        "preview": e.get("preview_url"),
                        "body": e.get("title") or e.get("title_text") or ""}
        if link:
            # Deep links (instagram://media?id=<pk>) carry no web path; resolve
            # them by pk so post/profile shares still relay.
            dm = re.search(r"[?&]id=(\d+)", str(link))
            if dm:
                return {"kind": "ig_pk", "pk": int(dm.group(1)),
                        "author": e.get("header_title_text"),
                        "preview": e.get("preview_url")}

    # 2) Story/highlight shares and pk-only items: original_media_igid points
    #    at the underlying media (works for expired stories inside highlights).
    pk = item.get("original_media_igid")
    if pk:
        author = None
        aux = item.get("auxiliary_text") or ""
        am = re.search(r"@([A-Za-z0-9_.]+)", aux)
        if am:
            author = am.group(1)
        if not author and entries:
            author = entries[0].get("header_title_text")
        return {"kind": "ig_pk", "pk": int(pk), "author": author,
                "preview": entries[0].get("preview_url") if entries else None}

    # 3) Direct media attachment (photo / video uploaded into the chat)
    media = item.get("media") or item.get("visual_media")
    if isinstance(media, dict):
        video_url = media.get("video_url")
        # Highest-quality video rendition when the payload lists several.
        versions = media.get("video_versions") or []
        if versions:
            try:
                best = max(versions, key=lambda v: int(v.get("width", 0)) * int(v.get("height", 0)))
                video_url = best.get("url") or video_url
            except Exception:
                pass
        img = None
        iv = media.get("image_versions2")
        if isinstance(iv, dict):
            cands = iv.get("candidates") or []
            if cands:
                img = cands[0].get("url")
        src = video_url or media.get("thumbnail_url") or img
        if src:
            return {"kind": "attachment", "url": src, "is_photo": not bool(video_url)}

    # 4) Classic share containers (older app versions)
    for key in ("reel_share", "media_share", "felix_share", "clip"):
        payload = item.get(key)
        if not isinstance(payload, dict):
            continue
        md = payload.get("media") or payload.get("clip") or payload
        if not isinstance(md, dict):
            continue
        code = md.get("code")
        pk2 = md.get("pk") or md.get("id")
        user = md.get("user") or {}
        author = user.get("username") if isinstance(user, dict) else None
        if code:
            # ``reel`` only for clips; a photo/carousel post is ``/p/<code>``.
            seg = "reel" if md.get("product_type") == "clips" else "p"
            return {"kind": "url", "url": f"https://www.instagram.com/{seg}/{code}/",
                    "author": author, "preview": None,
                    "body": (md.get("caption") or {}).get("text", "") if isinstance(md.get("caption"), dict) else ""}
        if pk2:
            return {"kind": "ig_pk", "pk": int(pk2), "author": author, "preview": None}

    # 5) Plain text with links
    text = item.get("text") or ""
    urls = URL_RE.findall(text)
    if urls:
        return {"kind": "text_urls", "urls": urls}
    return None


# Instagram media shortcodes are a base64 (64-symbol) encoding of the numeric
# media pk. Decoding locally avoids instagrapi's PUBLIC web client entirely —
# in 2.x that client advertises a 2017 desktop Safari UA (and a hardcoded iOS
# UA for doc_id GraphQL), i.e. a second identity on the same session.
_SHORTCODE_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _shortcode_to_pk(code: str) -> int:
    pk = 0
    for ch in code:
        idx = _SHORTCODE_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError(f"invalid Instagram shortcode character: {ch!r}")
        pk = pk * 64 + idx
    return pk


def _ig_pk_from_url(cl, url: str) -> int:
    """Extract the media pk from an Instagram URL WITHOUT a public web request.

    /p/, /reel/, /reels/ and /tv/ shortcodes decode locally; story URLs already
    carry the numeric pk; instagram://media?id= too. Only opaque /share/...
    redirect links need instagrapi's public resolver (one request, with the
    coherent public UA/transport installed by ``apply_identity``).
    """
    url = str(url or "")
    m = re.search(r"[?&]id=(\d+)", url)
    if m:
        return int(m.group(1))
    story = re.search(r"instagram\.com/stories/[^/]+/(\d+)", url)
    if story:
        return int(story.group(1))
    m = re.search(
        r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    if m:
        return _shortcode_to_pk(m.group(1))
    if "/share/" in url:
        if ig_anti_detect.public_soft_block_active():
            raise RuntimeError(
                "IG public-web soft-block cooldown active; skipping the /share/ "
                "resolver for this cycle")
        try:
            pk = int(cl.media_pk_from_url(url))
        except Exception as e:
            if "JSONDecode" in type(e).__name__ or "Expecting value" in str(e):
                ig_anti_detect.record_public_soft_block()
            raise
        ig_anti_detect.record_public_success()
        return pk
    raise ValueError(f"could not extract an Instagram media pk from {url!r}")


async def _ig_native_deliver_once(bot_client, chat_id, cl, pk: int,
                                  header_lines: list[str], body: str,
                                  url: str | None = None,
                                  allow_clips: bool = False,
                                  reply_to_message_id: int | None = None,
                                  sender_label: str | None = None) -> bool:
    """Deliver one Instagram post/story natively through the logged-in
    instagrapi session — photo posts and carousels reliably break yt-dlp's
    extractor ('No video formats found'), so photos/albums download straight
    from the CDN here. Returns False (so the caller can fall back to yt-dlp)
    when the media is actually a reel (clips product type) and *allow_clips*
    is False.

    ``allow_clips=True`` delivers reels too. Since 2026-11-10 this is the
    PRIMARY reel path in the DM relay (the extractor picks the largest
    ``video_versions`` rendition, so quality is preserved and no yt-dlp web
    transport is used). It also handles audience-restricted media that
    Instagram's WEB endpoint refuses even for accounts that can watch it in the
    app, while the app API serves it fine. Historically this function returned
    False for clips, so the "trying native" fallback was a no-op for reels and
    every such reel degraded to a preview image even while the session was
    healthy (2026-09-04)."""
    loop = asyncio.get_event_loop()
    try:
        async with _ig_api_lock:
            media = await loop.run_in_executor(None, cl.media_info, pk)
    except Exception as e:
        # Story media objects route through instagrapi's ``user_stream_by_id_v1``,
        # which is session-gated: if Instagram rotated the sessionid mid-run (the
        # account is still flagged after the recent checkpoint), ``media_info``
        # raises LoginRequired and the story is silently lost. Re-login once from
        # the freshest jar sessionid and retry before giving up.
        if type(e).__name__ == "LoginRequired":
            logger.warning(f"[DirectForward/IG] media_info for {pk} hit LoginRequired — "
                           f"session dead, NOT re-logging (by design). Skipping item.")
            raise
        else:
            raise

    mt = getattr(media, "media_type", None)        # 1=photo, 2=video, 8=album
    product_type = getattr(media, "product_type", None)

    user = getattr(media, "user", None)
    if user is not None and getattr(user, "username", None):
        if not sender_label:
            sender_label = (header_lines[0].split(" from ", 1)[-1]
                            if header_lines and " from " in header_lines[0]
                            else "paired contact")
        if not url:
            code = getattr(media, "code", None)
            if code:
                seg = "reel" if product_type == "clips" else "p"
                url = f"https://www.instagram.com/{seg}/{code}/"
            else:
                url = f"https://www.instagram.com/stories/{user.username}/{pk}/"
        header_lines = _header_lines("Instagram", sender_label, user.username,
                                     str(getattr(user, "pk", "")), url)
        body = getattr(media, "caption_text", None) or body
    if mt == 2 and product_type == "clips" and not allow_clips:
        return False  # reel: yt-dlp handles quality/merge properly

    targets: list[tuple[str, bool]] = []           # (cdn_url, is_video)
    if mt == 8 and getattr(media, "resources", None):
        for r in media.resources[:10]:             # Telegram media groups cap at 10
            v = getattr(r, "video_url", None) or getattr(r, "thumbnail_url", None)
            if v:
                targets.append((str(v), bool(getattr(r, "video_url", None))))
    elif mt in (1, 2):
        v = getattr(media, "video_url", None) or getattr(media, "thumbnail_url", None)
        if v:
            targets.append((str(v), bool(getattr(media, "video_url", None))))
    if not targets:
        raise RuntimeError(f"IG media {pk}: no downloadable media version")

    caption, followups = _compose_caption(header_lines, body)
    os.makedirs("cache", exist_ok=True)
    files: list[tuple[str, bool]] = []
    try:
        for i, (src, is_video) in enumerate(targets):
            try:
                # Signed CDN URL — no session needed. With IG_CDN_DIRECT=true
                # (default) the big media download bypasses the residential
                # proxy; only the small API calls ride it.
                data = await loop.run_in_executor(
                    None, _fetch_bytes, src, "https://www.instagram.com/",
                    not bool(getattr(config, "IG_CDN_DIRECT", True)))
            except Exception as e:
                logger.warning(f"[DirectForward/IG] resource {i} download failed: {e} — skipping")
                continue
            # Guard against empty / interstitial-HTML payloads. Instagram's CDN
            # occasionally 200s a dead resource with an empty body or an HTML
            # error page; Telegram rejects those with [400 MEDIA_EMPTY], which
            # used to sink the ENTIRE carousel group.
            head = data[:256].lstrip().lower()
            if len(data) < 500 or head.startswith(b"<html") or head.startswith(b"<!doctype"):
                logger.warning(f"[DirectForward/IG] resource {i} invalid payload ({len(data)}B) — skipping")
                continue
            path = f"cache/df_native_{pk}_{i}{'.mp4' if is_video else '.jpg'}"
            with open(path, "wb") as f:
                f.write(data)
            files.append((path, is_video))
        if not files:
            raise RuntimeError(f"IG media {pk}: all {len(targets)} resource(s) were empty/invalid")
        sent_msg = None
        if len(files) == 1:
            path, is_video = files[0]
            if is_video:
                sent_msg = await bot_client.send_video(
                    chat_id=chat_id, video=path, caption=caption,
                    reply_to_message_id=reply_to_message_id,
                    **_video_upload_kwargs(path))
            else:
                sent_msg = await bot_client.send_photo(
                    chat_id=chat_id, photo=path, caption=caption,
                    reply_to_message_id=reply_to_message_id)
        else:
            from pyrogram.types import InputMediaPhoto, InputMediaVideo
            group = [
                (InputMediaVideo(p, caption=caption if j == 0 else "",
                                 **_video_upload_kwargs(p)) if is_video
                 else InputMediaPhoto(p, caption=caption if j == 0 else ""))
                for j, (p, is_video) in enumerate(files)
            ]
            try:
                sent = await bot_client.send_media_group(
                    chat_id=chat_id, media=group,
                    reply_to_message_id=reply_to_message_id)
                sent_msg = sent[0] if sent else None
            except Exception:
                # One corrupt item still inside the group can fail the whole
                # call (MEDIA_EMPTY). Send the survivors individually instead
                # of dropping the post entirely.
                sent_any = False
                for j, (p, is_video) in enumerate(files):
                    try:
                        if is_video:
                            m = await bot_client.send_video(
                                chat_id=chat_id, video=p,
                                caption=caption if not sent_any else "",
                                reply_to_message_id=reply_to_message_id,
                                **_video_upload_kwargs(p))
                        else:
                            m = await bot_client.send_photo(
                                chat_id=chat_id, photo=p,
                                caption=caption if not sent_any else "",
                                reply_to_message_id=reply_to_message_id)
                        if sent_msg is None:
                            sent_msg = m
                        sent_any = True
                    except Exception as e:
                        logger.warning(f"[DirectForward/IG] item {j} individual send failed: {e}")
                if not sent_any:
                    raise
        await _send_followups(bot_client, chat_id, followups,
                              reply_to_message_id=getattr(sent_msg, "id", None))
        note = " (reel)" if (mt == 2 and product_type == "clips") else ""
        logger.info(f"[DirectForward/IG] ✅ native relayed {url}{note} (media_type={mt}, {len(files)} file(s))")
        return True
    finally:
        for p, _f in files:
            for candidate in (p, f"{os.path.splitext(p)[0]}_thumb.jpg"):
                try:
                    os.remove(candidate)
                except Exception:
                    pass


async def deliver_instagram_link_native(bot_client, chat_id: int, url: str,
                                        reply_to_message_id: int | None = None) -> bool:
    """Deliver an Instagram URL through the live instagrapi client.

    Used by the Telegram direct-link handler. Instagram is instagrapi-only
    (2026-11-10): this is the ONLY path for an IG link, it picks the highest
    quality rendition automatically, and there is no format keyboard. Raises a
    clear error when the IG session is paused/dead — the caller must NOT fall
    back to yt-dlp.
    """
    cl = get_live_client()
    if cl is None:
        raise RuntimeError(
            "Instagram is not connected (paused or session dead). Upload a fresh "
            "igcookies.txt via Admin → 🍪 Cookie Jars → Instagram → ✏️ Replace.")
    loop = asyncio.get_event_loop()
    async with _ig_api_lock:
        try:
            pk = await loop.run_in_executor(None, _ig_pk_from_url, cl, url)
        except Exception as e:
            raise RuntimeError(f"could not resolve the Instagram media id: {e}") from e
    if not pk:
        raise RuntimeError("could not resolve the Instagram media id")
    header = ["📥 **Instagram** from your link", f"🔗 {url}"]
    return await _ig_native_deliver_once(
        bot_client, chat_id, cl, pk, header, "", url,
        allow_clips=True, reply_to_message_id=reply_to_message_id,
        sender_label="your link")


def _enqueue_ig_relay(queue, chat_id, bot_client, premium_client, cl,
                      url: str, header_lines: list[str], body: str,
                      preview_url: str | None):
    """Deliver one resolved Instagram link through instagrapi ONLY.

    Instagram is instagrapi-only (2026-11-10): posts, carousels, stories and
    reels all go through the authenticated app API (highest rendition, no
    format selection). yt-dlp is never called for an IG URL — if the native
    path fails the operator gets an error, not a second transport.
    """
    async def job():
        is_ig = "instagram.com" in url
        if is_ig:
            pk = None
            loop = asyncio.get_event_loop()
            async with _ig_api_lock:
                try:
                    pk = await loop.run_in_executor(None, _ig_pk_from_url, cl, url)
                except Exception as e:
                    logger.warning(f"[DirectForward/IG] could not resolve media pk for {url}: {e}")
            if not pk:
                await bot_client.send_message(
                    chat_id, f"❌ Instagram delivery failed: could not resolve the "
                             f"media id for {url}")
                return
            try:
                if await _ig_native_deliver_once(bot_client, chat_id, cl, pk,
                                                 header_lines, body, url,
                                                 allow_clips=True):
                    return
            except Exception as e:
                logger.warning(f"[DirectForward/IG] native delivery failed for {url}: {e}")
                try:
                    await bot_client.send_message(
                        chat_id, f"❌ Instagram delivery failed: {e}")
                except Exception:
                    pass
                return
            return
        # Only non-Instagram URLs can reach this (defensive; the caller routes
        # IG exclusively above).
        await _download_and_deliver(bot_client, premium_client, chat_id, url,
                                    header_lines, body, preview_url)
    return _enqueue_relay(queue, chat_id, job)


def _ig_resolve_user_id(cl, username: str) -> str | None:
    username = (username or "").lstrip("@")
    if not username:
        return None
    if username in _uid_cache:
        return _uid_cache[username]
    try:
        uid = str(cl.user_id_from_username(username))
        _uid_cache[username] = uid
        return uid
    except Exception:
        return None


def _ig_sessionid_from_jar() -> str | None:
    """Pull the ``sessionid`` cookie value out of the Instagram jar, so the DM
    client can bootstrap from the exact session yt-dlp already uses (and keeps
    fresh via write-back)."""
    jar = config.IG_COOKIES
    if not jar or not os.path.exists(jar):
        logger.warning(f"[DirectForward/IG] cookie jar missing (config.IG_COOKIES={jar!r}); "
                       f"no sessionid available.")
        return None
    try:
        with open(jar, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                parts = parse_cookie_line(raw)
                if parts is None:
                    continue
                if parts[5] == "sessionid" and parts[6]:
                    return parts[6]
        logger.warning(f"[DirectForward/IG] cookie jar {jar!r} has NO sessionid line.")
    except Exception as e:
        logger.warning(f"[DirectForward/IG] failed to read sessionid from {jar!r}: {e}")
    return None


def _ig_login(cl, log_prefix: str = "[DirectForward/IG]") -> None:
    """Authenticate the instagrapi client under the operator's hard rule:

    * while the persistent session-dead latch is armed, raise
      :class:`IGSessionDead` **without touching the network** (no
      ``account_info`` probe, no ``login_by_sessionid``);
    * a rejected persisted session whose sessionid is the SAME as the jar's
      means the jar's session is dead too: latch and stop. Do NOT "try the
      sessionid" — that fallback is what produced the 2026-11-09 10:53 second
      attempt and instagrapi's ``Exceeded 30 redirects`` ladder
      (``user_info_v1`` -> ``_user_short_from_private_stream`` ->
      ``user_short_gql``) against an already-rejected session;
    * a persisted session from an OLDER jar (different sessionid) is not proof
      of death: exactly ONE bootstrap login is allowed for the fresh session;
    * no persisted session at all: the same single bootstrap login;
    * an auth-classified bootstrap failure arms the latch and stops.

    There is deliberately NO username/password fallback: password login hammers
    ``accounts/login/`` and deepens Instagram's 429 rate-limit (the exact
    failure mode observed 2026-08-24..26). The operator disabled the password
    method entirely — a stale sessionid means "upload a fresh igcookies.txt and
    pass the checkpoint in the official app", never re-entering credentials.
    """
    actor = log_prefix.strip("[]")
    dead = ig_session_guard.read_latch()
    if dead:
        raise ig_session_guard.IGSessionDead(
            f"IG session latched dead ({dead.get('reason')}) — zero Instagram "
            f"traffic until a fresh igcookies.txt is uploaded")

    sessionid = _ig_sessionid_from_jar()
    if not sessionid:
        cookie_history.record(None, "ig_relogin_failed", platform="instagram",
                              actor=actor,
                              note="no sessionid in jar — upload a fresh igcookies.txt")
        raise RuntimeError(
            "No sessionid in igcookies.txt. Upload a fresh igcookies.txt "
            "(Admin → Cookies) — there is no password login fallback by design.")

    # One bootstrap at a time across both IG workers (DM + Friend Media), so a
    # fresh jar mints ONE Android device identity instead of one per worker.
    with ig_session_guard.bootstrap_lock():
        if ig_session_guard.read_latch():
            raise ig_session_guard.IGSessionDead(
                "IG session latched dead while waiting for the bootstrap lock")

        persisted = "direct_ig_session.json"
        if os.path.exists(persisted) and os.path.getsize(persisted) > 0:
            if not ig_session_guard.same_account_as_jar(persisted):
                # The persisted device identity belongs to a DIFFERENT account.
                # Reusing it would link the two accounts in Instagram's graph;
                # this account gets its own fresh device identity instead (a
                # one-time, expected change when switching accounts).
                logger.warning(f"{log_prefix} persisted device identity belongs to a "
                               f"different account — NOT reusing it; this account gets "
                               f"its own fresh device identity.")
            elif not ig_session_guard.persisted_matches_jar(persisted):
                # The persisted session belongs to an OLDER jar. Keep its DEVICE
                # identity (uuids/device_settings) — that is the ONE identity
                # this account must keep using — but do NOT probe the stale
                # session. login_by_sessionid below replaces its cookies with
                # the fresh sessionid. Probing the old session was one of the
                # extra touches the operator forbade.
                try:
                    cl.load_settings(persisted)
                    # load_settings/init() restores the file's stale geo; force
                    # the resolved (CZ) values back BEFORE any request.
                    ig_anti_detect.apply_identity(cl)
                    logger.info(f"{log_prefix} persisted session is from an older "
                                f"jar — keeping its device identity and "
                                f"bootstrapping the fresh sessionid (no probe).")
                except Exception as e:
                    logger.warning(f"{log_prefix} could not load the persisted "
                                   f"device identity ({e}); using a fresh one.")
            else:
                try:
                    cl.load_settings(persisted)
                    # load_settings/init() restores the file's stale geo; force
                    # the resolved (CZ) values back BEFORE any request.
                    ig_anti_detect.apply_identity(cl)
                    # Validate the persisted session WITHOUT calling login():
                    # instagrapi's login() demands both username+password, but a
                    # good persisted session needs neither — account_info()
                    # proves it's alive.
                    cl.account_info()
                    logger.info(f"{log_prefix} Resumed persisted direct session.")
                    cookie_history.record(None, "ig_login_ok", platform="instagram",
                                          actor=actor,
                                          note="resumed persisted direct_ig_session.json")
                    return
                except Exception as e:
                    if not ig_session_guard.is_auth_failure(e):
                        # Transient (timeout/network/5xx): do NOT burn a login
                        # attempt against Instagram for a blip.
                        raise
                    # The persisted device session and the jar carry the SAME
                    # sessionid. It was rejected; a login_by_sessionid retry
                    # would only replay the dead session. Latch and stop.
                    ig_session_guard.mark_dead(e, actor)
                    cookie_history.record(None, "ig_session_dead",
                                          platform="instagram", actor=actor,
                                          note=f"persisted+jar session rejected: {e}")
                    raise ig_session_guard.IGSessionDead(
                        f"IG session rejected ({e})") from e

        # Exactly ONE bootstrap login for this (fresh) sessionid.
        try:
            ok = cl.login_by_sessionid(sessionid)
        except Exception as e:
            if ig_session_guard.is_auth_failure(e):
                ig_session_guard.mark_dead(e, actor)
                cookie_history.record(None, "ig_session_dead", platform="instagram",
                                      actor=actor,
                                      note=f"bootstrap login rejected: {e}")
                raise ig_session_guard.IGSessionDead(
                    f"IG session rejected ({e})") from e
            raise
        if not ok:
            ig_session_guard.mark_dead("login_by_sessionid returned False", actor)
            raise ig_session_guard.IGSessionDead(
                "login_by_sessionid returned False (session rejected)")
        logger.info(f"{log_prefix} Logged in via sessionid from igcookies.txt.")
        # login_by_sessionid() calls init(), which can restore stale settings;
        # force the resolved geo + coherent public identity before any request.
        ig_anti_detect.apply_identity(cl)
        ig_session_guard.clear("bootstrap login succeeded")
        cookie_history.record(None, "ig_login_ok", platform="instagram",
                              actor=actor,
                              note="logged in via sessionid from igcookies.txt")
        # Persist the live session tokens Instagram just re-issued back into the
        # shared jar so it stays warm (instagrapi discards them).
        try:
            ig_anti_detect.write_back_session(cl, config.IG_COOKIES)
        except Exception as wb:
            logger.warning(f"{log_prefix} session write-back failed: {wb}")


async def _ig_react_to(cl, loop, thread_id, item_id) -> None:
    """React to a received DM with the configured emoji (best-effort).

    Instagram's private API exposes reactions (``direct_send_reaction``), so no
    browser automation is needed. Only valid IG reaction emojis work; the
    default is 👍 (``IG_DIRECT_REACT_EMOJI``, empty disables)."""
    emoji = (getattr(config, "IG_DIRECT_REACT_EMOJI", "") or "").strip()
    if not emoji or not thread_id or not item_id:
        return
    if not (str(thread_id).isdigit() and str(item_id).isdigit()):
        return
    try:
        async with _ig_api_lock:
            ok = await loop.run_in_executor(
                None, lambda: cl.direct_send_reaction(int(thread_id), int(item_id), emoji))
        if ok:
            logger.info(f"[DirectForward/IG] reacted {emoji} to item {item_id}")
    except Exception as e:
        logger.warning(f"[DirectForward/IG] reaction on item {item_id} failed: {e}")


async def _ig_process_message(item: dict, cl, loop, queue, chat_id,
                              bot_client, premium_client, paired_username: str,
                              thread_id=None, self_dm: bool = False) -> None:
    """Process one RAW direct_v2 DM item (dict) from the paired contact or the
    account's own self-DM thread.

    Relays are awaited before returning so the caller's IG cursor only advances
    once the media actually reached the queue worker (see ``_enqueue_relay``)."""
    sender_label = ("your Instagram self-DM" if self_dm
                    else (f"@{paired_username}" if paired_username else "paired contact"))
    item_id = item.get("item_id", "?")
    item_type = (item.get("item_type") or "").lower()
    futs: list = []
    try:
        # Acknowledge receipt in the IG thread (👍 by default). Fire first so a
        # reaction still lands even if this item's relay later fails. Never
        # react in the self-DM thread — reacting to your own message is noise.
        if not self_dm:
            await _ig_react_to(cl, loop, thread_id, item_id)
        resolved = _ig_resolve_raw(item)
        kind = (resolved or {}).get("kind")

        if kind == "url":
            author = resolved.get("author")
            author_id = None
            if author:
                async with _ig_api_lock:
                    author_id = await loop.run_in_executor(
                        None, _ig_resolve_user_id, cl, author)
            header = _header_lines("Instagram", sender_label,
                                   author, author_id, resolved["url"])
            logger.info(f"[DirectForward/IG] item {item_id}: {item_type} -> {resolved['url']} (author @{resolved.get('author')})")
            futs.append(_enqueue_ig_relay(queue, chat_id, bot_client, premium_client, cl,
                              resolved["url"], header, resolved.get("body") or "",
                              resolved.get("preview")))
            return

        if kind == "ig_pk":
            pk = resolved["pk"]
            author = resolved.get("author")
            author_id = None
            if author:
                async with _ig_api_lock:
                    author_id = await loop.run_in_executor(
                        None, _ig_resolve_user_id, cl, author)
            header = _header_lines("Instagram", sender_label, author,
                                   author_id, None)
            logger.info(f"[DirectForward/IG] item {item_id}: {item_type} -> native pk {pk} (author @{author})")

            async def job(pk=pk, header=header, preview=resolved.get("preview")):
                try:
                    ok = await _ig_native_deliver_once(bot_client, chat_id, cl, pk, header, "", None)
                    if ok:
                        return
                except Exception as e:
                    logger.warning(f"[DirectForward/IG] native pk {pk} failed: {e}")
                if preview:
                    # Preview fallback is also a CDN fetch: keep it off the
                    # metered proxy when IG_CDN_DIRECT=true (same rule as the
                    # native path above — failures must not burn proxy bytes).
                    data = await asyncio.get_event_loop().run_in_executor(
                        None, _fetch_bytes, preview, "https://www.instagram.com/",
                        not bool(getattr(config, "IG_CDN_DIRECT", True)))
                    path = f"cache/df_pk_{pk}.jpg"
                    with open(path, "wb") as f:
                        f.write(data)
                    cap = "⚠️ (full media unavailable)\n" + "\n".join(header) if header else "⚠️ media"
                    await bot_client.send_photo(chat_id=chat_id, photo=path, caption=cap)
                    try:
                        os.remove(path)
                    except Exception:
                        pass
            futs.append(_enqueue_relay(queue, chat_id, job))
            return

        if kind == "attachment":
            src, is_photo = resolved["url"], resolved["is_photo"]
            # DM attachments can be videos (tens of MB): same split-egress
            # rule — direct from the VPS unless the CDN rejects direct.
            data = await loop.run_in_executor(None, _fetch_bytes, src, "https://www.instagram.com/",
                                              not bool(getattr(config, "IG_CDN_DIRECT", True)))
            ext = ".jpg" if is_photo else ".mp4"
            path = f"cache/df_ig_dm_{item_id}{ext}"
            os.makedirs("cache", exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            dm_text = (item.get("text") or "").strip()
            header = _header_lines("Instagram", sender_label, None, None, None)
            caption, followups = _compose_caption(header, dm_text)
            if is_photo:
                sent_msg = await bot_client.send_photo(
                    chat_id=chat_id, photo=path, caption=caption)
            else:
                sent_msg = await bot_client.send_video(
                    chat_id=chat_id, video=path, caption=caption,
                    **_video_upload_kwargs(path))
            await _send_followups(bot_client, chat_id, followups,
                                  reply_to_message_id=getattr(sent_msg, "id", None))
            for candidate in (path, f"{os.path.splitext(path)[0]}_thumb.jpg"):
                try:
                    os.remove(candidate)
                except Exception:
                    pass
            logger.info(f"[DirectForward/IG] item {item_id}: {item_type} -> direct attachment delivered")
            return

        if kind == "text_urls":
            for u in resolved["urls"]:
                header = _header_lines("Instagram", sender_label, None, None, u)
                logger.info(f"[DirectForward/IG] item {item_id}: text url -> {u}")
                if "instagram.com" in u:
                    futs.append(_enqueue_ig_relay(queue, chat_id, bot_client, premium_client, cl,
                                      u, header, "", None))
                else:
                    futs.append(_enqueue_relay(queue, chat_id,
                                   lambda u=u, h=header: _download_and_deliver(
                                       bot_client, premium_client, chat_id, u, h, "")))
            return

        logger.info(f"[DirectForward/IG] item {item_id}: {item_type!r} has no relayable media — skipped")
    finally:
        await _await_relays(futs)


async def _ig_pairing_scan(item: dict, thread_users: dict, state: dict,
                           bot_client, chat_id: int) -> bool:
    """Check one raw DM item for an active pairing code; on match, lock the
    pair and confirm in Telegram. Returns True when the message was consumed."""
    pending = _pending_pairs.get("ig")
    if not pending:
        return False
    if pending["expires_at"] <= time.time():
        _pending_pairs.pop("ig", None)
        return False
    text = (item.get("text") or "").strip()
    if pending["code"] not in text:
        return False
    sender_uid = str(item.get("user_id") or "")
    username = thread_users.get(sender_uid, "")
    if not sender_uid:
        return False
    _set_pair(state, "ig", sender_uid, username)
    await _state_save_owned(state, {"ig"})
    _pending_pairs.pop("ig", None)
    try:
        await bot_client.send_message(
            chat_id=chat_id,
            text=(f"✅ **Instagram paired!** Found our chat: this bot's account ↔ "
                  f"@{username or sender_uid} (id `{sender_uid}`).\n"
                  f"From now on, media you DM to the bot's Instagram account will "
                  f"be relayed here automatically. Other people's DMs are ignored."),
        )
    except Exception as e:
        logger.warning(f"[DirectForward/IG] pairing confirmation failed: {e}")
    logger.info(f"[DirectForward/IG] paired with @{username} (id {sender_uid}) via handshake code")
    return True


async def _post_ig_alert(bot_client, chat_id: int, text: str) -> None:
    """Best-effort async alert to the operator's Telegram chat.

    Used by the IG anti-detect module (email-change handler) to surface
    in-app security nudges (Instagram forced email change) that the
    operator must resolve in the official app. Wrapped in try/except
    because the worker is a daemon — never let an alert sink crash the
    poll loop.
    """
    try:
        await bot_client.send_message(chat_id=chat_id, text=text)
    except Exception as e:
        logger.warning(f"[IG direct-forward] failed to post IG alert to chat: {e}")


def _ig_auth_failure(exc: Exception) -> bool:
    """True when the exception means Instagram rejected the session (dead
    sessionid / login wall / checkpoint), as opposed to a transient
    network/timeout error that should just be retried."""
    if type(exc).__name__ in ("LoginRequired", "ChallengeRequired"):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in (
        "login_required", "exceeded 30 redirects", "login_by_sessionid",
        "no sessionid", "checkpoint", "login wall",
    ))


def _ig_poll_interval() -> float:
    """Effective delay between IG inbox sweeps: base ± jitter.

    IG has its OWN cadence (``IG_DIRECT_POLL_SECONDS``, default 900) instead of
    the shared ``DIRECT_FORWARD_POLL_SECONDS`` (300) used by X: an idle poll
    costs one authenticated ``direct_v2/inbox`` request, and API volume is what
    Instagram's automation model watches. The activity watermark already makes
    an unchanged thread cost ZERO extra calls, so 900 s is the main volume dial.
    """
    base = max(120, getattr(config, "IG_DIRECT_POLL_SECONDS", 900) or 900)
    jitter_pct = max(0, min(90, getattr(config, "DIRECT_FORWARD_POLL_JITTER_PCT", 40)))
    if jitter_pct:
        base *= random.uniform(1 - jitter_pct / 100, 1 + jitter_pct / 100)
    return base


def _ig_jar_mtime() -> float:
    """Return the mtime of the IG cookie jar, or 0 if missing."""
    try:
        return os.path.getmtime(config.IG_COOKIES)
    except Exception:
        return 0


async def _ig_wait_for_fresh_jar(cl, loop) -> None:
    """Block until the OPERATOR replaces the jar's sessionid (or IG is paused).

    Waiting on mtime is wrong: the cookie refresher / yt-dlp write-back rotate
    OTHER cookies and bump the file's mtime while the same dead sessionid sits
    in place — that re-armed the worker and made it re-attempt login with the
    dead session (2026-10-03..08, cookies/history.jsonl). The sessionid VALUE is
    the signal; an identical value means no fresh jar has been uploaded yet.
    """
    last_sig = ig_anti_detect.sessionid_sig(config.IG_COOKIES)
    logger.info("[DirectForward/IG] waiting for a fresh igcookies.txt (sessionid "
                "replaced) — NO automated re-login by operator requirement.")
    while True:
        await asyncio.sleep(60)
        if not getattr(config, "IG_AUTH_ENABLED", True):
            logger.info("[DirectForward/IG] IG_AUTH_ENABLED is false — stopping the "
                        "wait (IG paused). No login will be attempted.")
            return
        sig = ig_anti_detect.sessionid_sig(config.IG_COOKIES)
        if sig and sig != last_sig:
            logger.info("[DirectForward/IG] igcookies.txt sessionid replaced — "
                        "attempting ONE login for the fresh jar.")
            try:
                await loop.run_in_executor(None, lambda: _ig_login(cl))
                cl.dump_settings("direct_ig_session.json")
                logger.info("[DirectForward/IG] fresh login succeeded after jar upload.")
                return
            except Exception as e:
                logger.error(f"[DirectForward/IG] fresh login failed: {e} — continuing to wait.")
                # Only a REJECTED session burns this sessionid gate. A network
                # timeout / 5xx blip must not strand a freshly uploaded jar
                # forever waiting for yet another upload.
                if ig_session_guard.read_latch() is not None:
                    last_sig = sig


async def _instagram_worker(bot_client, premium_client, chat_id: int, queue) -> None:
    try:
        from instagrapi import Client as IGClient
        from instagrapi.exceptions import (
            ChallengeRequired, LoginRequired, PleaseWaitFewMinutes,
        )
    except ImportError:
        logger.error("[DirectForward/IG] instagrapi is not installed "
                     "(pip install instagrapi) — Instagram direct-forward disabled.")
        return

    loop = asyncio.get_event_loop()
    # Human pacing between every private-API request (instagrapi best practice:
    # random, short delays — never machine-paced bursts).
    ig_proxy = getattr(config, "DIRECT_FORWARD_PROXY", None)

    def _make_client():
        c = IGClient()
        c.delay_range = [2, 4]
        # instagrapi defaults request_timeout to 1s — CDN media reads routinely
        # take longer and died with ReadTimeout (the FriendMedia archive
        # tracebacks). 30s is the library's common production setting.
        c.request_timeout = 30
        # One STABLE proxy for the whole account lifetime (residential preferred);
        # churning IPs is a top checkpoint trigger.
        if ig_proxy:
            c.set_proxy(ig_proxy)
            logger.info("[DirectForward/IG] using configured DIRECT_FORWARD_PROXY for the DM session")
        # Anti-detection hardening (utils/ig_anti_detect.py): TLS-impersonating
        # transport, geo pinning, and echo-token capture. Each piece degrades
        # to a no-op on failure, so a library hiccup never kills the worker.
        try:
            ig_anti_detect.install_transport(
                c, getattr(config, "IG_DIRECT_TRANSPORT_IMPERSONATE", "chrome136") or "chrome136")
        except Exception as e:
            logger.warning(f"[DirectForward/IG] transport install degraded: {e}")
        try:
            ig_anti_detect.apply_identity(c)
        except Exception as e:
            logger.warning(f"[DirectForward/IG] identity alignment degraded: {e}")
        try:
            ig_anti_detect.install_token_echo(c)
        except Exception as e:
            logger.warning(f"[IG direct-forward] token-echo install degraded: {e}")
        # Email-change alert: when Instagram forces the operator to change
        # the account email, instagrapi's change_password_handler is
        # invoked. We do NOT attempt to bypass (a programmatic password
        # change deepens the flag); the handler freezes the worker per the
        # existing challenge policy and tells the operator what to do in
        # the official app.
        try:
            ig_anti_detect.install_email_change_alert(
                c, alert_sink=lambda msg: _post_ig_alert(bot_client, chat_id, msg))
        except Exception as e:
            logger.warning(f"[IG direct-forward] email-change handler install degraded: {e}")
        return c

    # The cookie jar (and hence the sessionid) can change after startup: the
    # admin uploads a fresh igcookies.txt mid-run, or a previous worker died on
    # a stale jar. NEVER exit on a login failure — retry on the poll cadence so
    # a freshly-uploaded jar is picked up without a bot restart. Each attempt
    # gets a fresh client: a half-failed instagrapi login can poison cl state.
    #
    # Exception: a real CHALLENGE (checkpoint / please-wait) must NOT be retried
    # on a machine cadence — that deepens the flag. Freeze for hours instead
    # (the durable fix is a human passing the checkpoint in the official app).
    # LoginRequired mid-poll is handled separately inside the loop.
    cl = _make_client()
    login_attempt = 0
    while True:
        if not getattr(config, "IG_AUTH_ENABLED", True):
            # Paused by the operator (Admin → 🔐 IG Auth). No Instagram traffic;
            # the watchdog already ignores IG silence while paused.
            logger.info("[DirectForward/IG] IG_AUTH_ENABLED is false — IG worker idle.")
            return
        try:
            # Sessionid-only: there is no password login fallback (it deepened the
            # 429). A failing sessionid raises (caught below) → backoff/alert.
            await loop.run_in_executor(None, lambda: _ig_login(cl))
            cl.dump_settings("direct_ig_session.json")
            os.chmod("direct_ig_session.json", 0o600)
            # Cold-start warmup: a few paced, benign reads so the first real
            # poll isn't the session's first activity on a fresh IP.
            try:
                await loop.run_in_executor(None, lambda: ig_anti_detect.warmup(cl))
            except Exception as e:
                logger.warning(f"[DirectForward/IG] warmup skipped: {e}")
            # Cold-start jitter: extend the post-login window with a
            # longer paced "user opens app, reads inbox" sequence so
            # the first paired-thread poll isn't the very first observable
            # activity on the new session. The bot can run a few minutes
            # later than usual on cold start — the user pays that once
            # per boot in exchange for not flagging the account.
            try:
                await ig_anti_detect.cold_start_jitter(cl)
            except Exception as e:
                logger.warning(f"[DirectForward/IG] cold-start jitter skipped: {e}")
            # Publish the ONE authenticated client for the Telegram direct-link
            # path (instagrapi-only delivery, highest quality, no yt-dlp).
            _set_live_client(cl)
            break
        except ig_session_guard.IGSessionDead as e:
            # The latch is armed (this boot or a previous one). ZERO further
            # Instagram traffic: no probe, no login, no repeat notification.
            logger.error(f"[DirectForward/IG] {e} — no further Instagram traffic "
                         f"until a fresh igcookies.txt is uploaded.")
            await _ig_wait_for_fresh_jar(cl, loop)
            cl = _make_client()
        except (ChallengeRequired, PleaseWaitFewMinutes) as e:
            # A checkpoint is a cookie/session problem: arm the persistent latch
            # (no timed retry storm) and wait for a fresh sessionid. The alert
            # goes out only when this call armed the latch.
            newly = ig_session_guard.mark_dead(e, "DirectForward/IG")
            logger.error(f"[DirectForward/IG] Instagram challenged the session: {e}. "
                         f"All authenticated IG traffic is stopped until a fresh "
                         f"igcookies.txt is uploaded.")
            if newly:
                try:
                    await _post_ig_alert(
                        bot_client, chat_id,
                        (f"⚠️ **Instagram checkpoint on the bot account!**\n\n"
                         f"The IG worker hit a manual-verification checkpoint (`{e}`).\n\n"
                         f"**All Instagram traffic is now stopped** — no probes, no "
                         f"login attempts, no cookie-refresher visits — until you "
                         f"upload a fresh `igcookies.txt`:\n"
                         f"**Admin Console → 🍪 Cookie Jars → Instagram → ✏️ Replace**.\n\n"
                         f"Open the official Instagram app, pass the verification, then "
                         f"export a NEW session and upload it."))
                except Exception as alert_err:
                    logger.warning(f"[DirectForward/IG] checkpoint alert to chat failed: {alert_err}")
            await _ig_wait_for_fresh_jar(cl, loop)
            cl = _make_client()
        except Exception as e:
            login_attempt += 1
            cl = _make_client()
            if _ig_auth_failure(e):
                # Safety net for an auth failure that escaped _ig_login (e.g. a
                # challenge raised by the warmup). Arm the latch, notify once.
                newly = ig_session_guard.mark_dead(e, "DirectForward/IG")
                logger.error(f"[DirectForward/IG] login failed (session rejected): {e}. "
                             f"NO automated re-login (by design) — waiting for fresh igcookies.txt upload.")
                if newly:
                    try:
                        await _post_ig_alert(
                            bot_client, chat_id,
                            (f"💀 **Instagram session is dead**\n\n"
                             f"The IG cookie jar's `sessionid` was rejected (`{e}`).\n\n"
                             f"**All Instagram traffic is now stopped** (DM relaying, "
                             f"Friend Media archives, cookie refresher, yt-dlp jar "
                             f"handoff). No further attempts will be made.\n\n"
                             f"Upload a fresh `igcookies.txt` to resume:\n"
                             f"**Admin Console → 🍪 Cookie Jars → Instagram → ✏️ Replace**.\n\n"
                             f"Recent jar changes: Admin Console → 🍪 Cookie Jars → Instagram → 📜 History."))
                    except Exception as alert_err:
                        logger.warning(f"[DirectForward/IG] startup login alert failed: {alert_err}")
                await _ig_wait_for_fresh_jar(cl, loop)
            else:
                # Transient (network/timeout/429) — bounded backoff, do NOT
                # demand a jar re-upload for a blip.
                backoff = min(_ig_poll_interval() * (2 ** (min(login_attempt, 5) - 1)), 3600)
                logger.warning(f"[DirectForward/IG] login failed transiently: {e}. "
                               f"Retrying in ~{backoff / 60:.0f}m.")
                await asyncio.sleep(backoff)

    state = _load_state()

    # Self-DM ("Message yourself") support. Instagram's self thread has NO
    # other participant (``users == []``) and an opaque thread id — it is NOT
    # ``{uid}_{uid}`` on current app versions (verified 2026-11-07), so the id
    # is discovered from the inbox on the first poll and persisted here.
    # It needs its OWN cursor: the paired-thread cursor is a global item-id
    # watermark, and sharing it would skip older messages on either side.
    self_uid = str(getattr(cl, "user_id", "") or "")
    ig_state = state.setdefault("ig", {})
    self_thread_id = str(ig_state.get("self_thread_id") or "")
    logger.info(f"[DirectForward/IG] self-DM mode: account uid {self_uid or '?'}, "
                f"thread {self_thread_id or '(discovering from inbox)'}, "
                f"cursor {ig_state.get('self_last_id', '(unprimed)')}")

    # Static pre-pair from .env (bootstrap for existing setups). Resolves the
    # handle to a numeric user id once and persists it as the pair. When the
    # handle is the account's OWN username, self-DM mode is what the operator
    # wants — pairing with yourself would make every 1:1 thread look "paired"
    # and waste private-API calls without relaying anything.
    if not _get_pair(state, "ig") and config.IG_DIRECT_FROM_USERNAME:
        uid = await loop.run_in_executor(None, _ig_resolve_user_id, cl, config.IG_DIRECT_FROM_USERNAME)
        if uid and self_uid and str(uid) == self_uid:
            logger.info(f"[DirectForward/IG] @{config.IG_DIRECT_FROM_USERNAME} is this account — "
                        f"self-DM mode (no separate paired contact)")
        elif uid:
            _set_pair(state, "ig", uid, config.IG_DIRECT_FROM_USERNAME)
            await _state_save_owned(state, {"ig"})
            logger.info(f"[DirectForward/IG] pre-paired with @{config.IG_DIRECT_FROM_USERNAME} (id {uid}) from .env")

    if "ig" not in state or "last_id" not in state.get("ig", {}):
        state.setdefault("ig", {"last_id": "0"})
        await _state_save_owned(state, {"ig"})
        logger.info("[DirectForward/IG] first run — priming cursor, backlog is skipped.")
        try:
            async with _ig_api_lock:
                threads = await loop.run_in_executor(
                    None, lambda: cl.direct_threads(amount=20))
            last = 0
            for th in threads:
                async with _ig_api_lock:
                    raw = await loop.run_in_executor(
                        None, lambda tid=th.id: cl.private_request(f"direct_v2/threads/{tid}/", params={"limit": 1}))
                items = (raw or {}).get("thread", {}).get("items", [])
                if items:
                    try:
                        last = max(last, int(items[0]["item_id"]))
                    except Exception:
                        pass
            if last:
                _bump_cursor(state, "ig", last)
                await _state_save_owned(state, {"ig"})
        except Exception as e:
            logger.warning(f"[DirectForward/IG] priming peek failed: {e}")

    if getattr(config, "IG_DIRECT_MQTT_ENABLED", False):
        cadence = (f"push-driven (MQTT) + reconciliation every "
                   f"{getattr(config, 'IG_DIRECT_MQTT_FALLBACK_SECONDS', 1800)}s")
    else:
        cadence = (f"every ~{_ig_poll_interval():.0f}s "
                   f"(jittered ±{config.DIRECT_FORWARD_POLL_JITTER_PCT}%)")
    pair = _get_pair(state, "ig")
    if pair and self_uid and str(pair.get("user_id")) == self_uid:
        pair = None
    if pair:
        logger.info(f"[DirectForward/IG] relaying DMs from @{pair['username']} "
                    f"(id {pair['user_id']}) — {cadence}")
    elif self_thread_id:
        logger.info(f"[DirectForward/IG] self-DM mode — thread {self_thread_id} — {cadence}")
    else:
        logger.info("[DirectForward/IG] no pair yet — waiting for pairing handshake "
                    "(Admin Console → Direct-Forward → Pair Instagram) or a .env pre-pair.")

    # ------------------------------------------------------------------
    # MQTT push (2026-11-09). The 2026-11-06 hybrid was removed because it
    # built a SECOND client with its own randomized device identity and logged
    # in on its own. This implementation is deliberately different:
    #   * it reuses the ALREADY authenticated `cl` (same sessionid, phone_id,
    #     user_agent, locale, proxy) — no IGClient(), no login call anywhere;
    #   * the reader thread performs no HTTP; only `direct_subscribe()` does
    #     one request, and an auth rejection arms the session-dead latch;
    #   * the worker owns a BOUNDED reconnect policy; a plain network failure
    #     falls back to the normal polling loop instead of retrying forever.
    # If push is disabled or cannot connect, behaviour is exactly the old
    # jittered polling loop.
    # ------------------------------------------------------------------
    mqtt_enabled = bool(getattr(config, "IG_DIRECT_MQTT_ENABLED", False))
    mqtt_fallback = max(300, getattr(config, "IG_DIRECT_MQTT_FALLBACK_SECONDS", 1800) or 1800)
    mqtt_max_reconnects = max(1, getattr(config, "IG_DIRECT_MQTT_MAX_RECONNECTS", 3) or 3)
    mqtt_ping = max(5, getattr(config, "IG_DIRECT_MQTT_PING_SECONDS", 15) or 15)
    wake = asyncio.Event()
    rt = None
    mqtt_reconnects = 0
    mqtt_gave_up = False

    async def _stop_mqtt():
        nonlocal rt
        if rt is None:
            return
        old, rt = rt, None
        try:
            await loop.run_in_executor(None, old.stop)
        except Exception as e:
            logger.warning(f"[DirectForward/IG] MQTT stop failed: {e}")

    async def _ensure_mqtt() -> bool:
        """(Re)connect the push channel with bounded retries. NEVER logs in."""
        nonlocal rt, mqtt_reconnects, mqtt_gave_up
        if not mqtt_enabled or mqtt_gave_up:
            return False
        from .ig_realtime import IGRealtime
        while True:
            candidate = IGRealtime(cl, loop, on_push=wake.set, on_down=wake.set,
                                   ping_seconds=mqtt_ping)
            try:
                # direct_subscribe() performs one inbox HTTP request; serialize
                # it with every other instagrapi call on the shared client.
                async with _ig_api_lock:
                    await loop.run_in_executor(None, candidate.start)
                rt = candidate
                mqtt_reconnects = 0
                return True
            except Exception as e:
                try:
                    candidate.stop()
                except Exception:
                    pass
                if ig_session_guard.is_auth_failure(e):
                    newly = ig_session_guard.mark_dead(e, "DirectForward/IG")
                    logger.error(f"[DirectForward/IG] MQTT subscribe was rejected ({e}) — "
                                 f"arming the session-dead latch. NO login attempted.")
                    if newly:
                        try:
                            await _post_ig_alert(
                                bot_client, chat_id,
                                (f"💀 **Instagram session is dead**\n\n"
                                 f"The MQTT push channel rejected the sessionid (`{e}`).\n\n"
                                 f"**All Instagram traffic is now stopped** — no polling, "
                                 f"no login attempts, no further MQTT connects. Upload a "
                                 f"fresh `igcookies.txt` to resume:\n"
                                 f"**Admin Console → 🍪 Cookie Jars → Instagram → ✏️ Replace**."))
                        except Exception as alert_err:
                            logger.warning(f"[DirectForward/IG] MQTT dead-session alert failed: {alert_err}")
                    return False
                mqtt_reconnects += 1
                if mqtt_reconnects >= mqtt_max_reconnects:
                    mqtt_gave_up = True
                    logger.error(f"[DirectForward/IG] MQTT push failed {mqtt_reconnects}x "
                                 f"({e}) — falling back to the jittered polling loop. "
                                 f"NO login attempted.")
                    return False
                backoff = min(300.0, 30.0 * (2 ** (mqtt_reconnects - 1)))
                backoff *= random.uniform(0.8, 1.2)
                logger.warning(f"[DirectForward/IG] MQTT push connect failed ({e}); "
                               f"retry {mqtt_reconnects}/{mqtt_max_reconnects} in "
                               f"{backoff:.0f}s (no login).")
                await asyncio.sleep(backoff)

    if mqtt_enabled:
        logger.info("[DirectForward/IG] MQTT push enabled — the inbox is polled "
                    "only when a push arrives, plus a reconciliation poll every "
                    f"{mqtt_fallback}s. Same device identity; no login on this path.")
        await _ensure_mqtt()

    relogin_failures = 0  # consecutive mid-poll re-login failures (alert gate)
    delivered_in_run = 0  # DM items actually relayed by THIS worker run (backfill cap, burst_pace)
    try:
        while True:
            if not getattr(config, "IG_AUTH_ENABLED", True):
                await _stop_mqtt()
                _set_live_client(None)
                logger.info("[DirectForward/IG] IG_AUTH_ENABLED is false — stopping the "
                            "worker (IG paused). No Instagram API calls will be made.")
                return
            if ig_session_guard.is_dead():
                await _stop_mqtt()
                _set_live_client(None)
                logger.error("[DirectForward/IG] session latched dead — no polling and "
                             "no push connects until a fresh igcookies.txt is uploaded.")
                await _ig_wait_for_fresh_jar(cl, loop)
                mqtt_reconnects = 0
                mqtt_gave_up = False
                if mqtt_enabled and getattr(config, "IG_AUTH_ENABLED", True):
                    await _ensure_mqtt()
                continue
            # The client is authenticated and the latch is clear: publish it for
            # the Telegram direct-link handler.
            _set_live_client(cl)
            state = _load_state()  # fresh each poll: admin pairing/cursor changes land within one interval
            state_dirty = False
            # Reset the burst counter EVERY poll. It was initialised once before
            # the loop, so after the cap (IG_DIRECT_BACKFILL_MAX_ITEMS) was hit
            # `burst_pace` returned -1 for the rest of the process lifetime and
            # the IG backlog never drained until a restart.
            delivered_in_run = 0
            try:
                async with _ig_api_lock:
                    threads = await loop.run_in_executor(
                        None, lambda: cl.direct_threads(amount=20))
                if not getattr(_instagram_worker, "_logged_inbox", False):
                    _instagram_worker._logged_inbox = True
                    for th in threads[:20]:
                        logger.info(f"[DirectForward/IG] inbox thread {th.id} "
                                    f"group={th.is_group} "
                                    f"users={[str(u.pk) for u in (th.users or [])]}")
                pair = _get_pair(state, "ig")
                if pair and self_uid and str(pair.get("user_id")) == self_uid:
                    # A pair pointing at ourselves is not a paired contact.
                    pair = None
                pairing_active = "ig" in _pending_pairs
                cap_hit = False  # set when the backfill cap halts this poll wave

                for th in threads:
                    if th.is_group:
                        continue
                    user_ids = {str(u.pk) for u in (th.users or [])}
                    persisted_self = bool(self_thread_id) and str(th.id) == self_thread_id
                    # Self-DM = the thread with no other participant (Instagram
                    # models "Message yourself" as a 1:1 thread whose other side
                    # is absent), or a persisted id, or a thread containing only us.
                    is_self = (persisted_self
                               or (bool(self_uid) and user_ids == {self_uid})
                               or not user_ids)
                    if is_self and str(th.id) != self_thread_id:
                        # Adopt the inbox's opaque self-thread id so later polls
                        # match it directly (no more heuristic).
                        self_thread_id = str(th.id)
                        state.setdefault("ig", {})["self_thread_id"] = self_thread_id
                        await _state_save_owned(state, {"ig"})
                        logger.info(f"[DirectForward/IG] self-DM thread id adopted from inbox: {self_thread_id}")
                    thread_users = {str(u.pk): u.username for u in (th.users or [])}
                    pair_uid = pair["user_id"] if pair else None
                    # We only ever read threads that contain the paired partner,
                    # EXCEPT while a pairing handshake is pending (scan everything)
                    # and EXCEPT the account's own self-DM thread.
                    if not is_self and not pairing_active and (
                            not pair_uid or pair_uid not in thread_users):
                        continue

                    # Activity watermark: the inbox listing already carries each
                    # thread's last_activity_at, so an unchanged thread costs ZERO
                    # private-API calls. This is the biggest request-volume cut for
                    # an idle poller (20 thread fetches/cycle → ~0), and API volume
                    # is what Instagram's automation model watches.
                    activity = state.setdefault("ig", {}).setdefault("thread_activity", {})
                    act_key = str(th.id)
                    act_now = _activity_stamp(th)
                    if act_now and activity.get(act_key) == act_now and not pairing_active:
                        continue

                    # --- gap-aware fetch: paginate until we have all items after last_seen ---
                    # Previously we fetched only 25 items; a week-long outage could leave dozens
                    # of missed DMs beyond that window. Now we walk the thread backwards (older)
                    # until the gap is closed or we hit a safety cap, so after a stale-cookie
                    # recovery (like the recent risky_contactpoint) every missed item is relayed.
                    last_seen = (int(state.setdefault("ig", {}).get("self_last_id") or 0)
                                 if is_self else _cursor(state, "ig"))
                    all_items: list[dict] = []
                    cursor = None
                    # Safety: cap at 200 items per thread per poll (covers ~1-2 weeks of DM)
                    # and at most 8 pages (25*8=200). Next poll will catch any remainder.
                    for _page in range(8):
                        params = {"limit": 25, "direction": "older"}
                        if cursor:
                            params["cursor"] = cursor
                        async with _ig_api_lock:
                            raw_page = await loop.run_in_executor(
                                None, lambda tid=th.id, p=params: cl.private_request(f"direct_v2/threads/{tid}/", params=p))
                        thread_page = (raw_page or {}).get("thread", {}) or {}
                        page_items = thread_page.get("items") or []
                        if not page_items:
                            break
                        all_items.extend(page_items)
                        # If the oldest item in this page is already <= last_seen, gap is closed
                        try:
                            oldest_id = int(page_items[-1].get("item_id", 0) or 0)
                            if oldest_id and oldest_id <= last_seen:
                                break
                        except Exception:
                            pass
                        cursor = thread_page.get("oldest_cursor")
                        if not cursor:
                            break
                        if len(all_items) >= 200:
                            break

                    # Filter to only new, non-viewer items after cursor. The
                    # self-DM thread is the ONE place viewer-sent items are the
                    # payload (you DM yourself), so they are kept there.
                    if is_self and int(state.setdefault("ig", {}).get("self_last_id") or 0) <= 0:
                        # First sighting: prime from this page so the whole
                        # thread history is never dumped into the relay chat.
                        ids = [int(m["item_id"]) for m in all_items if m.get("item_id")]
                        state["ig"]["self_last_id"] = max(ids, default=0)
                        await _state_save_owned(state, {"ig"})
                        latest = ""
                        if all_items:
                            latest = (f" (latest: {all_items[0].get('item_type')!r} "
                                      f"{str(all_items[0].get('text') or '')[:60]!r})")
                        logger.info(f"[DirectForward/IG] self-DM primed at item "
                                    f"{state['ig']['self_last_id']} — backlog skipped{latest}")
                        # The thread is fully processed (nothing delivered by
                        # design on first sighting) — safe to remember its stamp.
                        activity[act_key] = act_now
                        state_dirty = True
                        continue
                    new_msgs = []
                    for m in all_items:
                        if not is_self and m.get("is_sent_by_viewer"):
                            continue
                        try:
                            if int(m["item_id"]) > last_seen:
                                new_msgs.append(m)
                        except Exception:
                            logger.warning(f"[DirectForward/IG] weird item id {m.get('item_id', '!')!r} skip")
                    # Process oldest first so Telegram order matches IG order
                    new_msgs.sort(key=lambda m: int(m["item_id"]))
                    if new_msgs:
                        logger.info(f"[DirectForward/IG] gap fetch: thread {th.id} had {len(all_items)} items, {len(new_msgs)} new after cursor {last_seen}")

                    pair_username = ""
                    if pair:
                        pair_username = pair.get("username", "")

                    item_failed = False
                    for m in new_msgs:
                        # A long gap-fetch backfill can run 30+ min; refresh the
                        # watchdog heartbeat per item so it isn't mistaken for a
                        # stalled worker.
                        mark_worker_alive("ig")
                        consumed = False
                        success = False
                        relayed = False  # went through _ig_process_message (counts toward the backfill cap)
                        try:
                            # Burst pacing: a multi-item backfill (the gap-fetch
                            # case) is exactly the pattern that triggers
                            # "we suspect automated behavior" — 33 items at a
                            # near-uniform 4-6 s cadence looks scripted. Apply
                            # a per-item sleep that scales with the burst size.
                            # For a 1-item cycle (the normal live case) this
                            # adds ~0-2 s and is barely noticeable; for a 30+
                            # item backfill it spaces the relay over several
                            # minutes so the cumulative activity looks human.
                            if len(new_msgs) > 1:
                                wait = ig_anti_detect.burst_pace(
                                    len(new_msgs), delivered_in_run)
                                if wait < 0:
                                    # Backfill safety cap reached: stop cleanly.
                                    # The unprocessed item(s) stay behind the
                                    # cursor, so subsequent jittered polls resume
                                    # the backlog at the normal cadence — several
                                    # human-sized sessions instead of one
                                    # scrape-shaped burst (36h-backlog incident).
                                    cap_hit = True
                                    break
                                await asyncio.sleep(wait)
                            if pairing_active:
                                consumed = await _ig_pairing_scan(m, thread_users, state,
                                                                  bot_client, chat_id)
                                pair = _get_pair(state, "ig")
                                pairing_active = "ig" in _pending_pairs
                            if not consumed and is_self:
                                # Every relayable item in the self thread is one
                                # WE sent; ignore anything else that slips in.
                                if self_uid and str(m.get("user_id", "")) != self_uid:
                                    success = True
                                else:
                                    await _ig_process_message(m, cl, loop, queue, chat_id,
                                                              bot_client, premium_client, "",
                                                              thread_id=th.id, self_dm=True)
                                    success = True
                                    relayed = True
                            elif not consumed and pair and str(m.get("user_id", "")) == pair["user_id"]:
                                await _ig_process_message(m, cl, loop, queue, chat_id,
                                                          bot_client, premium_client, pair.get("username", ""),
                                                          thread_id=th.id)
                                success = True
                                relayed = True
                            elif consumed:
                                success = True
                            elif not pair or str(m.get("user_id", "")) != pair["user_id"]:
                                # Non-paired user in same thread (group) — still advance cursor
                                success = True
                        except Exception as e:
                            logger.error(f"[DirectForward/IG] item {m.get('item_id', '?')} failed: {e}")
                            success = False
                            item_failed = True
                        # Precise cursor: only advance on success. A failed item stays
                        # behind the cursor so the next poll retries it (at-least-once).
                        # The missed batch from the recent stale-cookie stall will thus be
                        # retried until delivered, instead of being skipped.
                        if success:
                            try:
                                if is_self:
                                    state.setdefault("ig", {})["self_last_id"] = int(m["item_id"])
                                else:
                                    _bump_cursor(state, "ig", int(m["item_id"]))
                                await _state_save_owned(state, {"ig"})
                            except Exception:
                                pass
                            if relayed:
                                delivered_in_run += 1
                        else:
                            # Don't bump — leave cursor at previous value so this item is retried
                            logger.warning(f"[DirectForward/IG] cursor NOT advanced for failed item {m.get('item_id')} — will retry")
                            # Items are processed oldest→newest.  Continuing past
                            # a failed item would let a later success advance the
                            # cursor beyond it, permanently skipping it.
                            break

                    if cap_hit:
                        logger.warning(
                            f"[DirectForward/IG] backfill cap reached after {delivered_in_run} "
                            f"delivered item(s) this run — the rest of this thread's "
                            f"backlog stays behind the cursor and resumes on later polls.")
                        break

                    # The activity watermark is the ONLY thing that suppresses
                    # the next thread fetch.  Advance it only after every item
                    # was consumed (or a clean no-op); a failed item or the
                    # backfill cap must leave the thread eligible for retry on
                    # the next poll.
                    if not item_failed and not cap_hit:
                        activity[act_key] = act_now
                        state_dirty = True

                if state_dirty:
                    await _state_save_owned(state, {"ig"})
                cl.dump_settings("direct_ig_session.json")
            except (ChallengeRequired, PleaseWaitFewMinutes) as e:
                # A checkpoint is a session/cookie problem. Operator rule: stop,
                # notify once, wait for a fresh jar — NO timed retry, because a
                # retry against a flagged session deepens enforcement.
                newly = ig_session_guard.mark_dead(e, "DirectForward/IG")
                logger.error(f"[DirectForward/IG] Instagram challenged the session: {e}. "
                             f"All authenticated IG traffic is stopped until a fresh "
                             f"igcookies.txt is uploaded.")
                if newly:
                    try:
                        await _post_ig_alert(
                            bot_client, chat_id,
                            (f"⚠️ **Instagram checkpoint on the bot account!**\n\n"
                             f"The IG worker hit a manual-verification checkpoint while "
                             f"polling (`{e}`).\n\n"
                             f"**All Instagram traffic is now stopped** — no probes, no "
                             f"login attempts, no refresher visits — until you upload a "
                             f"fresh `igcookies.txt`:\n"
                             f"**Admin Console → 🍪 Cookie Jars → Instagram → ✏️ Replace**.\n\n"
                             f"Open the official Instagram app, pass the verification, then "
                             f"export a NEW session and upload it."))
                    except Exception as alert_err:
                        logger.warning(f"[DirectForward/IG] checkpoint alert to chat failed: {alert_err}")
                await _stop_mqtt()
                _set_live_client(None)
                await _ig_wait_for_fresh_jar(cl, loop)
                relogin_failures = 0
            except LoginRequired as e:
                relogin_failures += 1
                newly = ig_session_guard.mark_dead(e, "DirectForward/IG")
                cookie_history.record(None, "ig_session_dead", platform="instagram",
                                      actor="DirectForward/IG",
                                      note=f"poll hit LoginRequired (attempt {relogin_failures})")
                logger.error(f"[DirectForward/IG] session expired — NO automated re-login (by design). "
                             f"Waiting for fresh igcookies.txt upload. (failure #{relogin_failures})")
                if newly:
                    await _post_ig_alert(
                        bot_client, chat_id,
                        (f"💀 **Instagram session is dead**\n\n"
                         f"The IG cookie jar's `sessionid` is no longer accepted.\n\n"
                         f"**All Instagram traffic is now stopped** (DM relaying, Friend "
                         f"Media archives, cookie refresher, yt-dlp jar handoff). No "
                         f"further attempts will be made.\n\n"
                         f"Upload a fresh `igcookies.txt` to resume:\n"
                         f"**Admin Console → 🍪 Cookie Jars → Instagram → ✏️ Replace**.\n\n"
                         f"Recent jar changes: Admin Console → 🍪 Cookie Jars → "
                         f"Instagram → 📜 History."))
                await _stop_mqtt()
                _set_live_client(None)
                await _ig_wait_for_fresh_jar(cl, loop)
                relogin_failures = 0  # fresh session — re-arm the one-shot alert
            except Exception as e:
                logger.error(f"[DirectForward/IG] poll error: {e}")
                await asyncio.sleep(min(600, _ig_poll_interval()))

            # A completed poll cycle = the worker is alive (watchdog heartbeat).
            # A set abort flag PAUSES here until it self-clears, instead of
            # exiting the loop (see utils/shared.wait_if_stopped).
            mark_worker_alive("ig")
            await wait_if_stopped()

            if mqtt_enabled and not mqtt_gave_up:
                if rt is None or not rt.healthy:
                    await _stop_mqtt()
                    await _ensure_mqtt()
                if ig_session_guard.is_dead():
                    continue  # the loop top waits for a fresh jar
                if mqtt_gave_up or rt is None or not rt.healthy:
                    # Push unavailable: keep the normal polling relay alive.
                    await asyncio.sleep(_ig_poll_interval())
                    continue
                # Wait for a push. Refresh the watchdog heartbeat every 60 s
                # locally (NO HTTP) so a long idle period is not a "stall".
                deadline = time.time() + mqtt_fallback
                while time.time() < deadline and rt is not None and rt.healthy:
                    await wait_if_stopped()
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=60)
                        break
                    except asyncio.TimeoutError:
                        mark_worker_alive("ig")
                wake.clear()
                if rt is None or not rt.healthy:
                    await _stop_mqtt()  # reader died; reconnect next iteration
            else:
                await asyncio.sleep(_ig_poll_interval())
    finally:
        # Stop the push reader on every exit path (IG paused, auth failure,
        # cancellation). No background task is left behind, and the shared
        # client must not outlive the worker.
        _set_live_client(None)
        try:
            await _stop_mqtt()
        except BaseException:
            pass
