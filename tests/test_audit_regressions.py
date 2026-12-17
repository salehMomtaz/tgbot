"""Regression covers for the 2026-12-17 coherence/audit pass.

Standalone: ``venv/bin/python tests/test_audit_regressions.py`` (also
pytest-compatible).  Pure/offline: no network, no Telegram.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.netscape import parse_cookie_line  # noqa: E402


# ---------------------------------------------------------------------------
# Netscape #HttpOnly_ cookie lines (all hand-rolled readers used to skip them)
# ---------------------------------------------------------------------------

HTTPONLY_JAR = (
    "# Netscape HTTP Cookie File\n"
    "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tSECRETVALUE123\n"
    ".instagram.com\tTRUE\t/\tTRUE\t0\tds_user_id\t42\n"
)


def test_parse_httponly_cookie_line():
    parts = parse_cookie_line(
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tSECRETVALUE123"
    )
    assert parts is not None
    assert parts[0] == ".instagram.com"
    assert parts[5] == "sessionid" and parts[6] == "SECRETVALUE123"
    assert parse_cookie_line("# Netscape HTTP Cookie File") is None
    assert parse_cookie_line("") is None


def test_key_readers_accept_httponly():
    from utils import ig_anti_detect, ig_session_guard
    from modules.admin.cookies import _has_real_cookie_line
    from utils import cookie_history, cookie_refresher

    with tempfile.TemporaryDirectory() as td:
        jar = Path(td) / "igcookies.txt"
        jar.write_text(HTTPONLY_JAR, encoding="utf-8")

        assert ig_anti_detect.sessionid_sig(str(jar)) == __import__("hashlib").sha256(
            b"SECRETVALUE123"
        ).hexdigest()
        assert ig_session_guard.jar_sessionid(str(jar)) == "SECRETVALUE123"
        assert ig_session_guard.jar_account_id(str(jar)) == "42"
        assert cookie_history._cookie_names(str(jar)) == ["ds_user_id", "sessionid"]
        pw = cookie_refresher._parse_netscape_to_playwright(str(jar))
        assert any(c["name"] == "sessionid" and c["value"] == "SECRETVALUE123" for c in pw)
        assert any(c["name"] == "sessionid" and c["httpOnly"] for c in pw)
        assert _has_real_cookie_line(HTTPONLY_JAR) is True
        assert _has_real_cookie_line("# Netscape HTTP Cookie File\n") is False


# ---------------------------------------------------------------------------
# SSRF guard: extractor matching must not be confused by a URL in the query
# ---------------------------------------------------------------------------

def test_ytdlp_predicate_is_anchored():
    from utils.downloader import supported_sites

    old = supported_sites._YTDLP_PATTERNS
    supported_sites._YTDLP_PATTERNS = [
        ("Vimeo", re.compile(r"https?://(?:www\.)?vimeo\.com/\d+")),
    ]
    try:
        ok = supported_sites.is_ytdlp_supported(
            "http://127.0.0.1:4417/foo?u=https://vimeo.com/76979871"
        )
        assert ok is False, "embedded extractor URL in query bypassed the routing gate"
        assert supported_sites.is_ytdlp_supported("https://vimeo.com/76979871") is True
    finally:
        supported_sites._YTDLP_PATTERNS = old


def test_ssrf_guard_rejects_cgnat():
    from modules.downloader_handler import _is_ssrf_target

    assert asyncio.run(_is_ssrf_target("http://100.64.0.1/x")) is True
    assert asyncio.run(_is_ssrf_target("http://127.0.0.1:4417/x")) is True
    assert asyncio.run(_is_ssrf_target("http://8.8.8.8/x")) is False


def test_host_matching_not_substring():
    from utils.downloader.url_normalize import host_matches, _is_youtube

    assert host_matches("https://www.instagram.com/p/x", ("instagram.com",))
    assert not host_matches("https://notinstagram.com/p/x", ("instagram.com",))
    assert not host_matches("https://netflix.com/x", ("x.com",))
    assert _is_youtube("https://youtu.be/abc")
    assert not _is_youtube("https://notyoutube.com/watch?v=abc")


# ---------------------------------------------------------------------------
# Caption overflow
# ---------------------------------------------------------------------------

def test_long_header_caption_is_still_sendable():
    from modules.direct_forward.common import _compose_caption, TELEGRAM_CAPTION_LIMIT

    long_url = "https://example.com/" + "a" * 1500
    caption, followups = _compose_caption(["🎥 **Title**", f"🔗 {long_url}"], "")
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert followups and long_url in followups[0]

    caption2, followups2 = _compose_caption(["🎥 **Title**", f"🔗 {long_url}"], "post text")
    assert len(caption2) <= TELEGRAM_CAPTION_LIMIT
    assert followups2 and "post text" in followups2[0] and long_url in followups2[0]


# ---------------------------------------------------------------------------
# TON comment decoding (toncenter returns base64 in msg_data.text)
# ---------------------------------------------------------------------------

def test_ton_memo_decoding():
    from utils.subscription.payments_ton import _decode_ton_text

    memo = "7429671248"
    b64 = base64.b64encode(memo.encode()).decode()
    assert _decode_ton_text(b64) == memo
    assert _decode_ton_text(memo) == memo
    assert _decode_ton_text("") == ""


# ---------------------------------------------------------------------------
# Direct audio uploads should use send_audio, not send_video
# ---------------------------------------------------------------------------

def test_direct_audio_uses_send_audio():
    from utils import uploader_handler

    class DummyClient:
        def __init__(self):
            self.calls = []

        async def send_audio(self, **kwargs):
            self.calls.append(("audio", kwargs))
            return "ok"

        async def send_video(self, **kwargs):
            self.calls.append(("video", kwargs))
            return "ok"

        async def send_document(self, **kwargs):
            self.calls.append(("document", kwargs))
            return "ok"

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        f.write(b"not-really-an-mp3")
        path = f.name
    try:
        client = DummyClient()
        asyncio.run(uploader_handler.send_single_media(
            bot_client=client, premium_client=None, chat_id=1, file_path=path,
            action="d", title="song", uploader="artist", duration=1,
            thumb_path=None, progress_fn=None, caption="test",
            premium_allowed=False,
        ))
        assert client.calls and client.calls[0][0] == "audio"
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# Installer helper path / contract-level checks
# ---------------------------------------------------------------------------

def test_windows_multidot_reserved_names():
    from utils.filenames import sanitize_filename

    for raw in ("NUL.tar.gz", "CON.foo.bar", "aux.txt"):
        name = sanitize_filename(raw, fallback="x", keep_extension=True)
        assert name.split(".", 1)[0].upper() not in {"NUL", "CON", "AUX"}, name


def test_backup_path_is_per_jar():
    from modules.admin import cookies as admin_cookies
    import config

    assert admin_cookies.backup_path_for(config.YT_COOKIES) == config.YT_COOKIES_BACKUP
    ig = admin_cookies.backup_path_for(config.IG_COOKIES)
    assert ig != config.YT_COOKIES_BACKUP and ig.startswith(config.IG_COOKIES)


def _run() -> int:
    tests = sorted(
        (name, fn) for name, fn in globals().items()
        if name.startswith("test_") and callable(fn)
    )
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL  {name}: {exc!r}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
