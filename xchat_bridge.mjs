// xchat_bridge.mjs — XChat (encrypted self-DM) reader for the tgbot direct-forward relay.
//
// Runs under Deno (node >= 20 is required by emusks' x-client-transaction-id, but the
// box ships node 18; Deno 2.x runs the same npm package fine). It logs into X with the
// shared xcookies jar, recovers the account's XChat identity from the Juicebox realms
// with the operator's PIN, then polls ONLY the self-DM conversation. Every NEW message
// (seq > persisted cursor) is decoded — XChat-encrypted via the conversation key, or
// plaintext thrift for legacy-sent messages — and appended as one canonical JSON line to
// cache/xchat_inbox.jsonl. The Python bot polls that file and relays via yt-dlp/pyrogram.
//
// Cursor semantics: first boot primes `last_seq` to the newest message (backlog is
// skipped); later boots resume from the persisted `last_seq`, so messages that arrived
// while the bridge was down are still emitted. The bot keeps its OWN cursor in
// direct_forward_state.json (same id space — the XChat sequenceId equals the legacy DM id),
// so nothing is double-relayed.
//
// Canonical line schema (one JSON object per line):
//   {"id":"<seq>","at":"<ms>","kind":"tweet","url":"https://x.com/i/status/<id>","text":""}
//   {"id":"<seq>","at":"<ms>","kind":"media","media_url":"https://ton.x.com/...","is_photo":true,"text":"..."}
//   {"id":"<seq>","at":"<ms>","kind":"text","text":"hello"}
// Non-relayable events (reactions, deletes, edits, read receipts, key changes) are skipped.

import Emusks from "./node_modules/emusks/src/index.js";
import {
  parseThrift,
  thriftStr,
  b64decode,
  eciesUnwrap,
  decryptBody,
} from "./node_modules/emusks/src/helpers/xchat-crypto.js";
import { appendFileSync, existsSync, readFileSync, writeFileSync, mkdirSync, renameSync } from "node:fs";

const JAR = Deno.env.get("X_COOKIES") || "cookies/twitter/xcookies.txt";
const PIN = Deno.env.get("XCHAT_PIN") || "";
// Poll on a RANDOM window every cycle (uniform 10 s .. 10 min) — never a fixed
// cadence. Fixed short polling is the fingerprint that got the IG account
// flagged; X tolerates it better but the same hygiene applies. The window is
// re-rolled on every cycle, so consecutive gaps are never equal.
const POLL_MIN_S = Math.max(10, Number(Deno.env.get("XCHAT_POLL_MIN_SECONDS") || 10));
const POLL_MAX_S = Math.min(600, Math.max(POLL_MIN_S, Number(Deno.env.get("XCHAT_POLL_MAX_SECONDS") || 600)));
const nextPollMs = () => (POLL_MIN_S + Math.random() * (POLL_MAX_S - POLL_MIN_S)) * 1000;
const INBOX = Deno.env.get("XCHAT_INBOX") || "cache/xchat_inbox.jsonl";
const STATE = Deno.env.get("XCHAT_STATE") || "cache/xchat_bridge_state.json";

if (!PIN) {
  console.error("[xchat_bridge] XCHAT_PIN is not set — cannot recover the XChat identity.");
  Deno.exit(2);
}

function readJarCookies(path) {
  const out = {};
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    console.error(`[xchat_bridge] cannot read jar ${path}`);
    return out;
  }
  for (const line of text.split("\n")) {
    let work = line.replace(/\r$/, "");
    // Chrome/Netscape exports mark HttpOnly cookies with "#HttpOnly_" — that
    // is a real cookie line (auth_token/sessionid), not a comment.
    if (work.startsWith("#HttpOnly_")) work = work.slice("#HttpOnly_".length);
    else if (work.startsWith("#") || !work.trim()) continue;
    const f = work.split("\t");
    if (f.length < 7) continue;
    if (f[0].includes("x.com") || f[0].includes("twitter.com")) out[f[5]] = f[6];
  }
  return out;
}

