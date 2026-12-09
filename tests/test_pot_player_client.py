"""YouTube PO-token / player-client options (no network, no secrets).

Regression guard for the 2026-12-09 "no audio options" bug: pinning
`player_client=mweb` made YouTube answer with storyboard-only formats
(0 video, 0 audio). The shipped default must therefore NOT pin a client and
let yt-dlp merge its own client set. An explicit value stays honoured for
debugging.
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config
import utils.shared as shared
from utils.downloader import url_normalize

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _with_client(value):
    old = config.YTDLP_POT_PLAYER_CLIENT
    try:
        config.YTDLP_POT_PLAYER_CLIENT = value
        return url_normalize._apply_pot_options({}, YT)
    finally:
        config.YTDLP_POT_PLAYER_CLIENT = old


def setUpModule():
    shared.POT_AVAILABLE = True


def test_auto_values_do_not_pin_a_client():
    for value in ("", None, "auto", "AUTO", "default", "none", "  "):
        opts = _with_client(value)
        youtube_args = (opts.get("extractor_args") or {}).get("youtube") or {}
        assert "player_client" not in youtube_args, (value, opts)


def test_pot_provider_and_deno_still_injected():
    opts = _with_client("")
    args = opts.get("extractor_args") or {}
    base = (args.get("youtubepot-bgutilhttp") or {}).get("base_url")
    assert base and base[0].startswith("http://127.0.0.1:"), args
    assert opts.get("js_runtimes") == {"deno": {}}, opts


def test_explicit_client_is_preserved():
    opts = _with_client("mweb")
    args = opts.get("extractor_args") or {}
    assert (args.get("youtube") or {}).get("player_client") == ["mweb"], args


def test_non_youtube_untouched():
    opts = _with_client("")
    weird = {"format": "all", "extractor_args": {"tiktok": {"api_hostname": ["x"]}}}
    out = url_normalize._apply_pot_options(dict(weird), "https://www.tiktok.com/embed/1")
    assert out["extractor_args"] == {"tiktok": {"api_hostname": ["x"]}}, out
    assert "js_runtimes" not in out, out


def test_missing_provider_raises():
    old = shared.POT_AVAILABLE
    shared.POT_AVAILABLE = False
    try:
        try:
            url_normalize._apply_pot_options({}, YT)
        except RuntimeError as e:
            assert "PO-token provider" in str(e), e
        else:
            raise AssertionError("expected RuntimeError when the provider is down")
    finally:
        shared.POT_AVAILABLE = old


def _run():
    setUpModule()
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    ok = 0
    for fn in fns:
        try:
            fn()
        except Exception as e:
            print(f"FAIL  {fn.__name__}: {e!r}")
        else:
            print(f"PASS  {fn.__name__}")
            ok += 1
    print(f"\n{ok}/{len(fns)} passed")
    if ok != len(fns):
        raise SystemExit(1)


if __name__ == "__main__":
    _run()
