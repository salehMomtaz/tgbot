"""
Shared constants, delivery helpers, and utility functions for direct-forward.

Mirrors the original modules/direct_forward.py delivery helpers section exactly.
"""

import asyncio
import logging
import os
import random
import re
import shutil

import config

from utils.rich_media import send_rich_text

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"']+")
# xma share targets can point at reels/posts (/reel/, /p/, /tv/) OR stories
# (/stories/<user>/<media_id>/). yt-dlp handles all of them (stories via the
# cookie jar); the important part is we never fail to SEE the link.
IG_POST_RE = re.compile(r"(instagram\.com/(?:reel|reels|p|tv|stories)/[^\s?]+)")

TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_RICH_TEXT_LIMIT = 32768

# Magic-byte photo signatures (the same class of check as
# thumbnails.py::_looks_like_image). Extensions lie: yt-dlp can hand us a
# photo post whose file has NO .jpg/.png suffix, and a 320×320 probe result is
# ambiguous (probe_video_dimensions returns it both for a real 320×320 video
# and for a file with no video stream at all) → Telegram rejects with
# [400 PHOTO_EXT_INVALID] (seen 2026-09-04 on a TikTok photo share and again
# 2026-10-11 when a photo-mode post's soundtrack mp3 was sent as a photo).
# The relay now classifies by CONTENT via
# utils.downloader.classify_media_file; these helpers remain for the callers
# that only need an image-type answer.
_PHOTO_MAGIC = (
    (b"\xff\xd8\xff", ".jpg"),          # JPEG
    (b"\x89PNG\r\n\x1a\n", ".png"),    # PNG
    (b"RIFF", ".webp"),                 # WebP (RIFF....WEBP)
    (b"GIF8", ".gif"),                  # GIF
)


def sniff_image_extension(path: str) -> str | None:
    """Return '.jpg'/'.png'/'.webp'/'.gif' when the file at ``path`` starts
    with a known image magic signature, else None. Best-effort: any I/O
    error means "not an image"."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except Exception:
        return None
    if not head:
        return None
    for magic, ext in _PHOTO_MAGIC:
        if head.startswith(magic):
            # WebP needs the WEBP tag in bytes 8-12; RIFF alone could be WAV.
            if ext == ".webp" and b"WEBP" not in head:
                continue
            return ext
    return None


def normalize_photo_file(file_path: str) -> str:
    """Ensure a photo file on disk carries an extension Telegram accepts.

    ``send_photo`` requires the *file name* to end in a photo extension when
    the media can't be inferred otherwise. If the sniffed image type differs
    from the current suffix, the file is RENAMED (same dir, same stem, new
    extension) and the new path is returned; on any mismatch-free/no-image
    case the input path is returned unchanged.
    """
    ext = sniff_image_extension(file_path)
    if not ext:
        return file_path
    base, cur = os.path.splitext(file_path)
    if cur.lower() == ext:
        return file_path
    # cur may be "" (no extension), ".bin", ".image", ".mp4"-on-a-jpeg, etc.
    new_path = base + ext
    try:
        if os.path.exists(new_path):
            os.remove(new_path)
        os.rename(file_path, new_path)
        return new_path
    except Exception:
        return file_path


def _poll_interval() -> float:
    """Effective delay between inbox sweeps: base ± jitter.

    Instagram flags machine-perfect fixed-cadence polling far more easily than
    a humanized, jittered several-minute rhythm (instagrapi best-practices:
    read-only monitoring should poll "several minutes rather than seconds").
    """
    base = max(60, config.DIRECT_FORWARD_POLL_SECONDS)
    jitter_pct = max(0, min(90, getattr(config, "DIRECT_FORWARD_POLL_JITTER_PCT", 40)))
    if jitter_pct:
        base *= random.uniform(1 - jitter_pct / 100, 1 + jitter_pct / 100)
    return base


def _tt_poll_interval() -> float:
    """Reconnect cadence for the TikTok IM WebSocket, honoring the TikTok
    dedicated knobs (TIKTOK_DIRECT_POLL_SECONDS / TIKTOK_DIRECT_POLL_JITTER_PCT).
    Kept separate from _poll_interval so Instagram/X and TikTok can be tuned
    independently; both stay humanized with the same ±jitter discipline."""
    base = max(60, getattr(config, "TIKTOK_DIRECT_POLL_SECONDS", config.DIRECT_FORWARD_POLL_SECONDS))
    jitter_pct = max(0, min(90, getattr(config, "TIKTOK_DIRECT_POLL_JITTER_PCT", 40)))
    if jitter_pct:
        base *= random.uniform(1 - jitter_pct / 100, 1 + jitter_pct / 100)
    return base


def _activity_stamp(thread) -> str:
    """Serialize a thread's last_activity_at for the state watermark map."""
    last_act = getattr(thread, "last_activity_at", None)
    try:
        return last_act.isoformat() if last_act else ""
    except Exception:
        return ""