function loadState() {
  try {
    if (existsSync(STATE)) return JSON.parse(readFileSync(STATE, "utf8"));
  } catch {}
  return {};
}

function saveState(state) {
  // Atomic: a truncated state file parses as {} → `since` undefined → the
  // bridge re-primes to the NEWEST sequence and silently skips the backlog.
  mkdirSync("cache", { recursive: true });
  const tmp = `${STATE}.tmp.${Deno.pid}`;
  writeFileSync(tmp, JSON.stringify(state));
  renameSync(tmp, STATE);
}

// Decode a MessageEntryHolder byte blob (the plaintext of a message create event).
function decodeContents(holderBytes) {
  const holder = parseThrift(holderBytes);
  const entry = holder[1] ?? {};
  if (!entry[1]) return { kind: "other" };
  const c = entry[1];
  const out = { kind: "message", text: thriftStr(c[1]) ?? "" };
  if (c[3]) {
    out.attachments = c[3].map((a) => {
      const variant = Object.keys(a)[0];
      return { variant, data: a[variant] };
    });
  }
  return out;
}

// Map a decoded message into the canonical line (or null when not relayable).
function canonicalize(msg, seq, at) {
  if (msg.kind !== "message") return null;
  const atts = msg.attachments ?? [];
  const post = atts.find((a) => a.variant === "2");
  if (post) {
    const url = thriftStr(post.data?.[2]);
    if (url && url.length > 0) {
      return { id: seq, at, kind: "tweet", url, text: msg.text || "" };
    }
  }
  const media = atts.find((a) => a.variant === "1");
  if (media) {
    const mediaUrl = thriftStr(media.data?.[8]);
    const type = media.data?.[3];
    if (mediaUrl && mediaUrl.length > 0) {
      return {
        id: seq, at, kind: "media",
        media_url: mediaUrl,
        is_photo: type === 1,
        media_type: typeof type === "number" ? type : null,
        text: msg.text || "",
      };
    }
    return {
      id: seq, at, kind: "media",
      media_url: "",
      media_hash_key: thriftStr(media.data?.[1]) ?? null,
      media_type: typeof type === "number" ? type : null,
      encrypted_media: true,
      text: msg.text || "",
    };
  }
  const urlAtt = atts.find((a) => a.variant === "3");
  if (urlAtt && msg.text) return { id: seq, at, kind: "text", text: msg.text };
  if (msg.text && msg.text.trim().length > 0) return { id: seq, at, kind: "text", text: msg.text };
  return null;
}

async function buildCKeyMap(keyChangeB64s, myUserId, identityKey) {
  const map = {};
  for (const b64v of keyChangeB64s ?? []) {
    try {
      const cke = parseThrift(b64decode(b64v))[7]?.[3];
      if (!cke) continue;
      const version = thriftStr(cke[1]);
      for (const p of cke[2] ?? []) {
        if (thriftStr(p[1]) === String(myUserId)) {
          map[version] = await eciesUnwrap(thriftStr(p[2]), identityKey);
        }
      }
    } catch {}
  }
  return map;
}

// XChat contents-encryption v1 (rolled out 2026-12-17). A MessageCreateEvent
// whose contents_encryption_version (field 112) is >= 1 is encrypted under a
// per-message key, not the conversation key:
//   HKDF-SHA256(ikm=conversation_key, salt="xchat-message-key",
//               info="{sender_id}:{message_id}", length=32)
// (xdevplatform/chat-xdk docs/CRYPTO.md; mautrix/twitter messagekeys.go).
// Older decoders try only the conversation key and silently skip these events.
async function deriveMessageKey(conversationKey, senderId, messageId) {
  const base = await crypto.subtle.importKey("raw", conversationKey, "HKDF", false, ["deriveBits"]);
  const sender = /^\d+$/.test(String(senderId)) ? String(BigInt(senderId)) : String(senderId);
  const bits = await crypto.subtle.deriveBits({
    name: "HKDF",
    hash: "SHA-256",
    salt: new TextEncoder().encode("xchat-message-key"),
    info: new TextEncoder().encode(`${sender}:${messageId}`),
  }, base, 256);
  return new Uint8Array(bits);
}

