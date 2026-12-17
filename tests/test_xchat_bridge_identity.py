"""XChat bridge identity fallback (offline, no secrets, no network).

2026-12-16: X's home page moved off window.__INITIAL_STATE__ / Result.Ok, so
emusks' login() logs "failed to extract the logged-in user from the home page"
and leaves client.user unset. xchat.recover(PIN) needs the viewer id, so the
bridge must seed it from account.viewer() before recover(). This guard keeps
that ordering/fallback in place (and records the emusks floor) even after a
future emusks upgrade.
"""
from __future__ import annotations

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
BRIDGE = (ROOT / "xchat_bridge.mjs").read_text(encoding="utf-8")
PKG = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))


def test_viewer_resolved_before_recover():
    assert BRIDGE.index("client.account.viewer()") < BRIDGE.index("client.xchat.recover(PIN)")


def test_home_page_identity_fallback_seeds_client_user():
    fallback = re.search(
        r"if\s*\(\s*!client\.user\?\.\s*id\s*\)\s*\{\s*client\.user\s*=\s*me;\s*"
        r"console\.log\([^\n]*\);\s*\}",
        BRIDGE,
    )
    assert fallback, "missing client.user = me fallback block in xchat_bridge.mjs"
    viewer_at = BRIDGE.index("client.account.viewer()")
    recover_at = BRIDGE.index("client.xchat.recover(PIN)")
    assert viewer_at < fallback.start() < recover_at, "fallback must run between viewer() and recover()"


def test_v1_message_key_derivation_is_wired():
    # XChat contents-encryption v1 (field 112 >= 1) derives a per-message key
    # from the conversation key; the old conversation-key-only path cannot
    # decrypt these messages (silent decryptFail storm).
    assert "xchat-message-key" in BRIDGE
    assert "HKDF" in BRIDGE
    assert "deriveMessageKey" in BRIDGE
    assert "mce[112]" in BRIDGE
    assert "thriftStr(ev[3])" in BRIDGE and "thriftStr(ev[2])" in BRIDGE
    assert BRIDGE.index("async function deriveMessageKey") < BRIDGE.index("cKey = await deriveMessageKey")


def test_emusks_floor_tracks_latest_known_good():
    spec = PKG["dependencies"]["emusks"]
    m = re.match(r"^\^?(\d+)\.(\d+)\.(\d+)$", spec)
    assert m, spec
    assert tuple(int(x) for x in m.groups()) >= (2, 3, 27), spec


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
