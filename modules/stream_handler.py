import logging
import time
import urllib.parse
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pyrogram import Client
from pyrogram.types import Message

logger = logging.getLogger(__name__)

# In-memory session mapper
# Structure: { "token": { "chat_id": 123, "message_id": 456, "file_name": "x.mp4", "file_size": 1000000, "mime_type": "video/mp4", "created_at": 1609459200 } }
STREAM_CACHE = {}

fastapi_app = FastAPI(title="Telegram Direct Stream Bridge")

# Pyrogram client will be mounted on startup from main.py
tg_client: Client = None

@fastapi_app.get("/stream/{token}/{file_name}")
async def stream_telegram_file(token: str, file_name: str):
    """Retrieve media dynamically from Telegram servers and stream it to the client with a 24h validity check."""
    # Lazily evict expired entries: they were only removed when the URL was
    # hit again, so abandoned stream tokens accumulated forever.
    now = time.time()
    for _tok, _meta in list(STREAM_CACHE.items()):
        if now - _meta.get("created_at", 0) > 86400:
            STREAM_CACHE.pop(_tok, None)

    if token not in STREAM_CACHE:
        raise HTTPException(status_code=404, detail="Streaming token expired or not found.")
        
    meta = STREAM_CACHE[token]
    
    # Enforce 24-hour expiration limit (24 hours = 86400 seconds)
    if time.time() - meta["created_at"] > 86400:
        STREAM_CACHE.pop(token, None)
        raise HTTPException(status_code=410, detail="This streaming link has expired (24-hour limit reached).")
    
    # FastAPI/Starlette already percent-decodes the route parameter once.
    # Calling unquote() a second time corrupted literal "%20" (or any %HH)
    # sequences in real filenames; accept the decoded value first and keep a
    # defensive unquoted comparison for clients that double-encode.
    unquoted_name = urllib.parse.unquote(file_name)
    if meta["file_name"] != file_name and meta["file_name"] != unquoted_name:
        raise HTTPException(status_code=400, detail="Filename mismatch for security token.")

    if not tg_client:
        raise HTTPException(status_code=500, detail="MTProto Telegram engine is offline.")

    try:
        # Retrieve the original message containing the media file
        msg: Message = await tg_client.get_messages(chat_id=meta["chat_id"], message_ids=meta["message_id"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch file parameters from Telegram: {str(e)}")

    # Locate media object inside message
    media_obj = None
    for attr in ["document", "video", "audio", "voice", "video_note", "photo"]:
        if hasattr(msg, attr) and getattr(msg, attr) is not None:
            media_obj = getattr(msg, attr)
            break

    if not media_obj:
        raise HTTPException(status_code=400, detail="The specified Telegram message has no streamable media.")

    async def chunk_generator():
        """Pulls raw bytes asynchronously from Telegram servers and yields them."""
        try:
            # stream_media downloads chunks from Telegram's servers on-the-fly
            async for chunk in tg_client.stream_media(msg):
                yield chunk
        except Exception as e:
            logger.warning("[Streamer] Stream connection aborted: %s", e)

    # Set precise headers to make browser download managers recognize the file size
    headers = {
        "Content-Disposition": f'attachment; filename="{urllib.parse.quote(meta["file_name"], safe="")}"',
        "Content-Length": str(meta["file_size"]),
        "Accept-Ranges": "none",  # Seek-ranges are disabled for simple MTProto streaming
    }

    return StreamingResponse(
        chunk_generator(),
        media_type=meta["mime_type"],
        headers=headers
    )