// Fetch and decode every message event with seq > `since` from the self-conversation,
// newest-first. Returns decoded canonical lines in ascending seq order.
async function fetchNewMessages(client, convId, since, id) {
  const lines = [];
  let before = "9223372036854775807";
  for (let pg = 0; pg < 40; pg++) {
    const res = await client.xchat.gql("GetConversationPageQuery", {
      conversation_id: convId,
      min_local_sequence_id: before,
      min_conversation_key_version: "9223372036854775807",
    });
    const page = res?.data?.get_conversation_page ?? {};
    const events = page.encoded_message_events ?? [];
    if (!events.length) break;
    const cKeyMap = await buildCKeyMap(page.missing_conversation_key_change_events, id.userId, id.identityKey);
    let oldest = before;
    for (const b64v of events) {
      const ev = parseThrift(b64decode(b64v));
      const seq = thriftStr(ev[1]);
      if (!seq) continue;
      if (BigInt(seq) < BigInt(oldest)) oldest = seq;
      if (BigInt(seq) <= BigInt(since)) continue;
      const mce = ev[7]?.[1];
      if (!mce) continue;
      let msg;
      const cKeyVer = thriftStr(mce[101]);
      const encVer = Number(mce[112] ?? 0);
      if (cKeyVer) {
        let cKey = cKeyMap[cKeyVer];
        if (!cKey) continue;
        if (encVer >= 1) {
          // v1: per-message key derived from sender id + message id.
          cKey = await deriveMessageKey(cKey, thriftStr(ev[3]), thriftStr(ev[2]));
        }
        const plain = decryptBody(mce[100], cKey);
        if (!plain) continue;
        msg = decodeContents(plain);
      } else {
        msg = decodeContents(mce[100]);
      }
      const line = canonicalize(msg, seq, thriftStr(ev[6]));
      if (line) {
        // Keep the real sender so a peer conversation can distinguish the
        // linked peer's messages from our own outgoing echoes (ev[3] is the
        // sender id, already used above for v1 per-message key derivation).
        line._sender = thriftStr(ev[3]) ?? "";
        lines.push(line);
      }
    }
    if (!page.has_more || BigInt(oldest) <= BigInt(since)) break;
    before = String(BigInt(oldest) - 1n);
  }
  lines.sort((a, b) => (BigInt(a.id) < BigInt(b.id) ? -1 : 1));
  return lines;
}

