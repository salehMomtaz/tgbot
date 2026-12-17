# 2026-12-17 — XChat v1 per-message encryption fix + IPRoyal proxy rotation

Operator request: use `ROYALAPI` from the Windows user-scope environment to
replace the VPS proxy, check whether the X relay is broken again, and answer
whether `DIRECT_FORWARD_PROXY` is the residential socks5 proxy and whether it is
used for downloads or only fetches.

## 1. X relay was broken again — XChat contents-encryption v1

**Symptom** — bridge cursor stalled at `2132932920629166080` since
2026-12-16 13:15 UTC while the linked peer conversation
`1743868576920928256:2095053127040876548` had **40 newer messages** (sequence
`2133181181080272896` … `2133414758179061760`). No fatal/error lines: the bridge
was alive, the bot's twikit poll was getting 200 OK, and the journal only had
intermittent `cycletls retry ... dead connection` lines (not the root cause).

**Root cause** — X switched XChat messages to `contents_encryption_version = 1`
(thrift field `mce[112] = 1`). v1 messages are encrypted under a per-message key:

```
message_key = HKDF-SHA256(ikm  = conversation_key,
                          salt = "xchat-message-key",
                          info = "{sender_id}:{message_id}", length = 32)
```

Old/v0 messages stay on the conversation key and still decrypt. The bridge's
custom `fetchNewMessages()` (and emusks 2.3.27's `decodeEventStruct`) tried
`decryptBody(contents, conversation_key)` for every event, so all 40 v1 events
returned null and were silently skipped (`decryptFail` 40, `would_emit` 0) —
why it looked like no new messages. A live diagnostic confirmed all 40 had
`keyVersion 1789534545305`, `encryptionVersion 1`, `decryptError true`; the
conversation key itself was valid (the 60 older messages decrypted fine).

**Fix** — `xchat_bridge.mjs::deriveMessageKey()` uses WebCrypto HKDF-SHA256 with
the salt/info above; `fetchNewMessages` calls it when `mce[112] >= 1` before
`decryptBody`. Canonical sender id is `thriftStr(ev[3])`, message id
`thriftStr(ev[2])`. Regression guard added to
`tests/test_xchat_bridge_identity.py` (4/4).

**Verified** — deployed and restarted `tgbot-xchat-bridge` at 05:32 UTC: it
logged `emitted 40 message(s) from 2095053127040876548`; all 40 decode as
`tweet` shares. Bridge state conv cursor advanced to `2133414758179061760`.
`tgbot` restarted at 05:32:33 UTC and relayed 39 of the 40 (videos + photo
fallbacks); by 05:45:14 UTC `pending=0`, worker and bridge cursors matched
(`2133414758179061760`), `fail_counts {}`. One tweet
(`https://x.com/stelzner_n1150/status/2133240026188411166`) failed 3× at the
download stage with `No video could be found in this tweet` (even though a
standalone `extract_formats` returned 3 formats) and was skipped by the
existing 3-strike cap to unblock the queue. New v1 shares kept arriving:
bridge emitted 6 more at 05:46:21 and 1 at 05:49:04 (the wrapper also
restarted its sidecar at 05:48:46 after a cookie-jar rotation; it re-logged
in/emitted cleanly), so the v1 path works for live arrivals too. Earlier
`cycletls dead connection` retries are a separate emusks transport quirk; the
retry path recovered and did not stop the loop this time.

Sources checked: `xdevplatform/chat-xdk` `docs/CRYPTO.md` §5 "Message Keys" and
`mautrix/twitter` `pkg/twittermeow/crypto/messagekeys.go` (both agree on the
HKDF derivation and wire format); `zunda-pixel/xchat-swift` has the same.

## 2. Proxy replacement — `DIRECT_FORWARD_PROXY`

- `ROYALAPI` is a **60-char IPRoyal resi-API bearer token**, not a proxy URL.
  From the VPS `GET https://resi-api.iproyal.com/v1/me` with it returned
  `200`: `available_traffic=4.1999` GB, `subusers_count=0`,
  `residential_user_hash` present. (Windows DNS cannot resolve
  `resi-api.iproyal.com`; the VPS can.)
- The old `.env` value was an **HTTP** proxy on `proxy.iproyal.com:12321`
  (`http://…@proxy.iproyal.com:12321`, 112 chars) — not a `socks5h://` URL.
  Its suffix was `_country-cz_session-<8 chars>_lifetime-7d_killswitch-1`; the
  VPS direct probe returned `410 Gone` immediately. Overnight the bot logged
  11 `proxy marked DOWN (ReadTimeout)` warnings and one `410 Gone`, falling
  back direct each time. The old VPS username/password did **not** match the
  current Windows user-scope `PROXYUSER`/`PROXYPASS` (even URL-decoded): the
  old proxy identity was stale.
- Rebuilt `DIRECT_FORWARD_PROXY` from the current `PROXYUSER`/`PROXYPASS`
  values (URL-encoded) with a fresh 8-char sticky session id (`tgig1217`),
  same host/port, `_country-cz`, `_lifetime-7d`, `_killswitch-1`. Tested the
  candidate from the VPS first: `ip-api.com` → `CZ / Ostrava /
  89.102.213.75`, `x.com` → 200. Then replaced exactly the
  `DIRECT_FORWARD_PROXY=` line in the VPS `.env` via stdin (never in argv or
  logs), atomically, mode 600. Backup:
  `/home/dev/.tgbot-env-backup-20261217-pre-proxy` (mode 600, outside the repo).
- `venv/bin/python tools/ig_proxy_preflight.py` afterwards: exact `.env` string
  → `egress probe: exit 89.102.213.75 — CZ / Ostrava`, `OK (Czech exit)`.
- `tgbot` restarted 05:32:33 UTC (MainPID 2700029, NRestarts 0) to load the new
  proxy; X worker has `DIRECT_FORWARD_PROXY` set, `YTDLP_PROXY` unset,
  `IG_CDN_DIRECT=true`. Sticky sessions expire after ~7 days — expect to rotate
  again; keep the same pattern or ask for a longer-lived session.

### What `DIRECT_FORWARD_PROXY` actually covers

It is the **one stable residential proxy** for the direct-forward DM
identities (IPRoyal; code accepts `http://` or `socks5h://`; the current value
is `http://` on port 12321). It is for **fetches / private API calls**, not
media downloads:

- **X**: the twikit client used for DM polling / GraphQL (`dm_conversation`,
  tweet-detail/photo fallback) rides the proxy. Tweet media downloads go
  through yt-dlp which uses `YTDLP_PROXY` (unset → direct); `_x_fetch_auth_bytes`
  (DM photo/video attachments) is a throwaway direct httpx client; the XChat
  bridge (`xchat_bridge.mjs`) runs direct.
- **Instagram**: authenticated private API / MQTT / FriendMedia IG client and
  the IG geo lookup use it. IG CDN media is fetched direct while
  `IG_CDN_DIRECT=true` (the default and the live value); only if it is set
  `false` does `_fetch_bytes` send IG/Facebook CDN media through the proxy.
- **Cookie refresher**: only `igcookies.txt` / `xcookies.txt` visit through it
  (and X falls back direct while its proxy breaker is open); YouTube/TikTok
  refreshes are direct because their download traffic is direct.
- **Not** YouTube/TikTok downloads, direct-file downloads, or Telegram uploads.
- `_x_deliver_tweet` / `_download_and_deliver` use the normal yt-dlp queue
  (`YTDLP_PROXY`, unset), so the big media bytes stay on the VPS egress.

## Verification snapshot (2026-12-17 ~05:35 UTC)

- `tgbot`, `tgbot-monitor`, `tgbot-xchat-bridge`, `cookie-watch` active;
  `tgbot` restarted 05:32:33 UTC (new MainPID 2700029, NRestarts 0); bridge
  restarted 05:32:02 UTC; sidecar re-created 05:48:56 after its cookie-jar
  watcher fired.
- Bridge emitted 40 v1 shares; bot relayed 39 of 40 and advanced its X cursor
  to the bridge cursor; `fail_counts {}`; pending 1 newer live share at 05:54
  UTC while the worker sleeps between polls.
- New proxy preflight: exit CZ / Ostrava, egress IP 89.102.213.75. A real
  twikit `_x_fetch_self_messages(client, conv)` call built with
  `proxy=config.DIRECT_FORWARD_PROXY` returned 20 messages; no
  `proxy marked DOWN` warning since the restart (as of 05:54 UTC).
- `pip check` clean; tests still 21/21 files (new v1 source guard included).
