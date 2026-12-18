"""
X / Twitter DM worker (twikit) — SELF-DM method for direct-forward.

Mirrors the original modules/direct_forward.py X worker exactly.
"""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any

import config
from utils.netscape import parse_cookie_line
from utils.shared import DOWNLOAD_CACHE, wait_if_stopped, mark_worker_alive
from utils.rich_media import send_rich_text

from .state import (
    _load_state, _state_save_owned, _cursor,
    _bump_cursor, _pending_pairs, _set_pair, _set_peer, _get_peers,
)
from .common import (
    URL_RE, _poll_interval, _compose_caption, _send_followups, _download_and_deliver,
    _enqueue_relay, _await_relays, _video_upload_kwargs, _x_media_payload_ok, _header_lines,
    _full_text,
)

logger = logging.getLogger(__name__)

# twikit's x-client-transaction-id generator parses X's legacy responsive-web
# shell for the `ondemand.s` chunk map. X rolled out the Rolldown frontend to
# `/` and `/home` (Nov 2026), so both now return a shell WITHOUT that map and
# every twikit request dies with "Couldn't get KEY_BYTE indices".
# `https://x.com/i/jf/` still serves the legacy shell (ondemand chunk map +
# twitter-site-verification), which is all the transaction init needs — the
# same workaround the tweety/tweety#301 project uses. If the legacy shell ever
# disappears too, fall back to the stock page so twikit's own error surfaces.
_TWIKIT_TX_PATCHED = False


def _patch_twikit_transaction_host() -> None:
    """Point twikit's transaction bootstrap at x.com/i/jf/ (idempotent)."""
    global _TWIKIT_TX_PATCHED
    if _TWIKIT_TX_PATCHED:
        return
    try:
        import bs4 as _bs4
        import twikit.x_client_transaction.transaction as _txn
        import twikit.x_client_transaction.utils as _txu

        async def _handle_x_migration(session, headers):
            r = await session.request(method="GET", url="https://x.com/i/jf/",
                                      headers=headers)
            page = _bs4.BeautifulSoup(r.content, "lxml")
            if "ondemand.s" not in str(page):
                # Legacy shell gone: let the stock flow do its best.
                r = await session.request(method="GET", url="https://x.com",
                                          headers=headers)
                page = _bs4.BeautifulSoup(r.content, "lxml")
            return page

        # transaction.py did `from .utils import handle_x_migration`, so the
        # name lives in BOTH modules — patch each.
        _txu.handle_x_migration = _handle_x_migration
        _txn.handle_x_migration = _handle_x_migration
        _TWIKIT_TX_PATCHED = True
        logger.info("[DirectForward/X] twikit transaction bootstrap pinned to "
                    "x.com/i/jf (x.com/home dropped the legacy ondemand shell)")
    except Exception as e:
        logger.warning("[DirectForward/X] could not pin the twikit transaction "
                       "bootstrap: %s", e)