async function main() {
  const cookies = readJarCookies(JAR);
  const authToken = cookies.auth_token;
  if (!authToken) {
    console.error("[xchat_bridge] no auth_token in the xcookies jar — X direct-forward bridge disabled.");
    Deno.exit(2);
  }

  const client = new Emusks();
  await client.login({ auth_token: authToken });
  const me = await client.account.viewer();
  if (!me?.id) {
    console.error("[xchat_bridge] login succeeded but no viewer id.");
    Deno.exit(2);
  }
  // 2026-12-16: X's home page moved off window.__INITIAL_STATE__ / Result.Ok
  // (the new server-rendered payload exposes viewerId/viewerScreenName), so
  // emusks' login() logs "failed to extract the logged-in user from the home
  // page" and leaves client.user unset. xchat.recover() only needs the viewer
  // id, and account.viewer() above already resolved it through GraphQL — seed
  // it so recover() doesn't abort with "xchat.recover: log in first".
  if (!client.user?.id) {
    client.user = me;
    console.log("[xchat_bridge] home-page viewer not parsed — seeded client.user from account.viewer()");
  }

  await client.xchat.recover(PIN);
  console.log(`[xchat_bridge] logged in as @${me.username} (${me.id}); XChat identity recovered.`);

  const state = loadState();
  const convCursors = (state.convs && typeof state.convs === "object") ? { ...state.convs } : {};
  let since = state.last_seq;
  const selfConvId = `${me.id}:${me.id}`;

  // Prime the self-DM cursor on first run (skip backlog).
  try {
    const { messages } = await client.xchat.read(me.id);
    const newest = messages.length ? String(messages[0].sequenceId) : "0";
    if (!since) {
      since = newest;
      console.log(`[xchat_bridge] first run — self-DM cursor primed to ${since}, backlog skipped.`);
    }
  } catch (e) {
    if (!since) since = "0";
    console.error(`[xchat_bridge] self-DM prime failed: ${e?.message ?? e}`);
  }
  saveState({ last_seq: since, convs: convCursors });
  console.log(`[xchat_bridge] watching self-DM ${selfConvId} + other direct conversations on a random ${POLL_MIN_S}-${POLL_MAX_S}s window from seq ${since}`);

  function emitLines(lines) {
    if (!lines.length) return;
    const tmp = `${INBOX}.tmp`;
    for (const line of lines) appendFileSync(tmp, JSON.stringify(line) + "\n");
    try {
      appendFileSync(INBOX, readFileSync(tmp, "utf8"));
    } finally {
      try { Deno.remove(tmp); } catch {}
    }
  }

  // Walk every inbox page, then X's message-requests tray. `conversations()`
  // is only the first inbox page; a linked peer/new request beyond it would
  // otherwise never be scanned (and its linking code never seen).
  let convCache = { at: 0, list: [] };
  const CONV_CACHE_MS = 60_000;
  async function listDirectConversations() {
    if (convCache.list.length && Date.now() - convCache.at < CONV_CACHE_MS) {
      return convCache.list;
    }
    const byId = new Map();
    const seenCursors = new Set();
    let cursor = null;
    let requestsCount = null;
    for (let pageNo = 0; pageNo < 50; pageNo++) {
      const page = cursor
        ? await client.xchat.inbox({ cursor })
        : await client.xchat.inbox();
      if (page.requestsCount !== undefined && page.requestsCount !== null) {
        requestsCount = Number(page.requestsCount);
      }
      for (const conv of page.conversations || []) {
        if (conv?.conversationId) byId.set(conv.conversationId, conv);
      }
      const next = page.cursor;
      const key = next?.cursorId ? String(next.cursorId) : "";
      if (!key || seenCursors.has(key)) break;
      seenCursors.add(key);
      cursor = next;
    }
    if (requestsCount === null || requestsCount > 0) try {
      let rcursor = null;
      const seenRequestCursors = new Set();
      for (let pageNo = 0; pageNo < 20; pageNo++) {
        const page = rcursor
          ? await client.xchat.requests({ cursor: rcursor })
          : await client.xchat.requests();
        for (const req of page.requests || []) {
          if (!req?.conversationId) continue;
          let latest = req.latestSequenceId;
          if (latest === undefined || latest === null) {
            latest = req.latestMessage?.sequenceId ?? "0";
            for (const m of req.messages || []) {
              try {
                if (m?.sequenceId && BigInt(m.sequenceId) > BigInt(latest)) latest = m.sequenceId;
              } catch {}
            }
          }
          const existing = byId.get(req.conversationId) || {};
          byId.set(req.conversationId, {
            ...req,
            ...existing,
            latestSequenceId: existing.latestSequenceId ?? latest,
          });
        }
        const next = page.cursor;
        const key = next?.cursorId ? String(next.cursorId) : "";
        if (!key || seenRequestCursors.has(key)) break;
        seenRequestCursors.add(key);
        rcursor = next;
      }
    } catch (e) {
      console.error(`[xchat_bridge] requests scan failed: ${e?.message ?? e}`);
    }
    const list = [...byId.values()];
    convCache = { at: Date.now(), list };
    return list;
  }

  while (true) {
    try {
      // 1) Self-DM conversation (unchanged path).
      const selfFresh = await fetchNewMessages(client, selfConvId, since, client._xchat);
      if (selfFresh.length) {
        for (const ln of selfFresh) delete ln._sender;
        emitLines(selfFresh);
        since = selfFresh[selfFresh.length - 1].id;
        saveState({ last_seq: since, convs: convCursors });
        console.log(`[xchat_bridge] emitted ${selfFresh.length} new self-DM message(s) up to ${since}`);
      }

      // 2) Other DIRECT conversations, including XChat-encrypted ones. The
      //    inbox page gives each conversation + its latest seq; we keep a
      //    per-conversation cursor so a newly-seen peer is primed (its history
      //    isn't dumped) and only later messages are emitted. Each emitted line
      //    carries `sender` (the peer's user id) and `conv`, so the bot can
      //    relay only from explicitly linked accounts.
      try {
        const convos = await listDirectConversations();
        for (const conv of convos) {
          try {
          if (conv.type !== "direct") continue;               // skip groups
          const peerId = (conv.participants || []).find((p) => String(p) !== String(me.id));
          if (!peerId) continue;                              // self-DM handled above
          const cid = conv.conversationId;
          if (!cid) continue;
          if (convCursors[cid] === undefined) {
            // Newly-seen conversation: prime so its history isn't dumped, but
            // leave the NEWEST message eligible (latest-1) — a linking code is
            // usually the message that first surfaces the conversation, and we
            // must not skip it. `latest_message_sequence_id` is sometimes 0 in
            // the inbox payload, so fall back to reading the conversation to
            // find the true newest seq.
            let latest = 0n;
            try { latest = BigInt(conv.latestSequenceId ?? "0"); } catch { latest = 0n; }
            if (latest <= 0n) {
              try {
                const { messages } = await client.xchat.read(peerId);
                if (messages.length) latest = BigInt(messages[0].sequenceId);
              } catch (e) {
                console.error(`[xchat_bridge] prime read(${peerId}) failed: ${e?.message ?? e}`);
              }
            }
            convCursors[cid] = String(latest > 0n ? latest - 1n : 0n);
            saveState({ last_seq: since, convs: convCursors });
            console.log(`[xchat_bridge] new direct conversation with ${peerId} — cursor primed to ${convCursors[cid]}`);
            continue;
          }
          const fresh = await fetchNewMessages(client, cid, convCursors[cid], client._xchat);
          if (fresh.length) {
            const incoming = [];
            for (const ln of fresh) {
              const fromMe = String(ln._sender ?? "") === String(me.id);
              delete ln._sender;
              if (fromMe) continue; // skip our own outgoing echoes
              ln.sender = String(peerId);
              ln.conv = cid;
              incoming.push(ln);
            }
            if (incoming.length) emitLines(incoming);
            convCursors[cid] = fresh[fresh.length - 1].id;
            saveState({ last_seq: since, convs: convCursors });
            if (incoming.length) {
              console.log(`[xchat_bridge] emitted ${incoming.length} message(s) from ${peerId}`);
            }
          }
          } catch (convErr) {
            console.error(`[xchat_bridge] conversation ${conv?.conversationId ?? "?"} scan failed: ${convErr?.message ?? convErr}`);
          }
        }
      } catch (e) {
        console.error(`[xchat_bridge] conversation scan failed: ${e?.message ?? e}`);
      }
    } catch (e) {
      console.error(`[xchat_bridge] poll error: ${e?.message ?? e}`);
    }
    await new Promise((r) => setTimeout(r, nextPollMs()));
  }
}

try {
  await main();
} catch (e) {
  console.error(`[xchat_bridge] fatal: ${e?.stack ?? e}`);
  Deno.exit(1);
}