class _NullStatusMessage:
    """Stand-in for a Pyrogram status message: the download queue wants
    something it can edit, background relays have nothing to edit."""
    async def edit_text(self, _text: str) -> None:
        return


def _chunk_text(text: str, limit: int) -> list[str]:
    """Split *text* into <= limit-char chunks on paragraph/word boundaries."""
    if not text:
        return []
    chunks = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip()
    return chunks


def _full_text(header_lines: list[str], body: str) -> str:
    """The post text first, then the relay header (A then B)."""
    header = "\n".join(line for line in (header_lines or []) if line)
    body = (body or "").strip()
    if header and body:
        return f"{body}\n\n{header}"
    return body or header


def _compose_caption(header_lines: list[str], body: str) -> tuple[str, list[str]]:
    """Return (media_caption, followup_texts).

    Short text (≤1024) rides on the media itself as ``A (post text) + B
    (relay header)``. Longer text is NOT spliced onto the media: the media is
    sent as a normal media message (so it stays in Telegram's Media tab) with
    only the relay header as its caption, and the full ``A + B`` text follows
    as a **rich text reply** to that media message (we had learned the hard way
    that media inside a rich message disappears from the Media tab).
    """
    header = "\n".join(line for line in header_lines if line)
    body = (body or "").strip()
    if not body:
        if len(header) > TELEGRAM_CAPTION_LIMIT:
            # A long URL can make the relay header itself exceed Telegram's
            # 1024-char media caption limit. Truncate the caption to the last
            # complete line that fits and send the full header as follow-up.
            short = header[:TELEGRAM_CAPTION_LIMIT - 1]
            cut = short.rfind("\n")
            if cut > TELEGRAM_CAPTION_LIMIT // 2:
                short = short[:cut]
            return short + "…", [header]
        return header, []
    full = f"{body}\n\n{header}" if header else body
    if len(full) <= TELEGRAM_CAPTION_LIMIT:
        return full, []
    if len(header) > TELEGRAM_CAPTION_LIMIT:
        short = header[:TELEGRAM_CAPTION_LIMIT - 1]
        cut = short.rfind("\n")
        if cut > TELEGRAM_CAPTION_LIMIT // 2:
            short = short[:cut]
        return short + "…", [f"{body}\n\n{header}" if header else body]
    return header, [f"{body}\n\n{header}" if header else body]


async def _send_followups(bot_client, chat_id: int, followups: list[str],
                          reply_to_message_id=None) -> None:
    """Send caption overflow as ONE rich message replying to the delivered
    media (32k chars), falling back to 4096-char chunks when rich is rejected."""
    for text in followups:
        if not text:
            continue
        if len(text) <= TELEGRAM_RICH_TEXT_LIMIT:
            if await send_rich_text(chat_id, [], text,
                                    reply_to_message_id=reply_to_message_id):
                continue
        first = True
        for i in range(0, len(text), TELEGRAM_TEXT_LIMIT):
            chunk = text[i:i + TELEGRAM_TEXT_LIMIT]
            try:
                await bot_client.send_message(
                    chat_id=chat_id, text=chunk,
                    reply_to_message_id=(reply_to_message_id if first else None))
                first = False
            except Exception as e:
                logger.warning(f"[DirectForward] follow-up message failed: {e}")


