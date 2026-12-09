# YouTube format keyboard lost its 🎵 audio options — pinned `mweb` player client

**Date:** 2026-12-09
**Status:** Fixed + verified live on the VPS (`czech`, 38.45.80.233)

## Symptom

Every YouTube link produced a format keyboard with **only video buttons and a
`—` placeholder in the audio column** (the operator: "I don't see the audio
options"). Later links produced a single `🎥 360p` (format `18`) or failed with
the storyboard error:

> YouTube accepted the cookies but only returned preview/storyboard formats.
> This means the cookie jar is bot-flagged, expired, [...]

Log evidence (`logs/bot.log`, 2026-12-05 19:37, message 28961):
`🎥 360p (3M)` + `—` + Cancel — i.e. `audios == []`.

## Root cause

`_apply_pot_options()` pinned **one** player client for every YouTube
extraction: `extractor_args.youtube.player_client = [YTDLP_POT_PLAYER_CLIENT]`
with `YTDLP_POT_PLAYER_CLIENT=mweb`.

YouTube changed its client responses: when a client is requested **alone**, the
player endpoint now answers with **storyboard-only formats** — no
`vcodec != none` and no `vcodec == none` audio. Live bisect on the VPS
(yt-dlp `2026.12.08.232658dev`, cookies + healthy PO provider on
`127.0.0.1:4417`, `js_runtimes=deno`):

| `player_client` | formats | video | audio |
|---|---|---|---|
| *(none — yt-dlp default)* | 48 | 37 | 5 |
| `mweb` | 4 | 0 | 0 |
| `web` | 4 | 0 | 0 |
| `web_safari` | 4 | 0 | 0 |
| `tv` | 4 | 0 | 0 |
| `android_vr` | 5 | 1 (`18`) | 0 |
| `ios` | 4 | 0 | 0 |

So the "cookie jar is bot-flagged" storyboard hint was a **red herring**: the
jar was fine, the PO token was fine — the client pin was the bug. `android_vr`
explains the lone `18` seen before the storyboard-only responses took over.

## Fix

- `utils/downloader/url_normalize.py::_apply_pot_options` no longer injects
  `extractor_args["youtube"]` unless the operator sets an explicit client. The
  values `""`, `"auto"`, `"default"`, `"none"` mean "let yt-dlp decide".
- `config.YTDLP_POT_PLAYER_CLIENT` default changed `mweb` → `""`.
- `.env.example` documents "leave EMPTY"; the live `.env` was set empty.
- Admin PO-token diagnosis label no longer says "mweb".
- Regression test `tests/test_pot_player_client.py` (auto → no pin, explicit →
  preserved, provider/deno still injected, non-YouTube untouched, provider-down
  raises).

Nothing else in the ladder changed: YouTube is still **cookies + PO token
only**, with no cookies-only/no-auth fallback (invariant #3).

## Verification

Probe with the shipped code path after the fix:

```
https://www.youtube.com/watch?v=dQw4w9WgXcQ
  VIDEOS: 2160p, 1440p, 1080p, 720p, 480p
  AUDIOS: 129k (140), 128k (251), 61k (250), 48k (139), 46k (249)
  BEST_AUDIO: 140
https://m.youtube.com/watch?v=YAaOrB9wCMk
  VIDEOS: 1080p … 240p | AUDIOS: 5 | BEST_AUDIO: 140
```

End-to-end `download_media` (audio `140`) was also run on the VPS to prove the
download path resolves the same default client set.

## Lesson

When the format keyboard loses a whole column, **inspect `info["formats"]`
first** — the storyboard error text points at cookies, but a client pin can
produce the same shape. Never pin a single YouTube player client; yt-dlp's
default set is multi-client by design.