def _x_jar_cookies() -> dict:
    """Read the shared X cookie jar into a twikit-style {name: value} dict.

    This is the SAME jar yt-dlp downloads with, so the twikit session rides the
    exact session yt-dlp keeps warm via write-back. Reading the locked 0o444
    jar directly is safe — nothing here merges cookies back (yt-dlp owns that),
    and the jar is swapped atomically so a read always sees a complete file."""
    jar = config.X_COOKIES
    if not jar or not os.path.exists(jar):
        return {}
    out = {}
    try:
        with open(jar, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.rstrip("\n")
                parts = parse_cookie_line(line)
                if parts is None:
                    continue
                domain, _i, _p, _s, _e, name, value = parts[:7]
                if "x.com" in domain or "twitter.com" in domain:
                    out[name] = value
    except Exception:
        return {}
    return out


def _x_cookies_signature(cookies: dict) -> tuple:
    """Lightweight content signature of a cookie dict, used to detect jar
    changes between polls without carrying the full jar around."""
    return tuple(sorted(cookies.items()))


def _x_twid_user_id(cookies: dict) -> str | None:
    """Extract the account's numeric user id from the `twid` cookie (value is
    `u%3D<uid>` or `u=<uid>`)."""
    raw = (cookies.get("twid") or "").strip()
    if not raw:
        return None
    if "%3D" in raw:
        uid = raw.split("%3D", 1)[1]
    else:
        uid = raw.replace("u=", "")
    uid = uid.strip()
    return uid if uid.isdigit() else None


def test_x_connection() -> str:
    """Validate the xcookies jar for X direct-forward. Returns a human-readable
    status string suitable for the admin console."""
    cookies = _x_jar_cookies()
    if not cookies:
        return ("❌ **X Connection Test**\n\n"
                "No xcookies jar found or it is empty.\n"
                "Upload one via Admin → Cookie Jars → X/Twitter → ✏️ Replace.")
    missing = [k for k in ("auth_token", "twid") if k not in cookies]
    if missing:
        return (f"❌ **X Connection Test**\n\n"
                f"xcookies jar is missing required cookie(s): "
                f"`{'`, `'.join(missing)}`.\n"
                f"Re-export a fresh jar from your logged-in X session.")
    uid = _x_twid_user_id(cookies)
    if not uid:
        return ("❌ **X Connection Test**\n\n"
                "Could not extract user ID from the `twid` cookie. "
                "The jar may be corrupted.")
    return (f"✅ **X Connection Test Passed**\n\n"
            f"• User ID: `{uid}`\n"
            f"• Self-DM conversation: `{uid}-{uid}`\n"
            f"• Required cookies present: `auth_token`, `twid`")


def _x_is_tweet_url(url: str) -> bool:
    return bool(re.search(r"(?:x\.com|twitter\.com)/(?:[^/?#]+/)?status(?:es)?/\d+", url, re.I))


# yt-dlp error text fragments that mean the tweet/post is gone on the
# platform's side (deleted, protected, suspended, age-gated) rather than a
# transient fetch failure or a photo-only tweet. When matched, the relay
# sends a "removed" notice instead of the generic "no downloadable media"
# text and skips the photo-fallback GraphQL walk (saves private-API calls).
_REMOVED_HINTS = (
    "not found",
    "does not exist",
    "no longer available",
    "no longer exists",
    "deleted",
    "removed",
    "suspended",
    "protected tweets",
    "protected account",
    "account suspended",
    "tweet not found",
    "status not found",
    "could not find",
    "404",
    "410",
    "gone",
    "forbidden",
    "unauthorized",
)


def _is_tweet_removed(error_text: str | None) -> bool:
    """True when *error_text* looks like platform-removed content."""
    if not error_text:
        return False
    t = str(error_text).lower()
    return any(h in t for h in _REMOVED_HINTS)


# Proxy circuit breaker (2026-11-23). A dead residential proxy answers
# ``410 Gone`` on every CONNECT (provider-side subscription/quota end), and
# retrying it on every 5-minute poll is pure noise + latency for an endpoint
# that cannot recover without the operator. When the proxy fails we:
#   * log ONE warning with the actionable hint,
#   * relay direct (no proxy) meanwhile — the same path the XChat bridge uses,
#   * re-probe every 30 min so a renewed/replaced proxy self-heals with no
#     restart; repeated probe failures stay at DEBUG (no channel spam).
_PROXY_DOWN_UNTIL = 0.0
_PROXY_WARNED = False
_PROXY_DOWN_SECONDS = 1800


def _proxy_usable() -> bool:
    """False while the breaker is open (proxy treats us like a gone client)."""
    return time.time() >= _PROXY_DOWN_UNTIL


def _note_proxy_failure(reason: str) -> None:
    global _PROXY_DOWN_UNTIL, _PROXY_WARNED
    _PROXY_DOWN_UNTIL = time.time() + _PROXY_DOWN_SECONDS
    if not _PROXY_WARNED:
        _PROXY_WARNED = True
        logger.warning(
            "[DirectForward/X] proxy marked DOWN for %d min (%s) — relaying direct "
            "meanwhile. Renew/replace DIRECT_FORWARD_PROXY; it is re-probed "
            "automatically.", _PROXY_DOWN_SECONDS // 60, reason)
    else:
        logger.debug("[DirectForward/X] proxy still down (%s)", reason)


def _note_proxy_success() -> None:
    global _PROXY_DOWN_UNTIL, _PROXY_WARNED
    was_down = _PROXY_WARNED
    _PROXY_DOWN_UNTIL = 0.0
    _PROXY_WARNED = False
    if was_down:
        logger.info("[DirectForward/X] proxy healthy again — resuming proxied polls")


def _probe_proxy(proxy_url: str, timeout: int = 8) -> bool:
    """Cheap liveness probe for the breaker's re-probe. Any HTTP response
    through the tunnel means the proxy works; a ProxyError/timeout means it
    does not. Runs in an executor (blocking requests)."""
    import requests
    try:
        requests.get("https://x.com", proxies={"http": proxy_url, "https": proxy_url},
                     timeout=timeout, headers={"user-agent": "Mozilla/5.0"})
        return True
    except Exception:
        return False


def _x_deep_find_media_url(node: Any) -> tuple[str | None, bool]:
    """Duck-type an X DM attachment tree into (media_url, is_photo)."""
    if isinstance(node, dict):
        if "media_url_https" in node and isinstance(node["media_url_https"], str):
            return node["media_url_https"], True
        variants = node.get("variants")
        if isinstance(variants, list):
            mp4s = [v for v in variants if isinstance(v, dict)
                    and str(v.get("content_type", "")).startswith("video")
                    or (isinstance(v, dict) and ".mp4" in str(v.get("url", "")))]
            if mp4s:
                mp4s.sort(key=lambda v: int(v.get("bitrate", 0) or 0), reverse=True)
                return mp4s[0].get("url"), False
        for v in node.values():
            url, is_photo = _x_deep_find_media_url(v)
            if url:
                return url, is_photo
    elif isinstance(node, list):
        for v in node:
            url, is_photo = _x_deep_find_media_url(v)
            if url:
                return url, is_photo
    return None, False


def _x_deep_find_tweet(node: Any) -> tuple[str | None, str]:
    """Find a shared tweet inside a DM attachment tree → (status URL, text).

    Handles the two shapes X actually emits:
    - GraphQL-style: ``{"rest_id": ..., "legacy": {"full_text": ...}}``
    - legacy share cards: ``tweet.status.{id_str, text}``, or the card's own
      ``expanded_url`` when no status object is embedded.
    ``text`` is best-effort (the URL is what matters for delivery)."""
    if isinstance(node, dict):
        legacy = node.get("legacy") if isinstance(node.get("legacy"), dict) else None
        if "rest_id" in node and legacy is not None:
            return f"https://x.com/i/status/{node['rest_id']}", legacy.get("full_text", "")
        if "id_str" in node and isinstance(node.get("full_text"), str):
            return f"https://x.com/i/status/{node['id_str']}", node.get("full_text", "")
        if "id_str" in node and isinstance(node.get("text"), str):
            return f"https://x.com/i/status/{node['id_str']}", node.get("text", "")
        for v in node.values():
            found, txt = _x_deep_find_tweet(v)
            if found:
                return found, txt
        expanded = node.get("expanded_url")
        if isinstance(expanded, str) and _x_is_tweet_url(expanded):
            return expanded, node.get("text") or ""
    elif isinstance(node, list):
        for v in node:
            found, txt = _x_deep_find_tweet(v)
            if found:
                return found, txt
    return None, ""


def _x_tweet_share_author(attachment) -> tuple[str | None, str | None]:
    """Extract the ORIGINAL post author (username, numeric id) from a tweet
    share's payload wherever the user object sits."""
    if not isinstance(attachment, dict):
        return None, None
    t = attachment.get("tweet")
    if isinstance(t, dict):
        status = t.get("status")
        if isinstance(status, dict):
            user = status.get("user")
            if isinstance(user, dict):
                screen = user.get("screen_name") or user.get("username")
                uid = user.get("id_str") or user.get("rest_id")
                return screen, (str(uid) if uid else None)
    return None, None


def _x_share_media(attachment) -> list[dict]:
    """Extract media items from a tweet share payload as
    [{"type": "photo"|"video", "url": ...}]. Photos use the CDN media_url_https;
    videos use the highest-bitrate mp4 variant."""
    if not isinstance(attachment, dict):
        return []
    t = attachment.get("tweet")
    if not isinstance(t, dict):
        return []
    status = t.get("status")
    if not isinstance(status, dict):
        return []
    out = []
    media = status.get("media") or (status.get("extended_entities") or {}).get("media") or []
    for m in media:
        if not isinstance(m, dict):
            continue
        mtype = m.get("type")
        if mtype == "photo":
            u = m.get("media_url_https") or m.get("media_url")
            if u:
                out.append({"type": "photo", "url": u})
        elif mtype in ("video", "animated_gif"):
            variants = (m.get("video_info") or {}).get("variants") or []
            mp4s = [v for v in variants if isinstance(v, dict)
                    and str(v.get("content_type", "")).startswith("video") and v.get("url")]
            mp4s.sort(key=lambda v: int(v.get("bitrate", 0) or 0), reverse=True)
            if mp4s:
                out.append({"type": "video", "url": mp4s[0]["url"]})
    return out


async def _x_fetch_auth_bytes(client, url: str) -> bytes:
    """Fetch *url* through the authenticated twikit session. Uses the session's
    base headers (Bearer auth + browser UA) and its cookies — exactly how the
    web client reads protected media (ton.twitter.com DM photos 401 without
    them). httpx is async, so this runs on the event loop.

    The fetch runs on a THROWAWAY httpx client (same headers + a copy of the
    session cookie jar) that is closed afterwards. Never reuse ``client.http``
    for these: ton.twitter.com is Cloudflare-fronted and its ``Set-Cookie``
    (__cf_bm & co.) would pile duplicate names into the shared session jar,
    and the next ``dm_conversation`` poll dies with
    ``httpx.CookieConflict: Multiple cookies exist with name=__cf_bm``."""
    import httpx
    headers = dict(client.v11.base._base_headers)
    cookies = {c.name: c.value for c in client.http.cookies.jar}
    async with httpx.AsyncClient(headers=headers, cookies=cookies,
                                 follow_redirects=True, timeout=120) as ac:
        resp = await ac.get(url)
        resp.raise_for_status()
        return resp.content


async def _x_fallback_photos(client, url: str) -> list[str]:
    """For a PASTED (text-only) tweet URL, yt-dlp exposes no video when the
    tweet is photo-only. Fetch the tweet through twikit and return its photo
    CDN URLs so it can be delivered natively.

    PRIMARY PATH IS THE RAW GRAPHQL WALK, not ``get_tweet_by_id``: twikit
    2.3.3's ``User.__init__`` (user.py) reads ``legacy['entities']
    ['description']['urls']`` and ``legacy['pinned_tweet_ids_str']`` without a
    ``.get`` — any author missing those keys makes the WHOLE model parse raise
    ``KeyError``, so ``get_tweet_by_id`` can never return a usable Tweet for
    them (this is the recurring 'photo fallback fetch failed: urls' /
    'pinned_tweet_ids_str' log line). ``client.gql.tweet_detail`` returns the
    raw GraphQL JSON with NO model building, so the bug cannot fire; we walk
    the media entities ourselves. The model path is kept only as a secondary
    fallback for tweets the raw walk misses.
    """
    m = re.search(r"status(?:es)?/(\d+)", url)
    if not m:
        return []

    def _photo_from_media_dict(d):
        u = d.get("media_url_https") or d.get("media_url")
        if u and str(u).startswith("http"):
            return str(u)
        return None

    out: list[str] = []
    target_id = m.group(1)

    def _walk(node):
        if isinstance(node, dict):
            if node.get("type") == "photo" and (
                    "media_url_https" in node or "media_url" in node):
                u = _photo_from_media_dict(node)
                if u and u not in out:
                    out.append(u)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    def _focal_subtree(node):
        """Return the subtree of the entry whose entryId is the focal tweet
        (``tweet-<id>``), mirroring twikit's ``get_tweet_by_id`` matching. The
        tweet_detail response also contains the thread's other tweets (replies,
        related/quote tweets) — a global media walk would over-collect photos
        that do NOT belong to the shared tweet."""
        if isinstance(node, dict):
            if node.get("entryId") == f"tweet-{target_id}":
                return node
            for v in node.values():
                found = _focal_subtree(v)
                if found:
                    return found
        elif isinstance(node, list):
            for v in node:
                found = _focal_subtree(v)
                if found:
                    return found
        return None

    # 1) Raw GraphQL walk — no Tweet/User models are built, so the twikit
    #    User.__init__ KeyError bug cannot abort the fetch.
    response = None
    try:
        response, _ = await client.gql.tweet_detail(target_id, None)
    except Exception as e:
        logger.warning(f"[DirectForward/X] tweet {url} gql detail failed: {e}")
    if response:
        if isinstance(response, dict) and response.get("errors"):
            logger.warning(f"[DirectForward/X] tweet {url} gql detail errors: {response['errors']}")
        subtree = _focal_subtree(response)
        _walk(subtree or response)
        if out:
            return out

    # 2) Secondary fallback: the normal twikit model path (works for most
    #    authors; only authors with missing entity keys crash it).
    t = None
    try:
        t = await client.get_tweet_by_id(m.group(1))
    except Exception as e:
        logger.warning(f"[DirectForward/X] tweet {url} model fallback fetch failed: {e}")
    if t is not None:
        for med in (getattr(t, "media", None) or []):
            if str(getattr(med, "type", "")).lower() != "photo":
                continue
            u = getattr(med, "media_url", None) or getattr(med, "url", None)
            if u and str(u).startswith("http"):
                out.append(str(u))
    # Raw _data walk (works even when the .media property is quirky or
    # get_tweet_by_id failed mid-parse but returned something).
    data = getattr(t, "_data", None)
    if not out and isinstance(data, dict):
        legacy = data.get("legacy") or {}
        for section in ("extended_entities", "entities"):
            for med in (legacy.get(section, {}) or {}).get("media", []) or []:
                u = _photo_from_media_dict(med)
                if u and u not in out:
                    out.append(u)
    return out


async def _x_pairing_scan(text: str, sender_uid: str, state: dict,
                          bot_client, chat_id: int) -> bool:
    """Consume an X linking code; on match, link the SENDER and confirm.

    X relays the self-DM account automatically; this handshake adds *another*
    account: the operator sends the code from that account to the bot account,
    the Deno bridge sees it in that XChat conversation, and the worker links the
    sender's user id so its media is relayed too (XChat E2EE included)."""
    pending = _pending_pairs.get("x")
    if not pending:
        return False
    if pending["expires_at"] <= time.time():
        _pending_pairs.pop("x", None)
        return False
    if pending["code"] not in (text or ""):
        return False
    if not sender_uid:
        return False
    _set_pair(state, "x", sender_uid)
    _set_peer(state, "x", sender_uid)
    await _state_save_owned(state, {"x"})
    _pending_pairs.pop("x", None)
    try:
        await bot_client.send_message(
            chat_id=chat_id,
            text=(f"✅ **X / Twitter account linked!**\n\n"
                  f"Sender id `{sender_uid}` is now linked: media it DMs to the "
                  f"bot's X account (including XChat-encrypted) will be relayed. "
                  f"The self-DM account keeps working as before."),
        )
    except Exception as e:
        logger.warning(f"[DirectForward/X] linking confirmation failed: {e}")
    logger.info(f"[DirectForward/X] linked sender {sender_uid} via handshake code")
    return True


async def _x_process_message(client, m: dict, queue, chat_id, bot_client, premium_client, self_uid: str,
                             state: dict | None = None) -> None:
    """Process one raw self-DM message (dict from _x_fetch_self_messages).

    All relays are awaited before returning so the caller's cursor only advances
    once the media actually reached the queue worker (see ``_enqueue_relay``)."""
    state = state if state is not None else _load_state()
    self_label = f"x-user `{self_uid}`"
    msg_id = m.get("id", "?")
    futs: list = []
    try:
        # Linking handshake: a pending code sent to the self-DM is consumed here
        # instead of being relayed.
        if await _x_pairing_scan(m.get("text", "") or "", self_uid,
                                 state, bot_client, chat_id):
            return

        # 1) Tweet shared via DM → route through the yt-dlp pipeline, auto-picking
        #    the highest quality; the format keyboard is posted when the top format
        #    exceeds the upload ceiling; photo-only tweets deliver natively.
        tweet_url, tweet_text = _x_deep_find_tweet(m.get("attachment"))
        if tweet_url:
            author, author_id = _x_tweet_share_author(m.get("attachment"))
            media = _x_share_media(m.get("attachment"))
            header = _header_lines("X", self_label, author, author_id, tweet_url)
            photos = [mm["url"] for mm in media if mm["type"] == "photo"]
            has_video = any(mm["type"] == "video" for mm in media)
            if photos and not has_video:
                logger.info(f"[DirectForward/X] msg {msg_id}: photo-only tweet share -> {tweet_url}")
                futs.append(_enqueue_relay(queue, chat_id,
                               lambda ph=photos, h=header, b=tweet_text: _x_deliver_share_photos(
                                   client, bot_client, chat_id, ph, h, b)))
            else:
                logger.info(f"[DirectForward/X] msg {msg_id}: tweet share -> {tweet_url} (by @{author})")
                share_video = next((mm["url"] for mm in media if mm["type"] == "video"), None)
                futs.append(_enqueue_relay(queue, chat_id,
                               lambda u=tweet_url, h=header, b=tweet_text, sv=share_video:
                                   _x_deliver_tweet(client, bot_client, premium_client, chat_id, u, h, b, sv)))
            return

        # 2) Photo / video DM attachment → authenticated fetch via the twikit session.
        media_url, is_photo = _x_deep_find_media_url(m.get("attachment"))
        if media_url:
            header = _header_lines("X", self_label, None, None, None)
            futs.append(_enqueue_relay(queue, chat_id,
                           lambda u=media_url, p=is_photo, h=header, b=(m.get("text") or ""):
                               _x_deliver_dm_attachment(
                                   client, bot_client, chat_id, u, p, h, b)))
            return

        # 3) Plain text with links. Tweet URLs use the highest-quality pipeline;
        #    other links go through the generic yt-dlp relay.
        text = m.get("text", "") or ""
        urls = URL_RE.findall(text)
        for u in urls:
            header = _header_lines("X", self_label, None, None, u)
            if _x_is_tweet_url(u):
                futs.append(_enqueue_relay(queue, chat_id,
                               lambda u=u, h=header: _x_deliver_tweet(
                                   client, bot_client, premium_client, chat_id, u, h, "", None)))
            else:
                futs.append(_enqueue_relay(queue, chat_id,
                               lambda u=u, h=header: _download_and_deliver(
                                   bot_client, premium_client, chat_id, u, h, "")))
        if not urls:
            logger.info(f"[DirectForward/X] msg {msg_id}: no relayable media — skipped")
    finally:
        await _await_relays(futs)


async def _x_process_bridge_line(line: dict, client, queue, chat_id, bot_client, premium_client, self_uid: str,
                                 state: dict | None = None) -> None:
    """Process one canonical line from the XChat bridge's inbox file.

    Schema (see xchat_bridge.mjs):
      {"id": seq, "at": ms, "kind": "tweet", "url": "...", "text": ""}
      {"id": seq, "at": ms, "kind": "media", "media_url": "...", "is_photo": true, "text": ""}
      {"id": seq, "at": ms, "kind": "text", "text": "..."}
    Lines from another account's conversation also carry ``sender`` (their user
    id) and ``conv``. The self-DM (no ``sender``) is always relayed; a peer
    conversation is relayed only when that sender is linked (``state.x.peers``).
    Cursors are per-conversation (see ``_x_read_inbox``).

    *state* MUST be the worker's live state dict (not a throwaway ``_load_state()``):
    the pairing handshake adds ``peers`` to it, and the worker saves that same
    dict at the end of the poll — a separate dict would be clobbered (that bug
    made every linked account's messages show as 'unlinked … ignored')."""
    state = state if state is not None else _load_state()
    sender = str(line.get("sender") or "")
    is_self = (not sender) or (sender == str(self_uid))
    self_label = f"x-user `{self_uid}`" if is_self else f"x-user `{sender}`"
    msg_id = line.get("id", "?")
    kind = line.get("kind")
    futs: list = []
    try:
        # The linking code may arrive from the account being linked.
        if await _x_pairing_scan(line.get("text", "") or "", sender or self_uid,
                                 state, bot_client, chat_id):
            return

        # Relay gating: ignore conversations with accounts that aren't linked.
        if not is_self and str(sender) not in _get_peers(state, "x"):
            logger.info(f"[DirectForward/X] msg {msg_id} from unlinked {sender} — ignored")
            return

        if kind == "tweet":
            url = line.get("url", "")
            if not url:
                return
            header = _header_lines("X", self_label, None, None, url)
            futs.append(_enqueue_relay(queue, chat_id,
                           lambda u=url, h=header, b=line.get("text", ""): _x_deliver_tweet(
                               client, bot_client, premium_client, chat_id, u, h, b, None)))
            return

        if kind == "media":
            media_url = line.get("media_url", "")
            if media_url:
                header = _header_lines("X", self_label, None, None, None)
                futs.append(_enqueue_relay(queue, chat_id,
                               lambda u=media_url, p=bool(line.get("is_photo")), h=header,
                                      b=(line.get("text") or ""), mt=line.get("media_type"):
                                   _x_deliver_dm_attachment(
                                       client, bot_client, chat_id, u, p, h, b, mt)))
            else:
                # Encrypted DM media — the URL requires a media key the bridge does
                # not extract (yet). Log once and skip; never drop silently forever.
                logger.info(f"[DirectForward/X] msg {msg_id}: encrypted DM media without a URL — skipped")
            return

        if kind == "text":
            text = line.get("text", "") or ""
            urls = URL_RE.findall(text)
            for u in urls:
                header = _header_lines("X", self_label, None, None, u)
                if _x_is_tweet_url(u):
                    futs.append(_enqueue_relay(queue, chat_id,
                                   lambda u=u, h=header: _x_deliver_tweet(
                                       client, bot_client, premium_client, chat_id, u, h, "", None)))
                else:
                    futs.append(_enqueue_relay(queue, chat_id,
                                   lambda u=u, h=header: _download_and_deliver(
                                       bot_client, premium_client, chat_id, u, h, "")))
            if not urls:
                logger.info(f"[DirectForward/X] msg {msg_id}: bridge text with no links — skipped")
            return

        logger.info(f"[DirectForward/X] msg {msg_id}: bridge line kind {kind!r} not relayable — skipped")
    finally:
        await _await_relays(futs)


def _x_read_inbox(state: dict) -> list[dict]:
    """Parse cache/xchat_inbox.jsonl (created by the Deno XChat bridge). Returns
    lines not yet processed, ascending by timestamp.

    Cursor model — per conversation: XChat sequence ids are PER-CONVERSATION, so
    a single scalar cursor would collide across peers. The self-DM uses
    ``state["x"]["last_id"]`` (its ids are the legacy DM id space); each peer
    conversation the bridge emits carries ``conv`` and its own cursor under
    ``state["x"]["cursors"][conv]``. Missing file → []. Corrupt lines skipped."""
    inbox = getattr(config, "XCHAT_INBOX", "cache/xchat_inbox.jsonl")
    try:
        with open(inbox, "r", encoding="utf-8") as f:
            raw = f.readlines()
    except OSError:
        return []
    x = state.get("x", {}) if isinstance(state, dict) else {}
    self_cursor = int(x.get("last_id") or 0)
    cursors = x.get("cursors") or {}
    out = []
    for rl in raw:
        rl = rl.strip()
        if not rl:
            continue
        try:
            line = json.loads(rl)
        except (ValueError, TypeError):
            continue
        try:
            lid = int(line.get("id") or 0)
        except (TypeError, ValueError):
            continue
        conv = str(line.get("conv") or "")
        cur = int(cursors.get(conv, 0)) if conv else self_cursor
        if lid > cur:
            line["_id"] = lid
            out.append(line)
    out.sort(key=lambda ln: (int(ln.get("at") or 0), ln["_id"]))
    return out


def _bump_conv_cursor(state: dict, conv: str, lid) -> None:
    state.setdefault("x", {}).setdefault("cursors", {})[str(conv)] = str(lid)


async def _x_fetch_self_messages(client, conversation_id: str) -> list[dict]:
    """Fresh messages from the self-DM conversation, newest-first. Each item is
    the raw ``message_data`` dict plus an ``id`` key (the DM message id, which
    is the cursor).

    Self-healing (2026-11-23):
    - ``CookieConflict`` (duplicate ``__cf_bm`` in the shared httpx jar piles
      up from Cloudflare ``Set-Cookie`` on x.com responses) used to wedge the
      worker permanently silent — every poll returned ``[]`` until a restart.
      Now the jar is rebuilt from the on-disk xcookies (which never holds the
      duplicates) and the fetch is retried once.
    - ``ProxyError`` / timeouts (the residential proxy returning ``410 Gone``
      or flapping) fall back to ONE direct (no-proxy) fetch so a proxy outage
      does not stop the self-DM relay. Media fetches already go direct via the
      throwaway client; this makes the poll match."""
    try:
        response, _ = await client.v11.dm_conversation(conversation_id, None)
    except Exception as e:
        ename = type(e).__name__
        # CookieConflict: rebuild the in-memory jar from disk and retry once.
        if "CookieConflict" in ename or "CookieConflict" in repr(e):
            try:
                fresh = _x_jar_cookies()
                if fresh:
                    try:
                        client.http.cookies.clear()
                    except Exception:
                        pass
                    try:
                        client.set_cookies(fresh)
                    except Exception:
                        pass
                    logger.warning("[DirectForward/X] self-DM CookieConflict — "
                                   "rebuilt session jar from disk, retrying once")
                    try:
                        response, _ = await client.v11.dm_conversation(conversation_id, None)
                    except Exception as e2:
                        logger.warning(f"[DirectForward/X] self-DM conversation {conversation_id} "
                                       f"fetch failed after jar rebuild: {type(e2).__name__}: {e2!r}")
                        return []
                else:
                    logger.warning(f"[DirectForward/X] self-DM conversation {conversation_id} "
                                   f"fetch failed: {ename}: {e!r} (no fresh jar to rebuild from)")
                    return []
            except Exception as e2:
                logger.warning(f"[DirectForward/X] self-DM conversation {conversation_id} "
                               f"fetch failed: {ename}: {e!r} (rebuild failed: {e2!r})")
                return []
        elif ("ProxyError" in ename or "ProxyError" in repr(e)
              or "ConnectTimeout" in ename or "ReadTimeout" in ename
              or "ConnectError" in ename):
            # Proxy outage: arm the breaker (logs ONE actionable warning per
            # outage, re-probed every 30 min) and retry this fetch direct so
            # the current poll still delivers. Only blame the proxy when one
            # is configured — with DIRECT_FORWARD_PROXY unset this is a plain
            # network blip and the retry below is just a second attempt.
            if getattr(config, "DIRECT_FORWARD_PROXY", None):
                _note_proxy_failure(f"{ename}: {e!r}"[:160])
            try:
                _patch_twikit_transaction_host()
                from twikit import Client as _XClient
                direct = _XClient(language="en-US")
                fresh = _x_jar_cookies()
                if fresh:
                    direct.set_cookies(fresh)
                else:
                    # Fall back to copying the live session cookies.
                    try:
                        direct.http.cookies = client.http.cookies
                    except Exception:
                        pass
                response, _ = await direct.v11.dm_conversation(conversation_id, None)
            except Exception as e2:
                # Log the TYPE, not just str(e): some transport errors carry an
                # empty message and "fetch failed: " alone is undiagnosable.
                logger.warning(f"[DirectForward/X] self-DM conversation {conversation_id} "
                               f"fetch failed: {type(e2).__name__}: {e2!r} (direct retry also failed)")
                return []
        else:
            # Log the TYPE, not just str(e): some transport errors carry an
            # empty message and "fetch failed: " alone is undiagnosable.
            logger.warning(f"[DirectForward/X] self-DM conversation {conversation_id} "
                           f"fetch failed: {ename}: {e!r}")
            return []
    timeline = (response.get("conversation_timeline") or {}).get("entries") or []
    msgs = []
    for entry in timeline:
        msg = entry.get("message") or {}
        m = msg.get("message_data") or {}
        if m:
            msgs.append({"id": msg.get("id", ""), **m})
    msgs.sort(key=lambda x: str(x.get("id", "")), reverse=True)
    return msgs


async def _x_deliver_share_photos(client, bot_client, chat_id, photo_urls, header_lines, body):
    """Deliver a photo-only tweet's images natively from the share CDN (yt-dlp
    exposes no video stream for these). Fetched through the authenticated
    twikit session; group-sent when there is more than one."""
    caption, followups = _compose_caption(header_lines, body)
    files = []
    os.makedirs("cache", exist_ok=True)
    try:
        for i, url in enumerate(photo_urls):
            try:
                data = await _x_fetch_auth_bytes(client, url)
                if not _x_media_payload_ok(data, is_photo=True):
                    raise RuntimeError("empty / interstitial payload")
            except Exception as e:
                logger.warning(f"[DirectForward/X] share photo {i} failed: {e} — skipping")
                continue
            path = f"cache/df_x_photo_{int(time.time() * 1000)}_{i}.jpg"
            with open(path, "wb") as f:
                f.write(data)
            files.append(path)
        if not files:
            raise RuntimeError("no share photos could be fetched")
        sent_msg = None
        if len(files) == 1:
            sent_msg = await bot_client.send_photo(
                chat_id=chat_id, photo=files[0], caption=caption)
        else:
            from pyrogram.types import InputMediaPhoto
            group = [InputMediaPhoto(p, caption=caption if j == 0 else "") for j, p in enumerate(files)]
            try:
                sent = await bot_client.send_media_group(chat_id=chat_id, media=group)
                sent_msg = sent[0] if sent else None
            except Exception:
                # One corrupt item inside the group can fail the whole call —
                # send the survivors individually instead of dropping them all.
                sent_any = False
                for j, p in enumerate(files):
                    try:
                        m = await bot_client.send_photo(
                            chat_id=chat_id, photo=p,
                            caption=caption if not sent_any else "")
                        if sent_msg is None:
                            sent_msg = m
                        sent_any = True
                    except Exception as e:
                        logger.warning(f"[DirectForward/X] photo {j} individual send failed: {e}")
                if not sent_any:
                    raise
        await _send_followups(bot_client, chat_id, followups,
                              reply_to_message_id=getattr(sent_msg, "id", None))
        logger.info(f"[DirectForward/X] ✅ relayed {len(files)} share photo(s) -> {chat_id}")
    finally:
        for p in files:
            try:
                os.remove(p)
            except Exception:
                pass


async def _x_deliver_dm_attachment(client, bot_client, chat_id, media_url, is_photo,
                                   header_lines, body="", media_type=None):
    """Fetch a DM attachment through the authenticated twikit session and send it.

    The bridge carries X's numeric media type (1 image, 2 gif, 3 video,
    4 audio, 5 file, 6 svg). Older lines only had ``is_photo``; those keep the
    old photo/video mapping.
    """
    caption, followups = _compose_caption(header_lines, body)
    data = await _x_fetch_auth_bytes(client, media_url)
    if not _x_media_payload_ok(data, is_photo, media_type):
        raise RuntimeError(f"DM attachment invalid payload ({len(data)}B)")
    try:
        mt = int(media_type) if media_type is not None else (1 if is_photo else 3)
    except (TypeError, ValueError):
        mt = 1 if is_photo else 3
    if mt == 1:
        ext, attachment_kind = ".jpg", "photo"
    elif mt == 2:
        ext, attachment_kind = ".gif", "gif"
    elif mt == 4:
        ext, attachment_kind = ".m4a", "audio"
    elif mt == 5:
        ext, attachment_kind = ".bin", "document"
    elif mt == 6:
        ext, attachment_kind = ".svg", "document"
    else:
        ext, attachment_kind = ".mp4", "video"
    path = f"cache/df_x_dm_{int(time.time() * 1000)}{ext}"
    os.makedirs("cache", exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    try:
        if attachment_kind == "photo":
            sent_msg = await bot_client.send_photo(
                chat_id=chat_id, photo=path, caption=caption)
        elif attachment_kind == "gif":
            sent_msg = await bot_client.send_animation(
                chat_id=chat_id, animation=path, caption=caption)
        elif attachment_kind == "audio":
            sent_msg = await bot_client.send_audio(
                chat_id=chat_id, audio=path, caption=caption)
        elif attachment_kind == "document":
            sent_msg = await bot_client.send_document(
                chat_id=chat_id, document=path, caption=caption)
        else:
            sent_msg = await bot_client.send_video(
                chat_id=chat_id, video=path, caption=caption,
                **_video_upload_kwargs(path))
        await _send_followups(bot_client, chat_id, followups,
                              reply_to_message_id=getattr(sent_msg, "id", None))
    finally:
        for candidate in (path, f"{os.path.splitext(path)[0]}_thumb.jpg"):
            try:
                os.remove(candidate)
            except Exception:
                pass


async def _x_deliver_tweet(client, bot_client, premium_client, chat_id, url, header_lines, body, share_video_url=None):
    """Deliver a tweet link via the yt-dlp pipeline, auto-picking the HIGHEST
    available quality. When the top format exceeds the upload ceiling (2 GB bot
    / 4 GB Premium) the format-selection keyboard is posted instead. When
    yt-dlp exposes no video stream (photo-only tweets) callers deliver the
    share's images natively before ever reaching here; if yt-dlp itself fails
    while the share carried a video variant, that mp4 is delivered natively so
    the message is never dropped."""
    from utils.downloader import extract_formats, download_media
    from utils.uploader_handler import process_split_and_upload, _BOT_HARD, _PREMIUM_HARD
    from modules.downloader_handler import build_format_keyboard

    loop = asyncio.get_event_loop()
    cache_id = f"x_{uuid.uuid4().hex[:8]}"
    caption, followups = _compose_caption(header_lines, body)
    task_dirs = set()

    try:
        extract_err = None
        try:
            data = await loop.run_in_executor(None, extract_formats, url)
        except Exception as e:
            extract_err = str(e)
            logger.warning(f"[DirectForward/X] tweet {url} extract failed: {e}")
            data = None

        videos = (data or {}).get("videos") or []
        if not videos:
            if share_video_url:
                logger.info(f"[DirectForward/X] tweet {url}: no yt-dlp video formats "
                            f"— falling back to the share's own mp4")
                return await _x_deliver_dm_attachment(client, bot_client, chat_id,
                                                      share_video_url, False, header_lines)
            # Platform-removed content (deleted / protected / suspended) gets
            # its own notice so the operator can tell it apart from a
            # photo-only tweet or a transient extractor failure. Skip the
            # photo-fallback GraphQL walk for these — it costs private-API
            # calls and cannot succeed on a gone tweet.
            if extract_err and _is_tweet_removed(extract_err):
                logger.warning(f"[DirectForward/X] tweet {url}: appears removed on X "
                               f"({extract_err[:160]}) — relaying removed-notice")
                full = _full_text(header_lines, body)
                note = (f"{full}\n\n"
                        f"🗑️ *Removed on X* — this tweet appears deleted, protected, "
                        f"suspended, or otherwise unavailable to the extractor "
                        f"(`{extract_err[:180]}`). No media to relay.")
                if not await send_rich_text(chat_id, [], note):
                    for i in range(0, len(note), 4096):
                        await bot_client.send_message(chat_id=chat_id, text=note[i:i + 4096])
                return
            photo_urls = await _x_fallback_photos(client, url)
            if photo_urls:
                logger.info(f"[DirectForward/X] tweet {url}: no yt-dlp video formats "
                            f"— delivering {len(photo_urls)} photo(s) natively")
                return await _x_deliver_share_photos(client, bot_client, chat_id,
                                                     photo_urls, header_lines, body)
            # Neither yt-dlp nor the twikit fallback produced media. Never drop
            # the share silently and never let the queue task crash — relay a
            # text-only notice so the operator still gets the tweet.
            logger.warning(f"[DirectForward/X] tweet {url}: no video and no photo fallback "
                           f"— relaying text-only")
            full = _full_text(header_lines, body)
            note = (f"{full}\n\n"
                    f"⚠️ *No downloadable media* — this tweet exposes no video "
                    f"stream to yt-dlp and the photo fallback failed.")
            if not await send_rich_text(chat_id, [], note):
                for i in range(0, len(note), 4096):
                    await bot_client.send_message(chat_id=chat_id, text=note[i:i + 4096])
            return

        audios = (data or {}).get("audios") or []
        best_audio_id = (data or {}).get("best_audio_format_id")
        top = videos[0]

        # Upload ceiling: 4 GB via the Premium userbot when available, else the
        # bot's hard 2 GB cap. The relay always passes premium_allowed=True.
        ceiling = _PREMIUM_HARD if premium_client else _BOT_HARD

        if top.get("bytes") and top["bytes"] <= ceiling:
            task_dirs.add(f"cache/{cache_id}")
            result = await loop.run_in_executor(
                None, download_media, url, top["format_id"], "v", cache_id, None, None,
                top.get("height"), best_audio_id, bool(top.get("muxed")), top.get("bytes"),
            )
            file_path = result["file_path"]
            desc = (result.get("description") or "").strip()
            if desc and desc not in (body or ""):
                body = f"{body}\n\n{desc}" if body else desc
                caption, followups = _compose_caption(header_lines, body)
            # yt-dlp's prepare_filename can report a path that does not match
            # the file on disk: a long non-ASCII (e.g. Persian) title can be
            # truncated by the filesystem, and photo entries carry an unknown
            # ".NA" extension. send_photo/send_video then fall back to treating
            # the string as a file_id and raise
            # "does not represent an existing local file". Resolve the real
            # media file from the per-download task dir (it holds exactly this
            # download) before probing/sending.
            if not os.path.exists(file_path):
                import glob as _glob
                task_dir = f"cache/{cache_id}"
                cands = [p for p in _glob.glob(os.path.join(task_dir, "*"))
                         if not p.endswith((".part", ".ytdl", ".tmp", ".part-Frag"))]
                if cands:
                    file_path = max(cands, key=lambda p: os.path.getsize(p))
                    logger.info(f"[DirectForward/X] resolved on-disk media {file_path!r} "
                                f"(prepare_filename gave a missing path)")
            # Classify by CONTENT (ffprobe stream kinds + image magic) instead
            # of the 320×320 probe sentinel, which is returned both for a real
            # 320×320 video and for a file with no video stream — that ambiguity
            # is what put an mp3 into send_photo ([400 PHOTO_EXT_INVALID],
            # 2026-10-11). Photo posts on X are delivered natively elsewhere;
            # this branch only sees what yt-dlp produced.
            from utils.downloader import classify_media_file, ensure_photo_path

            kind = classify_media_file(file_path)
            if not os.path.exists(file_path):
                logger.warning(f"[DirectForward/X] tweet {url}: downloaded media missing "
                               f"({file_path!r}) — falling back")
                if share_video_url:
                    return await _x_deliver_dm_attachment(client, bot_client, chat_id,
                                                          share_video_url, False, header_lines)
                await bot_client.send_message(
                    chat_id=chat_id,
                    text=f"{caption}\n\n⚠️ *Download failed* — the media could not be located on disk.")
                return
            sent_msg = None
            if kind == "image":
                photo_path = ensure_photo_path(file_path)
                if photo_path:
                    sent_msg = await bot_client.send_photo(
                        chat_id=chat_id, photo=photo_path, caption=caption)
                else:
                    sent_msg = await bot_client.send_document(
                        chat_id=chat_id, document=file_path, caption=caption)
            elif kind == "audio":
                sent_msg = await bot_client.send_audio(
                    chat_id=chat_id, audio=file_path, caption=caption,
                    title=(result.get("title") or "Media")[:64],
                    performer=(result.get("uploader") or "")[:64] or None,
                    thumb=result.get("thumb_path"),
                    duration=int(result.get("duration") or 0) or None,
                )
            else:
                sent_msg = await process_split_and_upload(
                    bot_client=bot_client,
                    premium_client=premium_client,
                    chat_id=chat_id,
                    file_path=file_path,
                    action="v" if kind == "video" else "d",
                    title=result.get("title", "Media"),
                    uploader=result.get("uploader", "Unknown"),
                    duration=result.get("duration", 0) if kind == "video" else 0,
                    thumb_path=result.get("thumb_path"),
                    progress_msg=None,
                    delete_progress_after=True,
                    caption=caption,
                    premium_allowed=True,
                )
            await _send_followups(bot_client, chat_id, followups,
                                  reply_to_message_id=getattr(sent_msg, "id", None))
            logger.info(f"[DirectForward/X] ✅ relayed tweet {url} (top {top['quality']}) -> {chat_id}")
            return

        # Over the ceiling: post the format-selection keyboard so the operator
        # can pick a smaller quality. The relay chat is the operator's chat, so
        # a posted keyboard is tappable; the dl: callback handles the download.
        cache_key = f"x_{uuid.uuid4().hex[:8]}"
        DOWNLOAD_CACHE[cache_key] = {
            "url": url,
            "title": data.get("title", "Media"),
            "videos": videos,
            "audios": audios,
            "thumbnail_url": data.get("thumbnail"),
            "custom_filename": None,
            "best_audio_format_id": best_audio_id,
            "origin_message_id": None,
        }
        keyboard = build_format_keyboard(cache_key, videos, audios, premium_allowed=True)
        header_txt = "\n".join(line for line in header_lines if line)
        await bot_client.send_message(
            chat_id=chat_id,
            text=(f"⚠️ **{data.get('title', 'This tweet')}** is over the upload ceiling "
                  f"({top['size_str']}) at its best quality. Pick a smaller format:\n\n{header_txt}"),
            reply_markup=keyboard,
        )
        await _send_followups(bot_client, chat_id, followups)
        logger.info(f"[DirectForward/X] ⚠️ tweet {url} over ceiling — posted format keyboard")
    finally:
        for task_dir in task_dirs:
            if os.path.exists(task_dir):
                try:
                    import shutil
                    shutil.rmtree(task_dir)
                except Exception:
                    pass


async def _twitter_worker(bot_client, premium_client, chat_id: int, queue) -> None:
    try:
        from twikit import Client as XClient
    except ImportError:
        logger.error("[DirectForward/X] twikit is not installed "
                     "(pip install twikit) — X direct-forward disabled.")
        return

    # Boot from the shared xcookies jar — the same session yt-dlp uses and
    # keeps warm via write-back. No username/password, no separate bot account.
    cookies = _x_jar_cookies()
    uid = _x_twid_user_id(cookies)
    if not uid or not cookies.get("auth_token"):
        logger.error("[DirectForward/X] no usable session in the xcookies jar "
                     "(need auth_token + twid cookies). Upload a fresh jar via "
                     "Admin → Cookies — X direct-forward disabled.")
        return
    conv_id = f"{uid}-{uid}"

    x_proxy = getattr(config, "DIRECT_FORWARD_PROXY", None)

    def _build_x_client(with_proxy: bool):
        """Build an X client, honouring the proxy circuit breaker.

        twikit < 2.x had no proxy kwarg; fall back to a direct client then."""
        _patch_twikit_transaction_host()
        if with_proxy and x_proxy:
            try:
                return XClient(language="en-US", proxy=x_proxy)
            except TypeError:  # older twikit without a proxy kwarg
                logger.warning("[DirectForward/X] twikit has no proxy support — "
                               "DIRECT_FORWARD_PROXY ignored for X")
        return XClient(language="en-US")
    client_uses_proxy = bool(x_proxy)
    client = _build_x_client(client_uses_proxy)
    try:
        client.set_cookies(cookies)
    except Exception as e:
        logger.error(f"[DirectForward/X] could not apply xcookies: {e} — X direct-forward disabled.")
        return

    state = _load_state()
    if "x" not in state or "last_id" not in state.get("x", {}):
        state.setdefault("x", {"last_id": "0"})
        await _state_save_owned(state, {"x"})
        logger.info("[DirectForward/X] first run — priming cursor, backlog is skipped.")
        try:
            msgs = await _x_fetch_self_messages(client, conv_id)
            if msgs:
                _bump_cursor(state, "x", int(msgs[0]["id"]))
                await _state_save_owned(state, {"x"})
        except Exception as e:
            logger.warning(f"[DirectForward/X] priming peek failed: {e}")

    # Track the applied cookie set so a mid-run xcookies re-upload (Admin →
    # Cookies → X/Twitter → Replace, or write-back rotation) is picked up on
    # the NEXT poll with no bot restart. The jar stays locked 0o444 — we only
    # read it; yt-dlp owns the write-back merge.
    applied_sig = _x_cookies_signature(cookies)

    poll = max(60, config.DIRECT_FORWARD_POLL_SECONDS)
    logger.info(f"[DirectForward/X] polling your X self-DM "
                f"(conversation `{conv_id}`, your account id `{uid}`) "
                f"every ~{poll}s (jittered ±{config.DIRECT_FORWARD_POLL_JITTER_PCT}%)")

    while True:
        try:
            # Proxy circuit breaker: while it is open the poll runs direct (no
            # proxy) instead of paying a failed CONNECT every 5 minutes. When
            # the 30-minute window expires, probe the proxy once; a renewed
            # subscription flips the worker back to proxied polls with no
            # restart, a still-dead endpoint re-arms the window silently.
            if x_proxy and client_uses_proxy != _proxy_usable():
                want_proxy = _proxy_usable()
                if want_proxy:
                    ok = await asyncio.get_event_loop().run_in_executor(
                        None, _probe_proxy, x_proxy)
                    if ok:
                        _note_proxy_success()
                    else:
                        _note_proxy_failure("health probe failed")
                        want_proxy = False
                if want_proxy != client_uses_proxy:
                    client_uses_proxy = want_proxy
                    client = _build_x_client(client_uses_proxy)
                    try:
                        if cookies:
                            client.set_cookies(cookies)
                    except Exception as e:
                        logger.warning(f"[DirectForward/X] could not apply xcookies on rebuild: {e}")
                    cipher = "with" if client_uses_proxy else "without"
                    logger.info(f"[DirectForward/X] rebuilt X client {cipher} the proxy")

            # Live jar reload: pick up a mid-run cookie re-upload (admin
            # replace or yt-dlp write-back rotation) on the next poll. If the
            # twid changes, the account itself changed → rebuild the client and
            # re-prime so the watched conversation tracks the new account.
            fresh = _x_jar_cookies()
            if fresh and _x_cookies_signature(fresh) != applied_sig:
                new_uid = _x_twid_user_id(fresh)
                if new_uid and new_uid != uid:
                    logger.info(f"[DirectForward/X] xcookies switched account "
                                f"({uid} -> {new_uid}) — rebuilding client")
                    uid, conv_id = new_uid, f"{new_uid}-{new_uid}"
                    if x_proxy and client_uses_proxy != _proxy_usable():
                        client_uses_proxy = _proxy_usable()
                    client = _build_x_client(client_uses_proxy)
                    client.set_cookies(fresh)
                    state = _load_state()
                    # A different account means a fresh cursor/peer universe.
                    # setdefault() was a no-op because "x" always exists, so
                    # the old account's cursor and linked peers leaked into the
                    # new account (sequence ids are account-local).
                    xstate = state.setdefault("x", {})
                    xstate.update({
                        "last_id": "0",
                        "cursors": {},
                        "peers": {},
                        "fail_counts": {},
                    })
                    await _state_save_owned(state, {"x"})
                    try:
                        msgs = await _x_fetch_self_messages(client, conv_id)
                        if msgs:
                            _bump_cursor(state, "x", int(msgs[0]["id"]))
                            await _state_save_owned(state, {"x"})
                    except Exception as e:
                        logger.warning(f"[DirectForward/X] re-prime peek failed: {e}")
                else:
                    try:
                        client.set_cookies(fresh)
                        logger.info("[DirectForward/X] xcookies jar changed — re-applied session")
                    except Exception as e:
                        logger.warning(f"[DirectForward/X] could not re-apply new xcookies: {e}")
                cookies, applied_sig = fresh, _x_cookies_signature(fresh)

            state = _load_state()
            last_seen = _cursor(state, "x")

            # Primary source: the XChat bridge's inbox file. The Deno sidecar
            # reads the XChat-encrypted self-DM that twikit's legacy DM API
            # cannot; its sequence ids live in the same id space as the legacy
            # DM ids, so the shared cursor dedupes. Fall back to the twikit
            # poll only when the bridge has never produced a file.
            bridge_inbox = getattr(config, "XCHAT_INBOX", "cache/xchat_inbox.jsonl")
            bridge_present = (
                os.path.exists(bridge_inbox)
                or os.path.exists("cache/xchat_bridge_state.json")
            )
            bridge_lines = _x_read_inbox(state)
            if bridge_present:
                # At-least-once: do NOT advance the cursor past a relay that
                # raised, so the next poll retries it (the old code bumped
                # unconditionally and silently dropped failed sends). A 3-strike
                # cap prevents one permanently-bad message from blocking the
                # whole queue forever. Cursor is per-conversation.
                fail_counts = state.setdefault("x", {}).setdefault("fail_counts", {})

                def _advance(line):
                    if line.get("conv"):
                        _bump_conv_cursor(state, line["conv"], line["_id"])
                    else:
                        _bump_cursor(state, "x", line["_id"])

                for line in bridge_lines:
                    lid = line.get("_id")
                    # Sequence ids are per-conversation (both self and peer
                    # cursors), so failure strikes must be too.  Keying only
                    # on the numeric id let one conversation's success clear
                    # another conversation's strikes (or borrow its strikes).
                    fkey = f"bridge:{line.get('conv') or 'self'}:{lid}"
                    # Refresh the watchdog heartbeat per line: a big backlog now
                    # blocks the worker while each relay actually runs, which can
                    # exceed the 30-min silence threshold on its own.
                    mark_worker_alive("x")
                    try:
                        await _x_process_bridge_line(line, client, queue, chat_id,
                                                     bot_client, premium_client, uid, state)
                        fail_counts.pop(fkey, None)
                        _advance(line)
                        # Persist EACH completed relay, not just the batch end.
                        # A backlog can take many minutes; a restart mid-batch
                        # used to rewind the cursor to the batch start and
                        # re-relay everything already sent (observed 2026-12-09:
                        # five duplicates after a deploy restart). The write is
                        # a ~15 KB atomic merge, cheap next to the download it
                        # just completed.
                        await _state_save_owned(state, {"x"})
                    except Exception as e:
                        n = int(fail_counts.get(fkey, 0)) + 1
                        fail_counts[fkey] = n
                        logger.error(f"[DirectForward/X] bridge message {line.get('id')} "
                                     f"failed (attempt {n}): {e}")
                        if n >= 3:
                            logger.warning(f"[DirectForward/X] bridge message {line.get('id')} "
                                           f"failed 3x — skipping to unblock the queue "
                                           f"(cursor advanced).")
                            fail_counts.pop(fkey, None)
                            _advance(line)
                            await _state_save_owned(state, {"x"})
                        else:
                            break  # leave this and the rest for the next poll
                await _state_save_owned(state, {"x"})
                # A completed bridge poll with no new messages still proves
                # this worker is alive. Without this the bridge-only path only
                # stamped the heartbeat while relaying lines, so 30 quiet
                # minutes produced a false "X silent" watchdog alert.
                mark_worker_alive("x")
                await wait_if_stopped()
                await asyncio.sleep(_poll_interval())
                continue

            msgs = await _x_fetch_self_messages(client, conv_id)
            new_msgs = sorted(
                (m for m in msgs if int(m.get("id") or 0) > last_seen),
                key=lambda m: int(m["id"]),
            )
            fail_counts = state.setdefault("x", {}).setdefault("fail_counts", {})
            for m in new_msgs:
                mid = str(m["id"])
                try:
                    await _x_process_message(client, m, queue, chat_id, bot_client, premium_client, uid, state)
                    fail_counts.pop(mid, None)
                except Exception as e:
                    n = int(fail_counts.get(mid, 0)) + 1
                    fail_counts[mid] = n
                    logger.error(f"[DirectForward/X] message {m['id']} failed (attempt {n}): {e}")
                    if n < 3:
                        # Persist the strike BEFORE breaking: the save below is
                        # inside the loop, so an unpersisted counter restarted at
                        # 1 every poll and the 3-strike give-up never fired —
                        # one bad tweet wedged the whole X relay forever.
                        await _state_save_owned(state, {"x"})
                        break  # do not advance past it — retried next poll
                    logger.warning(f"[DirectForward/X] message {m['id']} failed 3x — skipping "
                                   f"to unblock the queue (cursor advanced).")
                    fail_counts.pop(mid, None)
                _bump_cursor(state, "x", int(m["id"]))
                await _state_save_owned(state, {"x"})  # merge-only: never clobber IG/TikTok cursors
        except Exception as e:
            logger.error(f"[DirectForward/X] poll error: {e}")
            await asyncio.sleep(min(600, _poll_interval()))

        mark_worker_alive("x")
        await wait_if_stopped()
        await asyncio.sleep(_poll_interval())