async def deliver_tiktok_photo(bot_client, chat_id: int, item_id: str,
                               header_lines: list[str], body: str = "",
                               reply_to_message_id=None,
                               info: dict | None = None) -> bool:
    """Deliver a TikTok photo-mode post: all slides + caption, then the
    soundtrack as its own follow-up message.

    Returns False when the item is not a photo post (or nothing was
    downloadable), so the caller can fall back to the normal video/audio path.
    """
    from utils.downloader.tiktok_photo import fetch_embed_info, download_photo_assets
    from utils.filenames import sanitize_filename

    loop = asyncio.get_event_loop()
    try:
        if info is None:
            info = await loop.run_in_executor(None, fetch_embed_info, item_id)
        if not info or not info.get("is_photo"):
            return False
        caption_body = (body or "").strip()
        post_caption = (info.get("caption") or "").strip()
        if post_caption and post_caption not in caption_body:
            caption_body = (f"{caption_body}\n\n{post_caption}"
                            if caption_body else post_caption)

        safe_item = sanitize_filename(str(item_id), fallback="tt")
        dest = f"cache/tt_photo_{safe_item}"
        files, audio_path, cover_path = await loop.run_in_executor(
            None, download_photo_assets, info, dest)
        if not files:
            return False

        caption, followups = _compose_caption(header_lines, caption_body)
        sent_msg = None
        if len(files) == 1:
            sent_msg = await bot_client.send_photo(
                chat_id=chat_id, photo=files[0], caption=caption,
                reply_to_message_id=reply_to_message_id)
        else:
            from pyrogram.types import InputMediaPhoto
            group = [InputMediaPhoto(p, caption=caption if j == 0 else "")
                     for j, p in enumerate(files)]
            try:
                sent = await bot_client.send_media_group(chat_id=chat_id, media=group)
                sent_msg = sent[0] if sent else None
            except Exception:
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
                        logger.warning(f"[DirectForward/TT] photo {j} failed: {e}")
        await _send_followups(bot_client, chat_id, followups,
                              reply_to_message_id=getattr(sent_msg, "id", None))

        if audio_path:
            try:
                await bot_client.send_audio(
                    chat_id=chat_id, audio=audio_path,
                    title=(info.get("audio_title") or "TikTok audio")[:64],
                    performer=(info.get("audio_artist") or "")[:64] or None,
                    thumb=cover_path,
                    caption="🎵 Background audio",
                )
            except Exception as e:
                logger.warning(f"[DirectForward/TT] soundtrack send failed: {e}")
        logger.info(f"[DirectForward/TT] photo post {item_id}: {len(files)} image(s)"
                    + (", audio sent" if audio_path else ""))
        return True
    finally:
        try:
            import shutil
            shutil.rmtree(f"cache/tt_photo_{item_id}", ignore_errors=True)
        except Exception:
            pass


