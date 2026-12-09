"""Cookie-refresher proxy selection (no network, no secrets).

A dead residential proxy must not blind the YouTube/TikTok refreshers: those
sites' real traffic goes direct, so their jars refresh direct too. Only the
IP-bound DM jars (IG/X) use DIRECT_FORWARD_PROXY, and X falls back to direct
while its breaker is open.
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config
from utils import cookie_refresher
from modules.direct_forward import twitter


def _set(direct=None, generic=None):
    config.DIRECT_FORWARD_PROXY = direct
    config.PROXY_URL = generic


def test_youtube_and_tiktok_always_direct():
    _set(direct="http://residential:8080")
    assert cookie_refresher._proxy_for_jar("cookies/youtube/ytcookies.txt") is None
    assert cookie_refresher._proxy_for_jar("cookies/tiktok/ttcookies.txt") is None


def test_ig_uses_direct_forward_proxy():
    _set(direct="http://residential:8080", generic="http://generic:3128")
    assert cookie_refresher._proxy_for_jar("cookies/instagram/igcookies.txt") == "http://residential:8080"


def test_ig_falls_back_to_generic_proxy():
    _set(direct=None, generic="http://generic:3128")
    assert cookie_refresher._proxy_for_jar("cookies/instagram/igcookies.txt") == "http://generic:3128"


def test_x_uses_proxy_when_breaker_closed():
    _set(direct="http://residential:8080")
    old = twitter._PROXY_DOWN_UNTIL
    twitter._PROXY_DOWN_UNTIL = 0.0
    try:
        assert cookie_refresher._proxy_for_jar("cookies/twitter/xcookies.txt") == "http://residential:8080"
    finally:
        twitter._PROXY_DOWN_UNTIL = old


def test_x_direct_while_breaker_open():
    _set(direct="http://residential:8080")
    old = twitter._PROXY_DOWN_UNTIL
    twitter._PROXY_DOWN_UNTIL = 2 ** 62  # far future = breaker open
    try:
        assert cookie_refresher._proxy_for_jar("cookies/twitter/xcookies.txt") is None
    finally:
        twitter._PROXY_DOWN_UNTIL = old


def test_no_proxy_configured():
    _set(direct=None, generic=None)
    for p in ("cookies/instagram/igcookies.txt", "cookies/twitter/xcookies.txt"):
        assert cookie_refresher._proxy_for_jar(p) is None


def _run():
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
