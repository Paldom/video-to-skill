# Caption ladder and quality gate

Reference for `video-transcribe`. Read when a transcript came out wrong, when
choosing a language, or when tuning the quality thresholds.

**Contents:** [Track selection](#track-selection) · [Why not translations](#why-auto-translations-are-refused) ·
[Parsing](#parsing) · [ASR](#asr-backends) · [Language](#language-of-the-asr-rung) · [Quality gate](#the-quality-gate) ·
[yt-dlp failures](#yt-dlp-failure-modes)

## Track selection

Order, best first:

1. **Manual / creator captions** (`--write-subs`). Human punctuation, casing,
   speaker labels. Always preferred.
2. **Auto-captions in the video's own language** (`--write-auto-subs`).
   Unpunctuated and uppercase-ish, but genuinely time-aligned.
3. **Local ASR.** Used for local files and for videos with no caption track.

### Determining the video's language

`yt-dlp --dump-json` exposes `language`, but it can be `null` — the classic
`jNQXAC9IVRw` is. The fallback is structural. yt-dlp marks the untranslated auto
track `<lang>-orig`, so a list with `de-orig` is a German video. Without one, the
source subtag shared by `ab-en`, `aa-en`, `af-en`… names the language.

On a **dubbed** video `language` can also be wrong: yt-dlp copies it from the format it
would download, which can be a dub, and every dub has an `-orig` caption track of its own.
yt-dlp marks the original audio track with `language_preference` ≥ 10. When exactly one
language carries that mark, it decides, before `language`. There the plain `en` track can
be a translation of a dub's captions (`lang=ar&tlang=en` in its URL), so `en-orig` is taken
before `en`. Checked on `5_N84t1rUU0`: spoken English, 20 `-orig` tracks.

### Code shapes

| Code | Meaning | Accepted |
| --- | --- | --- |
| `en` on an English video | plain track in that language | yes |
| `en` on a German video, auto list | English **from** the German auto track — a machine translation | **no** |
| `en-orig` | untranslated auto track | yes, before plain `en` |
| `en-US`, `zh-Hans`, `pt-BR` | regional / script variant | yes |
| `en-uYU-mmqFLq8` | a real CC track with an opaque id | yes (manual only) |
| `ab-en` | Abkhazian **from** an English manual track — a machine translation | **no** |

yt-dlp names a translation of the auto track by its target alone, and adds the
source only for translations of a manual track. The code by itself therefore
does not say whether a plain `en` is original: the video's language does.

The opaque-id form is why the translation filter must not run on manual tracks:
`en-uYU-mmqFLq8` splits into `en` + `uYU-mmqFLq8`, which looks like a
translation but is a creator-uploaded CC1 track. Manual tracks are never
auto-translations, so they are filtered on language prefix only.

## Why auto-translations are refused

An auto-translation is a machine translation *of a machine transcription*. Two
error rates compound, and the result is confidently wrong in a way that reads
fluently — the worst failure shape for a knowledge note. If the user genuinely
wants another language, transcribe in the original and translate as a separate,
labelled step.

## Parsing

`json3` is preferred when offered: `events[].tStartMs` / `dDurationMs` /
`segs[].utf8` give clean per-event timing. It is not always available — plenty
of original tracks offer only `vtt` while their translations offer json3.

VTT needs these clean-ups:

- **inline word-timing tags** (`<00:00:01.500>`, `<c>`) are stripped and entities
  (`&gt;&gt;`) decoded;
- **a line holding one space** sits inside YouTube's cues and does not end them;
- **rolling duplication** — each cue repeats the tail of the previous one, which
  inflates a transcript two to three times and wrecks any repetition metric.
  Only newly added text is kept. This applies to auto-caption VTT; json3 and
  manual tracks do not roll, so there a repeated word is one the speaker said
  twice, and only an overlap of three words or more is collapsed.

## ASR backends

| Backend | Best on | Notes |
| --- | --- | --- |
| whisper.cpp (`whisper-cli`) | Apple Silicon | Metal; needs a `ggml-<size>.bin` file, see below |
| faster-whisper | NVIDIA GPU, or any CPU | CTranslate2; the script runs it on the CPU on a Mac |

Both use Whisper weights; mostly the runtime differs. `large-v3-turbo` is the size to
try when `small` struggles: OpenAI lists it at about 8x the speed of `large-v3`
for a minor loss of quality.

**whisper.cpp models.** The script takes the file in `WHISPER_CPP_MODEL`, else
`~/.cache/whisper-cpp/ggml-small.bin`. An explicit `--asr-model <size>` wins over
both and picks `ggml-<size>.bin` from either folder. A name ending in `.en`
understands English only.

**faster-whisper without installing it:** put
`uv run --no-project --with faster-whisper==1.2.1 python3` in place of `python3`.
Version 1.2.1 cannot open a media *file* with PyAV 19, which a fresh install
pulls in (`unexpected keyword argument 'metadata_errors'`). The script passes it
samples instead and is not affected; if you call the library yourself, add
`--with 'av<19'`.

**VAD is not optional.** Whisper's decoder keeps emitting tokens over silence.
Measured on 90 silent seconds after a talk, `small` without VAD added "Thanks for
watching and see you next time!" and two requests to post questions in the
comments; with VAD, nothing. faster-whisper brings its own VAD model. whisper.cpp
needs the Silero file: the script uses any `ggml-silero-*.bin` in the model
folder and prints the download command when there is none. With VAD on,
whisper.cpp may start a segment that follows a pause a second or two early.

## Language of the ASR rung

`whisper-cli` assumes English unless told otherwise, and English on German audio
does not fail: it returns a fluent English *translation* that passes the quality
gate. The script therefore passes `-l auto` and records what was detected.
Detection listens to the opening, so music or a greeting in another language can
mislead it: re-run with `--lang <code>`.

Segment timestamps drift on long audio. Caption timings are already aligned and
should be preferred; word-accurate ASR timing needs forced alignment (WhisperX),
which is out of scope here.

## The quality gate

Deterministic, no model. Thresholds scale with duration and with how the
transcript was produced (`kind_factor`: manual 0.7, auto 0.85, asr 1.0).

```
expected_min_chars = clamp(round(duration_min * 20 * kind_factor), 20, 400)
hard_min_chars     = max(3, round(expected_min * 0.2))
warning_min_cpm    = 12.0 * kind_factor
repetition         fail >= 0.93   warn >= 0.80   (>= 400 effective chars)
timed coverage     fail <  0.10   warn <  0.35
large_segment_gap  max_gap > max(30s, 0.4 * duration)
```

### Repetition is measured per window, not per transcript

A whole-transcript distinct-4-gram ratio **saturates with length**. Measured on
synthetic prose: 0.48 at one minute, 0.87 at fifteen, 0.96 at sixty. A global
0.85 threshold therefore rejects every video longer than about fifteen minutes —
the metric is measuring duration, not quality.

Measured per 1000-character window it is flat in length:

| Content | Windowed ratio |
| --- | --- |
| healthy prose, 1 min to 2 h | 0.48 – 0.53 |
| filler-heavy, small-vocabulary speech | 0.71 |
| legitimate enumerated procedure ("step 1… step 2…") | 0.86 |
| un-deduplicated rolling captions | 0.97 |
| Whisper looping over silence | 0.98 |

The fail line sits at **0.93**, not the 0.85 this was ported from: an enumerated
tutorial — exactly the content this repo targets — measures 0.86 and must not be
rejected. It warns instead.

## yt-dlp failure modes

**Bot check** (`Sign in to confirm you're not a bot`). Fix order: update yt-dlp
first, since old versions trigger it on their own. `yt-dlp -U` only updates the
standalone binary; otherwise use `uv tool upgrade`, `pipx upgrade` or
`brew upgrade`. Then `--cookies-from-browser <browser>`, with the user's
agreement: yt-dlp's own guide warns that an account used this way can be banned,
temporarily or permanently, and says cookies are only needed for content that
requires an account. Datacenter and VPN ranges get the strictest treatment and no
flag fixes that. (`Sign in to confirm your age` is a different error and does
need a session.)

**PO tokens.** Some YouTube clients require a proof-of-origin token, for media or
for subtitles, and yt-dlp cannot generate one. By default it picks clients that
do not need it, so there is nothing to set up. If it reports missing subtitles
"because a PO token was not provided", let the ladder fall through to ASR; token
provider plugins exist, but they are third-party code for the user to choose.

**HTTP 429 on captions.** Rate limiting, easily triggered by running several
extractions back to back. Note that YouTube throttles the caption (`timedtext`)
endpoint **independently of media download** — captions can return 429 while the
audio stream downloads fine, which is why a caption 429 is reported and recorded
rather than treated as fatal.

Once an IP is blocked it stays blocked, and it is not a rate you can back off
from. Measured on one throttled connection, all of these still returned 429:

| Attempted remedy | Result |
| --- | --- |
| plain retry | 429 |
| `--sleep-subtitles 3 --retries 5 --retry-sleep 10` | 429 |
| `youtube-transcript-api` (different HTTP path) | `IpBlocked` |
| `player_client=android` / `ios` / `tv` / `web_safari` / `mweb` | 429 / 403 / no captions |
| **`--cookies-from-browser chrome`** (99 cookies extracted and sent) | **429** |

The cookie result is worth stating plainly because it contradicts the common
advice: cookies are widely recommended for 429, and on a caption-throttled IP
they did not help. Cookies establish *who* you are, not *where* the request came
from, and this block is on the origin. (Caveat: it was not confirmed whether that
browser profile held a logged-in YouTube session, so an authenticated cookie jar
may still behave differently. Try it, but do not count on it.)

What is left, in order: a different network (mobile hotspot, or off the VPN —
datacenter ranges are treated worst); or wait hours. The ASR rung keeps working
throughout, so a transcript is still obtainable meanwhile — which is exactly why
a caption 429 is recorded rather than treated as fatal.

### The YouTube Data API is not a way around this

A Data API **key** cannot fetch caption text for a video you do not own:

- `captions.download` requires permission to edit the video's captions, so an API
  key alone is rejected.
- `captions.list` accepts an API key for public videos, but returns track metadata
  only, never the captions.

So an API key buys nothing for third-party transcripts. It can serve *metadata*
(`videos.list`, 1 quota unit, returns title/channel/duration/`contentDetails.caption`),
but metadata was never the bottleneck — `--dump-json` keeps working while
captions are throttled, and if extraction is blocked outright there is no media
to transcribe either. Not worth the credential.

The one case where the Data API genuinely helps: **your own uploads.** With OAuth
as the channel owner, `captions.download` is a supported, ToS-clean path that
never touches `timedtext`. Worth using for your own content; useless for
everyone else's.

**Missing JavaScript runtime.** yt-dlp solves YouTube's challenges with an external
runtime plus the `yt-dlp-ejs` scripts; without them extraction is deprecated and
formats go missing. `uv tool install 'yt-dlp[default,deno,curl-cffi]'` installs
the scripts, the runtime and the browser impersonation yt-dlp asks for on
subtitle downloads. The Homebrew formula includes all three. Only `deno` is
enabled by default: to use an installed Node 22 or newer instead, put
`--js-runtimes node` in the yt-dlp configuration file.

**Diagnostic:** `yt-dlp -F <url>`. A populated format table means the challenge
cleared; an empty or low-resolution-only table means extraction worked but
formats are gated — a proof-of-origin problem, not a bot-check one.