async def _download_and_deliver(bot_client, premium_client, chat_id: int, url: str,
                                header_lines: list[str], body: str,
                                preview_url: str | None = None) -> None:
    """Download *url* via the normal yt-dlp pipeline (cookie jars included)
    and deliver it with the info header + body (split over follow-ups).
    Runs on the shared single-worker queue behind interactive downloads.

    When yt-dlp hard-fails and a *preview_url* (from the DM's share payload)
    exists, the preview image is delivered as a fallback so the user still
    sees what the share was, with a note that the full media failed."""
    from utils.downloader import download_media
    from utils.uploader_handler import process_split_and_upload
    import hashlib

    cache_id = f"df_{hashlib.md5(url.encode()).hexdigest()[:10]}"
    caption, followups = _compose_caption(header_lines, body)
    try:
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None, download_media, url, None, "v", cache_id, None, None, None, None,
            )
        except Exception as dl_error:
            if not preview_url:
                raise
            logger.warning(f"[DirectForward] yt-dlp failed for {url}: {dl_error} — delivering preview image")
            data = await loop.run_in_executor(None, _fetch_bytes, preview_url, "https://www.instagram.com/")
            path = f"cache/{cache_id}/preview.jpg"
            os.makedirs(f"cache/{cache_id}", exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            await bot_client.send_photo(chat_id=chat_id, photo=path,
                                        caption=f"⚠️ (full media failed to download)\n{caption}")
            await _send_followups(bot_client, chat_id, followups)
            return

        file_path = result["file_path"]
        # Attach the post's own caption/description so the Telegram copy carries
        # the same text as the original (TikTok/IG/X share text is often just a
        # title; ``description`` is the real caption). Deduped so a share body
        # that already equals the caption isn't printed twice.
        desc = (result.get("description") or "").strip()
        if desc and desc not in (body or ""):
            body = f"{body}\n\n{desc}" if body else desc
            caption, followups = _compose_caption(header_lines, body)
        # Classify by CONTENT (ffprobe stream kinds + image magic), never by a
        # 320×320 probe result: probe_video_dimensions returns that sentinel
        # both for a real 320×320 video AND for a file with no video stream, so
        # a TikTok photo-mode post — whose yt-dlp "best" format is the post's
        # soundtrack mp3 — was routed into send_photo and Telegram rejected it
        # with [400 PHOTO_EXT_INVALID] (2026-10-11 13:31, msg 7689851507444845832).
        from utils.downloader import classify_media_file, ensure_photo_path

        kind = classify_media_file(file_path)

        sent_msg = None
        if kind == "image":
            photo_path = ensure_photo_path(file_path)
            if photo_path:
                sent_msg = await bot_client.send_photo(
                    chat_id=chat_id, photo=photo_path, caption=caption)
            else:
                # Unconvertible image (exotic codec): deliver as a document
                # rather than guessing an extension Telegram will reject.
                sent_msg = await bot_client.send_document(
                    chat_id=chat_id, document=file_path, caption=caption)
        elif kind == "audio":
            sent_msg = await bot_client.send_audio(
                chat_id=chat_id,
                audio=file_path,
                caption=caption,
                title=(result.get("title") or "Media")[:64],
                performer=(result.get("uploader") or "")[:64] or None,
                thumb=result.get("thumb_path"),
                duration=int(result.get("duration") or 0) or None,
            )
        elif kind == "video":
            sent_msg = await process_split_and_upload(
                bot_client=bot_client,
                premium_client=premium_client,
                chat_id=chat_id,
                file_path=file_path,
                action="v",
                title=result.get("title", "Media"),
                uploader=result.get("uploader", "Unknown"),
                duration=result.get("duration", 0),
                thumb_path=result.get("thumb_path"),
                progress_msg=None,
                delete_progress_after=True,
                caption=caption,
                premium_allowed=True,
            )
        else:
            # Unknown container: send it as a file. Guessing (send_photo) is
            # what produced the dropped relay.
            sent_msg = await process_split_and_upload(
                bot_client=bot_client,
                premium_client=premium_client,
                chat_id=chat_id,
                file_path=file_path,
                action="d",
                title=result.get("title", "Media"),
                uploader=result.get("uploader", "Unknown"),
                duration=0,
                thumb_path=None,
                progress_msg=None,
                delete_progress_after=True,
                caption=caption,
                premium_allowed=True,
            )
        await _send_followups(bot_client, chat_id, followups,
                              reply_to_message_id=getattr(sent_msg, "id", None))
        logger.info(f"[DirectForward] ✅ relayed {url} -> {chat_id} ({kind})")
    finally:
        task_dir = f"cache/{cache_id}"
        if os.path.exists(task_dir):
            try:
                shutil.rmtree(task_dir)
            except Exception:
                pass


# Strong references to the in-flight submit tasks: asyncio only keeps a weak
# reference to a bare create_task() result, so without this the loop could GC
# the task before the queue picks the job up.
_relay_submit_tasks: set = set()


class _RelayAborted(Exception):
    """A queued relay was dropped (Abort Operations / queue-full rejection).

    Deliberately an Exception (not CancelledError): ``_await_relays`` re-raises
    it and each worker's ``except Exception`` leaves the item un-marked so the
    next pass retries it — at-least-once survives an operator abort."""


def _enqueue_relay(queue, user_chat_id: int, corofn_factory) -> "asyncio.Future":
    """Enqueue one relay job on the shared download queue; return a Future that
    resolves only once the job has actually RUN (or raised).

    Callers MUST await the returned future (directly or via ``_await_relays``)
    before advancing their dedup cursor. The old fire-and-forget form returned
    as soon as the job was *queued*, so a queued-but-unrun relay was dropped on
    any restart while the cursor had already moved past its source message —
    the per-conversation backlog gap observed 2026-10-08: a 136-message XChat
    burst was enqueued within seconds, the bot restarted mid-drain, and every
    not-yet-run relay was lost permanently (the cursor was already ahead of
    them). Awaiting restores the at-least-once contract the cursor logic
    claims."""
    loop = asyncio.get_running_loop()
    done: "asyncio.Future" = loop.create_future()

    def _abort() -> None:
        # Dropped from the queue (Abort Operations) before it could run.
        if not done.done():
            done.set_exception(_RelayAborted("relay dropped from the queue"))

    async def _run():
        try:
            await corofn_factory()
        except asyncio.CancelledError:
            if not done.done():
                done.cancel()
            raise
        except Exception as e:
            if not done.done():
                done.set_exception(e)
            raise
        else:
            if not done.done():
                done.set_result(None)

    async def _submit():
        try:
            task_id = await queue.add_task(user_id=user_chat_id,
                                           message=_NullStatusMessage(),
                                           coroutine=_run, on_cancel=_abort)
            if not task_id and not done.done():
                # add_task rejects (returns "") when the queue depth cap is hit
                # — the coroutine will never run, so resolve the future instead
                # of leaving the caller blocked forever.
                done.set_exception(_RelayAborted("download queue is full"))
        except asyncio.CancelledError:
            if not done.done():
                done.cancel()
            raise
        except Exception as e:
            if not done.done():
                done.set_exception(e)

    task = asyncio.create_task(_submit())
    _relay_submit_tasks.add(task)
    task.add_done_callback(_relay_submit_tasks.discard)
    return done


async def _await_relays(futures) -> None:
    """Await a batch of relay futures, then re-raise the first failure.

    ``return_exceptions=True`` guarantees every future is observed (a failed
    relay can never surface as an "exception was never retrieved" warning) while
    the caller's at-least-once retry still fires on genuine failures."""
    pending = [f for f in (futures or []) if f is not None]
    if not pending:
        return
    results = await asyncio.gather(*pending, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r


def _proxy_for_url(url: str) -> str | None:
    """Pick the outbound proxy for a DM attachment fetch.

    Instagram/Facebook CDN hosts ride the account's sticky residential proxy
    (DIRECT_FORWARD_PROXY) when one is set — this is the fix for the silent
    fallback bug where ``IG_CDN_DIRECT=false`` still fetched direct because
    ``_fetch_bytes`` only looked at the generic REQUESTS_PROXY. Other hosts
    keep the generic proxy. Returns None for direct connection.
    """
    from urllib.parse import urlparse
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        host = ""
    ig_hosts = ("instagram.com", "cdninstagram.com", "fbcdn.net")
    if any(h in host for h in ig_hosts):
        return getattr(config, "DIRECT_FORWARD_PROXY", None) or getattr(
            config, "REQUESTS_PROXY", None
        )
    return getattr(config, "REQUESTS_PROXY", None)


def _fetch_bytes(url: str, referer: str | None = None,
                 use_proxy: bool = True) -> bytes:
    """Small helper for downloading DM attachment bytes (runs in executor).

    ``use_proxy=False`` is the split-egress path for Instagram CDN media: the
    signed CDN URL needs no session, so the large media download can go direct
    from the VPS while the small authenticated API calls ride the residential
    proxy (IG_CDN_DIRECT=true). This is what keeps an expensive proxy cheap.
    """
    import requests
    headers = {"User-Agent": getattr(config, "YTDLP_USER_AGENT", "") or
               "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
    if referer:
        headers["Referer"] = referer
    proxies = None
    proxy_url = _proxy_for_url(url) if use_proxy else None
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}
    resp = requests.get(url, headers=headers, proxies=proxies, timeout=60)
    resp.raise_for_status()
    return resp.content


def _video_upload_kwargs(file_path: str) -> dict:
    """Full send_video metadata for a raw CDN video (DM attachments, carousels).

    Raw CDN bytes have no sidecar cover file, so probe width/height/duration
    and generate a frame thumbnail — otherwise every such upload would arrive
    thumbless (Telegram only auto-generates thumbs for <10MB videos).
    Best-effort: never raises, so a corrupt file still uploads as before.
    """
    from utils.downloader import probe_video_dimensions, extract_video_frame_thumb
    width, height, duration = probe_video_dimensions(file_path)
    return {
        "width": width,
        "height": height,
        "duration": duration,
        "thumb": extract_video_frame_thumb(file_path),
        "supports_streaming": True,
    }


def _x_media_payload_ok(data: bytes, is_photo: bool, media_type: int | None = None) -> bool:
    """Validate a fetched CDN payload by MAGIC BYTES, never by size — X serves
    legitimately tiny images (a 133-byte solid PNG is a real photo). Reject only
    when the bytes are neither a real image nor a real mp4, or are an HTML
    interstitial (login wall / challenge page)."""
    head = data[:16]
    img_ok = (head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff")
              or head.startswith(b"GIF87a") or head.startswith(b"GIF89a")
              or head.startswith(b"RIFF") or head.startswith(b"BM"))
    mp4_ok = len(data) >= 8 and data[4:8] == b"ftyp"
    lower = data[:256].lstrip().lower()
    if lower.startswith(b"<html") or lower.startswith(b"<!doctype"):
        return False
    if media_type is not None:
        try:
            media_type = int(media_type)
        except (TypeError, ValueError):
            media_type = None
    if media_type in (4, 5, 6):
        # Audio/file/SVG DM attachments have their own containers (m4a/mp3,
        # arbitrary files, SVG XML). Only the HTML-interstitial rejection is
        # meaningful here.
        return bool(data)
    return img_ok if is_photo else (mp4_ok or img_ok)


def _header_lines(platform: str, sender_label: str, author_label: str | None,
                  author_id: str | None, post_url: str | None) -> list[str]:
    lines = [f"📥 **{platform} DM** from {sender_label}"]
    if author_label:
        if author_id:
            lines.append(f"👤 **Post by @{author_label}** (id: `{author_id}`)")
        else:
            lines.append(f"👤 **Post by @{author_label}**")
    if post_url:
        lines.append(f"🔗 {post_url}")
    return lines
