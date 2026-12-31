#!/usr/bin/env python3
"""Acquire metadata + the best available timestamped transcript for a video.

Ladder: manual captions -> auto captions in the video's ORIGINAL language ->
local ASR. Emits metadata.json + transcript.json and a deterministic quality
verdict. No LLM is involved anywhere in this file.

Usage:
    fetch_transcript.py <url-or-file> --out DIR [--lang de] [--asr-model small]
                                      [--no-asr] [--force]
                                      [--cookies-from-browser chrome]
                                      [--sleep-requests 2]
    fetch_transcript.py --self-check

Errors go to stderr as one JSON object {"error","message","fix"} and exit 1.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import importlib.util
import io
import itertools
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

if sys.version_info < (3, 10):  # noqa: UP036 - stock macOS python3 is 3.9: say so, no traceback
    sys.exit(f"this script needs Python 3.10 or newer, not {sys.version.split()[0]}")

MEDIA_EXT = {
    ".mp4",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
    ".m4v",
    ".flv",
    ".mpg",
    ".mpeg",
    ".ts",
    ".mts",
    ".m2ts",
    ".wmv",
    ".3gp",
    ".mp3",
    ".m4a",
    ".wav",
    ".aac",
    ".ogg",
    ".opus",
    ".flac",
    ".mka",
    ".wma",
    ".aiff",
}
# Region/script subtags look like "US", "BR", "Hans" — a lowercase 2-3 letter
# suffix that differs from the base is a SOURCE language, i.e. a translation.
REGION_RE = re.compile(r"^[A-Z]{2}$|^[A-Z][a-z]{3}$|^[0-9]{3}$")
# Repetition detection — see repetition_ratio() for the measurements behind these.
REP_WINDOW = 1000
REP_MIN_CHARS = 400
REP_FAIL = 0.93
REP_WARN = 0.80

# Extra yt-dlp args (cookies / pacing) applied to EVERY invocation. Set once in
# main(); a remedy that only reached one of the three calls would look like it
# had failed.
YTDLP_EXTRA: list[str] = []

# `default` carries the YouTube challenge scripts, `deno` the JavaScript runtime
# that runs them, `curl-cffi` the impersonation yt-dlp asks for on subtitles. A
# bare `yt-dlp` install has none of the three.
YTDLP_INSTALL = "uv tool install 'yt-dlp[default,deno,curl-cffi]'"
YTDLP_UPDATE = (
    "Update yt-dlp the way it was installed: `uv tool upgrade yt-dlp`, `pipx upgrade yt-dlp` "
    "or `brew upgrade yt-dlp` (`yt-dlp -U` only updates the standalone binary)."
)
COOKIE_WARNING = (
    "ask the user before adding `--cookies-from-browser <browser>`: it sends their logged-in "
    "session, and YouTube can suspend an account used this way."
)

# Where ggml models are looked for next to $WHISPER_CPP_MODEL.
MODEL_DIR = Path.home() / ".cache" / "whisper-cpp"
GGML_URL = (
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1"
)
VAD_URL = (
    "https://huggingface.co/ggml-org/whisper-vad/resolve/"
    "9ffd54a1e1ee413ddf265af9913beaf518d1639b/ggml-silero-v6.2.0.bin"
)


def die(code: str, message: str, fix: str) -> None:
    json.dump({"error": code, "message": message, "fix": fix}, sys.stderr)
    sys.stderr.write("\n")
    sys.exit(1)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    if cmd and cmd[0] == "yt-dlp":
        cmd = [cmd[0], *YTDLP_EXTRA, *cmd[1:]]
    # Tool output can carry bytes from the media's own tags: never let one bad
    # byte, or a non-UTF-8 locale, turn into a traceback.
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw
    )


def need_ffmpeg() -> None:
    for binary in ("ffmpeg", "ffprobe"):
        if not shutil.which(binary):
            die(
                "missing_dependency",
                f"{binary} is required to read the audio.",
                "Install ffmpeg (it ships both): `brew install ffmpeg` (macOS) or "
                "`sudo apt install ffmpeg`.",
            )


# --------------------------------------------------------------------------- #
# track selection
# --------------------------------------------------------------------------- #
def classify_track(code: str, base_lang: str) -> str:
    """original | regional | translation, for a YouTube caption language code.

    yt-dlp names a translation of a MANUAL track "<target>-<source>" (`ab-en` is
    "Abkhazian from English") and a translation of the AUTO track by its target
    alone (`en` on a German video). Regional/script variants (`en-US`,
    `zh-Hans`) are NOT translations. `<lang>-orig` is the untranslated auto track.
    """
    if code == base_lang:
        return "original"
    if "-" not in code:
        return "translation" if code != base_lang else "original"
    head, _, tail = code.partition("-")
    if head != base_lang:
        return "translation"
    if tail == "orig":
        return "original"
    return "regional" if REGION_RE.match(tail) else "translation"


TRANSLATION_RE = re.compile(r"^([a-z]{2,3})-([a-z]{2,3})$")


def original_auto_langs(info: dict) -> list[str]:
    """Languages of the auto tracks yt-dlp marks `<lang>-orig` (never translated)."""
    codes = info.get("automatic_captions") or {}
    return [c.removesuffix("-orig").split("-")[0].lower() for c in codes if c.endswith("-orig")]


def marked_lang(info: dict) -> str | None:
    """The language of the audio track yt-dlp marks as original, when it is only one."""
    marked = {
        f["language"].split("-")[0].lower()
        for f in info.get("formats") or []
        if isinstance(f, dict) and f.get("language") and (f.get("language_preference") or 0) >= 10
    }
    return marked.pop() if len(marked) == 1 else None


def infer_base_lang(info: dict, want_lang: str | None) -> str:
    """The video's own spoken language.

    `language` can be wrong: yt-dlp copies it from the format it would download,
    which on a dubbed video can be a dub. It marks the original audio track with
    language_preference >= 10, so that track decides when exactly one language
    carries the mark.

    `language` can be absent. Then the `<lang>-orig` auto track names it; failing
    that, the source subtag shared by "<target>-<source>" translations does.
    """
    if marked := marked_lang(info):
        return marked
    declared = info.get("language")
    if declared:
        return declared.split("-")[0].lower()
    if originals := original_auto_langs(info):
        return originals[0]
    sources: dict[str, int] = {}
    for code in info.get("automatic_captions") or {}:
        m = TRANSLATION_RE.match(code)
        if m and m.group(2) != m.group(1):
            sources[m.group(2)] = sources.get(m.group(2), 0) + 1
    if sources:
        return max(sources, key=lambda k: sources[k])
    return (want_lang or "en").split("-")[0].lower()


def spoken_lang(info: dict, kind: str, code: str) -> str:
    """The language for metadata.json, once captions are picked.

    yt-dlp's `language` can name a dub, so it only stays when it agrees with the
    evidence. Auto captions that were picked are in the spoken language. Creator
    captions can be a translation, so there the audio track or `language` decides.
    """
    captions = code.split("-")[0].lower()
    declared = info.get("language") or ""
    base = captions if kind == "auto" else marked_lang(info) or declared or captions
    return declared if declared.split("-")[0].lower() == base.split("-")[0].lower() else base


def _best_ext(fmts) -> str | None:
    exts = {f.get("ext") for f in fmts if isinstance(f, dict)}
    # json3 carries clean per-event timing; vtt is the universal fallback.
    return "json3" if "json3" in exts else ("vtt" if "vtt" in exts else None)


def pick_track(info: dict, want_lang: str | None) -> tuple[str, str, str] | None:
    """Return (kind, lang_code, ext) for the best caption track, or None.

    Manual always wins: it preserves the creator's punctuation, casing and
    speaker labels, all of which auto-captions destroy.
    """
    base = infer_base_lang(info, want_lang)

    # Manual tracks are creator-uploaded and are never auto-translations, so the
    # translation filter must NOT run on them: YouTube names real CC tracks with
    # opaque ids like "en-uYU-mmqFLq8", which that filter would discard.
    manual: list[tuple[int, str, str]] = []
    for code, fmts in (info.get("subtitles") or {}).items():
        if code in ("live_chat", "rechat"):
            continue
        ext = _best_ext(fmts)
        if not ext:
            continue
        head = code.split("-")[0].lower()
        if head == base:
            manual.append((0 if code == base else 1, code, ext))
        else:
            manual.append((2, code, ext))  # other language: last resort
    if manual:
        manual.sort()
        if manual[0][0] < 2:
            return ("manual", manual[0][1], manual[0][2])

    # With a German `de-orig` track, plain `en` is a machine translation even when
    # the video is declared English, so the original track decides this rung.
    originals = original_auto_langs(info)
    if originals and base not in originals:
        base = originals[0]
    auto: list[tuple[int, str, str]] = []
    for code, fmts in (info.get("automatic_captions") or {}).items():
        if code in ("live_chat", "rechat"):
            continue
        if classify_track(code, base) == "translation":
            continue  # machine translation of a machine transcript: compounds error
        ext = _best_ext(fmts)
        if ext:
            # `<base>-orig` is never translated. On a dubbed video plain `<base>` can be
            # a translation of a dub's captions (lang=ar&tlang=en in its URL).
            rank = 0 if code == f"{base}-orig" else 1 if code == base else 2
            auto.append((rank, code, ext))
    if auto:
        auto.sort()
        return ("auto", auto[0][1], auto[0][2])

    if manual:  # wrong-language manual subs beat nothing at all
        manual.sort()
        return ("manual", manual[0][1], manual[0][2])
    return None


# --------------------------------------------------------------------------- #
# caption parsing
# --------------------------------------------------------------------------- #
TS_RE = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})")  # WebVTT hours are optional
TAG_RE = re.compile(r"<[^>]+>")
MANUAL_OVERLAP = 3  # words; below this a repeat across cues is speech, not scrolling


def _vtt_ms(t: str) -> int:
    h, m, s, ms = TS_RE.match(t).groups()
    return ((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def parse_vtt(text: str, min_overlap: int = 1) -> list[dict]:
    """Parse WEBVTT into segments, dropping the rolling-caption duplication
    that inflates YouTube auto-captions 2-3x.

    Only a truly empty line ends a cue. YouTube puts a line holding one space
    INSIDE cues; splitting there loses the cue's text, and the words come back
    seconds late from the next cue.
    """
    segs: list[dict] = []
    for block in re.split(r"\n\n+", text.replace("\r\n", "\n")):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        cue = next((ln for ln in lines if "-->" in ln), None)
        if not cue:
            continue
        start_s, _, end_s = cue.partition("-->")
        m1, m2 = TS_RE.search(start_s), TS_RE.search(end_s)
        if not (m1 and m2):
            continue
        body = " ".join(lines[lines.index(cue) + 1 :])
        body = " ".join(html.unescape(TAG_RE.sub("", body)).split())
        if not body:
            continue
        segs.append(
            {"start_ms": _vtt_ms(m1.group(0)), "end_ms": _vtt_ms(m2.group(0)), "text": body}
        )
    return dedupe_rolling(segs, min_overlap)


def parse_json3(text: str) -> list[dict]:
    """json3 events do not roll, so only a long repeat (a re-uploaded rolling
    track) is collapsed; a word the speaker really repeated stays."""
    data = json.loads(text)
    segs = []
    for ev in data.get("events") or []:
        if "segs" not in ev or ev.get("tStartMs") is None:
            continue
        body = "".join(s.get("utf8", "") for s in ev["segs"]).strip()
        if not body or body == "\n":
            continue
        start = int(ev["tStartMs"])
        segs.append(
            {
                "start_ms": start,
                "end_ms": start + int(ev.get("dDurationMs") or 0),
                "text": " ".join(body.split()),
            }
        )
    return dedupe_rolling(segs, MANUAL_OVERLAP)


def word_overlap(prev: list[str], cur: list[str]) -> int:
    """Longest suffix of `prev` that is also a prefix of `cur`, in words."""
    for k in range(min(len(prev), len(cur)), 0, -1):
        if prev[-k:] == cur[:k]:
            return k
    return 0


def dedupe_rolling(segs: list[dict], min_overlap: int = 1) -> list[dict]:
    """Collapse YouTube's rolling captions.

    Auto-captions scroll: successive cues read "the quick brown" / "quick brown
    fox" / "brown fox jumps". Only the newly revealed words are kept. Matching a
    plain prefix is not enough — the window SHIFTS, so the repeat is an
    overlapping suffix/prefix pair, and missing it inflates a transcript two to
    three times and makes the repetition gate fire on a healthy video.

    `min_overlap` is how many words must repeat before they are dropped.
    """
    out: list[dict] = []
    prev_raw: list[str] = []  # the PREVIOUS CUE as displayed, not as trimmed
    for seg in segs:
        words = seg["text"].split()
        if not words:
            continue
        raw = words
        if prev_raw:
            k = word_overlap(prev_raw, words)
            if k < min_overlap:
                k = 0
            if k == len(words):  # nothing new in this cue
                if out:
                    out[-1]["end_ms"] = seg["end_ms"]
                prev_raw = raw
                continue
            words = words[k:]
        prev_raw = raw
        if words:
            out.append({**seg, "text": " ".join(words)})
    return out


# --------------------------------------------------------------------------- #
# quality gate (deterministic; thresholds calibrated per transcript kind)
# --------------------------------------------------------------------------- #
def assess(segs: list[dict], duration_s: float | None, kind: str) -> dict:
    factor = {"manual": 0.7, "auto": 0.85, "asr": 1.0}.get(kind, 1.0)
    text = "".join(s["text"] for s in segs)
    effective = "".join(c.lower() for c in text if c.isalnum())
    n = len(effective)
    minutes = (duration_s / 60.0) if duration_s and duration_s > 0 else None

    expected_min = 20 if minutes is None else max(20, min(400, round(minutes * 20 * factor)))
    hard_min = max(3, round(expected_min * 0.2))
    warn_cpm = 12.0 * factor
    cpm = round(n / minutes, 3) if minutes else None

    rep = repetition_ratio(effective)
    coverage, max_gap = timing_metrics(segs, duration_s)

    fails, warns = [], []
    if n == 0:
        fails.append("empty_transcript")
    elif n < hard_min:
        fails.append("suspiciously_short")
    elif n < expected_min:
        warns.append("short_for_duration")
    if (
        cpm is not None
        and minutes
        and minutes >= 1
        and cpm < warn_cpm
        and "suspiciously_short" not in fails
    ):
        warns.append("low_characters_per_minute")
    # Needs a full window to mean anything; see repetition_ratio for thresholds.
    if n >= REP_MIN_CHARS:
        if rep >= REP_FAIL:
            fails.append("highly_repetitive")
        elif rep >= REP_WARN:
            warns.append("repetitive")
    if coverage is not None:
        if coverage < 0.10:
            fails.append("very_low_timed_coverage")
        elif coverage < 0.35:
            warns.append("low_timed_coverage")
        if duration_s and max_gap is not None and max_gap > max(30_000, duration_s * 1000 * 0.4):
            warns.append("large_segment_gap")

    return {
        "status": "fail" if fails else ("warning" if warns else "pass"),
        "reasons": list(dict.fromkeys(fails + warns)),
        "metrics": {
            "effective_chars": n,
            "segments": len(segs),
            "chars_per_minute": cpm,
            "repetition_ratio": round(rep, 4),
            "timed_coverage_ratio": round(coverage, 4) if coverage is not None else None,
            "max_segment_gap_ms": max_gap,
        },
    }


def repetition_ratio(effective: str) -> float:
    """Worst per-window share of repeated 4-grams. Catches Whisper's silence
    loops and un-deduplicated rolling captions.

    Measured WINDOWED, not whole-transcript: a whole-transcript 4-gram ratio
    saturates with length (healthy prose scores 0.48 at 1 min but 0.96 at
    60 min), so a global threshold rejects every long video. Per 1000-char
    window the metric is flat in length — measured on synthetic corpora:

        healthy prose (1-120 min) 0.48-0.53   legit filler-heavy speech 0.71
        legit enumerated steps    0.86        undeduped rolling captions 0.97
        looping ASR over silence  0.98

    Hence the thresholds below sit above enumerated procedures (a normal
    tutorial transcript) and below genuine loops.
    """
    if len(effective) < REP_MIN_CHARS:
        return 0.0
    worst = 0.0
    for i in range(0, max(1, len(effective) - REP_WINDOW + 1), REP_WINDOW):
        chunk = effective[i : i + REP_WINDOW]
        if len(chunk) < 200:
            continue
        grams = [chunk[j : j + 4] for j in range(len(chunk) - 3)]
        worst = max(worst, 1.0 - (len(set(grams)) / len(grams)))
    return worst


def timing_metrics(segs, duration_s):
    if not segs or not duration_s or duration_s <= 0:
        return None, None
    total = sum(max(0, s["end_ms"] - s["start_ms"]) for s in segs)
    ordered = sorted(segs, key=lambda s: s["start_ms"])
    gap = max((b["start_ms"] - a["end_ms"] for a, b in itertools.pairwise(ordered)), default=0)
    return min(1.0, total / (duration_s * 1000)), max(0, gap)


# --------------------------------------------------------------------------- #
# acquisition
# --------------------------------------------------------------------------- #
def probe_metadata(url: str) -> dict:
    if not shutil.which("yt-dlp"):
        die(
            "missing_dependency",
            "yt-dlp is not installed but the input is a URL.",
            f"Install it: `{YTDLP_INSTALL}` (or `brew install yt-dlp`).",
        )
    p = run(
        ["yt-dlp", "--dump-json", "--skip-download", "--no-playlist", "--playlist-items", "1", url]
    )
    if p.returncode != 0:
        diagnose_ytdlp(p.stderr)
    try:
        info = json.loads(p.stdout.splitlines()[0])
        if (info.get("playlist_count") or 0) > 1:
            die(
                "playlist",
                f"This URL is a list of {info['playlist_count']} videos, not one video.",
                "Pass one video URL at a time. List them with "
                "`yt-dlp --flat-playlist --print url <url>`.",
            )
        return info
    except (ValueError, IndexError):
        die(
            "metadata_unparseable",
            "yt-dlp returned no parseable JSON for this URL.",
            "Run the same URL with `yt-dlp --dump-json` manually to see the raw failure.",
        )


def diagnose_ytdlp(stderr: str) -> None:
    detail = error_lines(stderr)
    low = detail.lower()
    # Age first: "Sign in to confirm your age" shares its opening words with the
    # bot check, and the remedies differ.
    if re.search(r"private video|members-only|confirm your age|age.restricted", low):
        die(
            "restricted",
            "The video is private, members-only, or age-restricted.",
            f"It needs a signed-in session: {COOKIE_WARNING} Or use a local file.",
        )
    if "sign in to confirm" in low or "not a bot" in low:
        die(
            "bot_check",
            "YouTube served a bot check instead of the video.",
            f"{YTDLP_UPDATE} If it persists, {COOKIE_WARNING} Datacenter/VPN IPs get the "
            "strictest treatment and no flag fixes that; use a residential connection.",
        )
    if "429" in low or "too many requests" in low or "try again later" in low:
        die(
            "rate_limited",
            f"YouTube rate-limited the request: {detail[:200]}",
            "Wait (an hour or more), or change network. Avoid running several extractions "
            f"back to back. If yt-dlp warns about impersonation, `{YTDLP_INSTALL}` adds it.",
        )
    if "unavailable" in low or "removed" in low:
        die(
            "unavailable",
            "The video is unavailable or has been removed.",
            "Verify the URL opens in a browser.",
        )
    die(
        "ytdlp_failed",
        f"yt-dlp failed: {detail[:400]}",
        f"{YTDLP_UPDATE} Then retry. If it persists, run the URL manually to see the full error.",
    )


def error_lines(stderr: str) -> str:
    """yt-dlp prints chatty WARNINGs before the real ERROR. Truncating stderr
    from the front hides the actual cause, so pull the ERROR lines out."""
    lines = [ln for ln in stderr.splitlines() if ln.startswith("ERROR")]
    return " | ".join(lines) if lines else stderr.strip()[-300:]


def fetch_captions(url: str, kind: str, lang: str, ext: str, tmp: Path) -> tuple[str | None, str]:
    """Returns (caption_text, failure_reason). A failure here is reported, not
    fatal. `tmp` must be empty: anything named captions* in it is taken as the result.

    YouTube throttles its caption (`timedtext`) endpoint INDEPENDENTLY of media
    download: observed in practice returning HTTP 429 for captions while the
    audio stream downloaded fine. Treating a caption 429 as fatal would deny the
    user a perfectly obtainable ASR transcript, so the ladder continues — but
    loudly, and the reason is recorded in metadata.json so the provenance says
    why a lower rung was used.
    """
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--no-playlist",
        "--write-subs" if kind == "manual" else "--write-auto-subs",
        "--sub-langs",
        lang,
        "--sub-format",
        f"{ext}/vtt",
        "-o",
        "captions",
        url,
    ]
    p = run(cmd, cwd=tmp)
    hits = [h for h in sorted(tmp.glob("captions*")) if h.stat().st_size > 0]
    if not hits:
        detail = error_lines(p.stderr)
        reason = (
            "rate_limited" if re.search(r"429|too many requests", detail, re.I) else "unavailable"
        )
        sys.stderr.write(f"[captions] {kind}/{lang} {reason}: {detail}\n")
        return None, f"{reason}: {detail[:200]}"
    return hits[0].read_text(encoding="utf-8", errors="replace"), ""


def download_audio(url: str, tmp: Path) -> Path:
    """Audio only, already 16 kHz mono: what Whisper uses, at a sixth of the disk."""
    cmd = ["yt-dlp", "-x", "--audio-format", "wav", "--ppa", "ExtractAudio:-ac 1 -ar 16000"]
    p = run([*cmd, "--no-playlist", "-o", "audio.%(ext)s", url], cwd=tmp)
    if p.returncode != 0:
        diagnose_ytdlp(p.stderr)
    return tmp / "audio.wav"


def extract_audio(src: str, tmp: Path) -> Path:
    wav = tmp / "audio.wav"
    p = run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            src,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(wav),
        ]
    )
    if p.returncode != 0 or not wav.exists():
        die(
            "audio_extract_failed",
            f"ffmpeg could not extract audio: {p.stderr.strip()[-300:]}",
            "Check the file plays, and that it has an audio track (`ffprobe <file>`).",
        )
    return wav


def probe_duration(path: Path) -> float | None:
    """Seconds, or None. A browser recording (.webm) often declares no duration."""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
    try:
        return float(run([*cmd, str(path)]).stdout.strip())
    except ValueError:
        return None


def find_ggml(name: str) -> Path | None:
    """A ggml file by glob, next to $WHISPER_CPP_MODEL or in MODEL_DIR."""
    env = os.environ.get("WHISPER_CPP_MODEL")
    for folder in [*([Path(env).expanduser().parent] if env else []), MODEL_DIR]:
        if hits := sorted(folder.glob(name)):
            return hits[-1]
    return None


def pick_asr(size: str | None) -> dict:
    """Which local ASR will run. Called BEFORE any download: a missing backend
    must not cost the user a gigabyte first.

    whisper.cpp is preferred (Metal on Apple Silicon); faster-whisper is the
    portable fallback. An explicit --asr-model beats $WHISPER_CPP_MODEL.
    """
    cli = shutil.which("whisper-cli") or shutil.which("whisper.cpp")
    env = Path(os.environ.get("WHISPER_CPP_MODEL") or "").expanduser()
    model = env if env.is_file() and not size else find_ggml(f"ggml-{size or 'small'}.bin")
    if cli and model:
        vad = find_ggml("ggml-silero-*.bin")
        if not vad:
            sys.stderr.write(
                "[asr] no VAD model: whisper.cpp may invent sentences over silence. Fix (under "
                f"1 MB): curl -L --create-dirs -o {MODEL_DIR}/ggml-silero-v6.2.0.bin {VAD_URL}\n"
            )
        return {"backend": "whisper.cpp", "cli": cli, "model": str(model), "vad": str(vad or "")}
    if importlib.util.find_spec("faster_whisper"):
        return {"backend": "faster-whisper", "model": size or "small", "vad": "built-in"}
    size = size or "small"
    get_model = f"`curl -L --create-dirs -o {MODEL_DIR}/ggml-{size}.bin {GGML_URL}/ggml-{size}.bin`"
    portable = (
        "re-run this same command with `uv run --no-project --with faster-whisper==1.2.1 python3` "
        "in place of `python3` (nothing is installed globally; the model downloads on first use)"
    )
    if cli:
        die(
            "no_asr_model",
            f"whisper.cpp is installed but has no `{size}` model.",
            f"Download it: {get_model}. Or {portable}.",
        )
    apple = platform.system() == "Darwin" and platform.machine() == "arm64"
    die(
        "no_asr_backend",
        "No caption track was available and no local ASR backend is installed.",
        (f"Fastest on this Mac: `brew install whisper-cpp`, then {get_model}. Or " if apple else "")
        + f"{portable}. Or accept no transcript.",
    )


def transcribe(wav: Path, asr: dict, lang: str | None) -> tuple[list[dict], str | None]:
    """(segments, detected language). Without --lang the language is DETECTED:
    whisper.cpp defaults to English, and English on German audio returns a fluent
    English translation that passes the quality gate."""
    if asr["backend"] == "whisper.cpp":
        # No `-nt`: it also stops the decoder from producing timestamps, and every
        # segment comes back 30 s long.
        base = wav.with_suffix("")
        cmd = [asr["cli"], "-m", asr["model"], "-f", str(wav), "-l", lang or "auto"]
        cmd += ["-oj", "-of", str(base), "-np"]
        if asr["vad"]:
            cmd += ["--vad", "-vm", asr["vad"]]
        p = run(cmd)
        js = base.with_suffix(".json")
        if p.returncode != 0 or not js.is_file():
            die(
                "asr_failed",
                f"whisper.cpp failed: {p.stderr.strip()[-300:]}",
                "Check the model file is complete, or try another --asr-model.",
            )
        data = json.loads(js.read_text(encoding="utf-8", errors="replace"))
        rows = [
            (s["offsets"]["from"], s["offsets"]["to"], s.get("text") or "")
            for s in data.get("transcription", [])
        ]
        found = (data.get("result") or {}).get("language")
    else:
        import numpy
        from faster_whisper import WhisperModel

        # Samples, not the path: faster-whisper 1.2.1 cannot open a file with the
        # PyAV 19 that a fresh install pulls in.
        with wave.open(str(wav)) as w:
            pcm = numpy.frombuffer(w.readframes(w.getnframes()), numpy.int16)
        # vad_filter is not optional: without it Whisper invents text over silence.
        mdl = WhisperModel(asr["model"], device="auto", compute_type="int8")
        segments, info = mdl.transcribe(
            pcm.astype(numpy.float32) / 32768, vad_filter=True, language=lang
        )
        rows = [(s.start * 1000, s.end * 1000, s.text) for s in segments]
        found = info.language
    return [
        {"start_ms": int(a), "end_ms": int(b), "text": t.strip()} for a, b, t in rows if t.strip()
    ], found


def run_asr(meta: dict, args, get_wav) -> list[dict]:
    """The ASR rung. Records what ran, and fills the language and duration the
    source did not state. `get_wav` runs only once a backend is known to exist."""
    need_ffmpeg()
    asr = pick_asr(args.asr_model)
    wav = get_wav()
    segs, found = transcribe(wav, asr, args.lang)
    meta["language"] = found or args.lang or meta["language"]
    meta["duration_s"] = meta["duration_s"] or probe_duration(wav)
    vad = "none" if not asr["vad"] else Path(asr["vad"]).name
    meta["asr"] = {"backend": asr["backend"], "model": Path(asr["model"]).name, "vad": vad}
    return segs


def from_url(src: str, args, tmp: Path) -> tuple[dict, str, str | None, list[dict]]:
    info = probe_metadata(src)
    meta = {
        "source": "youtube" if "youtube" in (info.get("extractor") or "").lower() else "url",
        "video_id": info.get("id"),
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "url": info.get("webpage_url") or src,
        "duration_s": info.get("duration"),
        "upload_date": info.get("upload_date"),
        "language": info.get("language"),
        "chapters": info.get("chapters") or [],
        "caption_failure": "no caption track offered for this video",
    }
    if picked := pick_track(info, args.lang):
        kind, code, ext = picked
        raw, meta["caption_failure"] = fetch_captions(src, kind, code, ext, tmp)
        if raw and raw.lstrip().startswith("{"):
            segs = parse_json3(raw)
        else:
            segs = parse_vtt(raw or "", 1 if kind == "auto" else MANUAL_OVERLAP)
        if segs:
            meta["language"] = spoken_lang(info, kind, code)
            return meta, kind, code, segs
    why = meta["caption_failure"] or "the caption track was empty"
    if args.no_asr:
        die(
            "no_captions",
            f"No usable caption track ({why}) and --no-asr was set.",
            "Re-run without --no-asr to transcribe locally, or wait out the rate limit.",
        )
    sys.stderr.write(f"[ladder] captions unusable ({why}); falling back to local ASR\n")
    return meta, "asr", None, run_asr(meta, args, lambda: download_audio(src, tmp))


def from_file(src: str, args, tmp: Path) -> tuple[dict, str, None, list[dict]]:
    # Absolute, because ffmpeg reads "10: standup.mp4" as a URL with protocol "10".
    local = Path(src).expanduser().absolute()
    if not local.is_file():
        die(
            "not_found",
            f"{src} is neither a URL nor an existing file.",
            "Pass a http(s) URL or a path to a local media file.",
        )
    if local.suffix.lower() not in MEDIA_EXT:
        die(
            "unsupported_input",
            f"{local.suffix} is not a recognised media extension.",
            f"Supported: {', '.join(sorted(MEDIA_EXT))}",
        )
    if args.no_asr:
        die(
            "no_captions",
            "Local files have no caption track and --no-asr was set.",
            "Re-run without --no-asr.",
        )
    need_ffmpeg()
    meta = {
        "source": "local-file",
        "video_id": None,
        "title": local.stem,
        "channel": None,
        "url": None,
        "duration_s": probe_duration(local),
        "upload_date": None,
        "language": None,
        "chapters": [],
    }
    return meta, "asr", None, run_asr(meta, args, lambda: extract_audio(str(local), tmp))


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", nargs="?", help="video URL or local media path")
    ap.add_argument("--out", type=Path, help="output directory")
    ap.add_argument(
        "--lang",
        help="spoken language, e.g. de: used for captions when the video declares none, and to "
        "override Whisper's language detection",
    )
    ap.add_argument(
        "--asr-model",
        help="Whisper size: small (default), medium, large-v3-turbo, ... Beats $WHISPER_CPP_MODEL",
    )
    ap.add_argument("--no-asr", action="store_true", help="fail instead of falling back to ASR")
    ap.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        help="pass browser cookies to yt-dlp (chrome, firefox, safari, ...) for a restricted or "
        "bot-checked video. Uses the user's logged-in session: ask first",
    )
    ap.add_argument(
        "--sleep-requests",
        type=float,
        metavar="SECS",
        help="seconds to sleep between yt-dlp requests",
    )
    ap.add_argument("--force", action="store_true", help="overwrite existing outputs")
    ap.add_argument("--self-check", action="store_true", help="run built-in assertions and exit")
    args = ap.parse_args()

    if args.self_check:
        return self_check()
    if not args.source or not args.out:
        ap.error("source and --out are required")

    if args.cookies_from_browser:
        YTDLP_EXTRA.extend(["--cookies-from-browser", args.cookies_from_browser])
    if args.sleep_requests:
        YTDLP_EXTRA.extend(["--sleep-requests", str(args.sleep_requests)])

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    tpath, mpath = out / "transcript.json", out / "metadata.json"
    if tpath.exists() and not args.force:
        die(
            "exists",
            f"{tpath} already exists.",
            "Pass --force to overwrite, or choose another --out.",
        )

    src = args.source
    # Scratch lives in a folder of its own: leftovers of an earlier video in --out
    # would otherwise be read back as this one's captions or audio.
    with tempfile.TemporaryDirectory(prefix=".tmp-", dir=out.resolve()) as td:
        if src.startswith(("http://", "https://")):
            meta, kind, track, segs = from_url(src, args, Path(td))
        else:
            meta, kind, track, segs = from_file(src, args, Path(td))

    quality = assess(segs, meta.get("duration_s"), kind)
    meta.update(
        {"transcript_source": kind, "caption_track": track, "transcript_quality": quality["status"]}
    )
    tpath.write_text(
        json.dumps(
            {"kind": kind, "track": track, "quality": quality, "segments": segs},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    mpath.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        json.dumps(
            {
                "transcript": str(tpath),
                "metadata": str(mpath),
                "kind": kind,
                "track": track,
                "language": meta["language"],
                "asr": meta.get("asr"),
                "segments": len(segs),
                "quality": quality["status"],
                "reasons": quality["reasons"],
            },
            indent=2,
        )
    )
    if quality["status"] == "fail":
        sys.stderr.write(
            json.dumps(
                {
                    "error": "transcript_quality_fail",
                    "message": f"Transcript rejected: {', '.join(quality['reasons'])}.",
                    "fix": "Inspect transcript.json. Retry with a different --lang, or with "
                    "--asr-model medium if the audio is hard. Do not build notes on this.",
                }
            )
            + "\n"
        )
        return 1
    return 0


def self_check() -> int:
    assert classify_track("en", "en") == "original"
    assert classify_track("en-orig", "en") == "original"
    assert classify_track("en-US", "en") == "regional"
    assert classify_track("zh-Hans", "zh") == "regional"
    assert classify_track("ab-en", "ab") == "translation", "auto-translation must be rejected"
    assert classify_track("de", "en") == "translation"

    # Original language is inferable from the shared source subtag of the
    # translation list even when yt-dlp reports language: NA.
    assert (
        infer_base_lang({"automatic_captions": {"en": [], "ab-en": [], "af-en": []}}, "xx") == "en"
    )
    assert infer_base_lang({"language": "de-DE"}, "en") == "de"

    real_auto = {
        "language": None,
        "subtitles": {},
        "automatic_captions": {
            "en": [{"ext": "vtt"}],
            "de": [{"ext": "vtt"}],
            "ab-en": [{"ext": "vtt"}, {"ext": "json3"}],
        },
    }
    assert pick_track(real_auto, "en") == ("auto", "en", "vtt"), pick_track(real_auto, "en")

    german = {
        "language": "de",
        "subtitles": {},
        "automatic_captions": {"de": [{"ext": "json3"}], "en-de": [{"ext": "json3"}]},
    }
    assert pick_track(german, "en") == ("auto", "de", "json3"), (
        "must not take the en-de translation"
    )

    # A German video as yt-dlp lists it: `en` is a translation of the German auto
    # track. It must lose whether the language is missing or declared wrongly.
    j3 = [{"ext": "json3"}]
    listed = {"en": j3, "de-orig": j3, "de": j3, "fr": j3}
    assert infer_base_lang({"automatic_captions": listed}, None) == "de"
    for declared in (None, "en"):
        got = pick_track({"language": declared, "automatic_captions": listed}, None)
        assert got == ("auto", "de-orig", "json3"), (declared, got)

    # A dubbed video: every dub has an `-orig` track of its own, `language` can name a
    # dub, and plain `en` is translated from one. The marked audio track decides.
    dubbed = {
        "language": "ar",
        "formats": [
            {"language": "ar", "language_preference": -1},
            {"language": "en-US", "language_preference": 10},
        ],
        "automatic_captions": {"ar-orig": j3, "ar": j3, "en": j3, "de-DE-orig": j3, "en-orig": j3},
    }
    for declared in ("ar", "en-US", None):
        got = pick_track({**dubbed, "language": declared}, None)
        assert got == ("auto", "en-orig", "json3"), (declared, got)
        want = "en-US" if declared == "en-US" else "en"
        for kind, code in (("auto", "en-orig"), ("manual", "en"), ("manual", "fr")):
            got = spoken_lang({**dubbed, "language": declared}, kind, code)
            assert got == want, (declared, kind, code, got)
    # Nothing names the spoken language: the captions that were picked do.
    unclear = {"language": None, "automatic_captions": {"ar-orig": j3, "en-orig": j3}}
    assert spoken_lang(unclear, "manual", "en-GB") == "en"

    # YouTube names real CC tracks with opaque ids; manual must still win.
    cc = {
        "language": "en",
        "subtitles": {"en-uYU-mmqFLq8": [{"ext": "vtt"}]},
        "automatic_captions": {"en": [{"ext": "json3"}]},
    }
    assert pick_track(cc, "en") == ("manual", "en-uYU-mmqFLq8", "vtt"), pick_track(cc, "en")
    assert pick_track({"subtitles": {}, "automatic_captions": {}}, "en") is None

    vtt = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nhello there\n\n"
        "00:00:03.000 --> 00:00:05.000\nhello there world\n\n"
        "00:00:05.000 --> 00:00:07.000\n<c>styled</c> tail\n"
    )
    segs = parse_vtt(vtt)
    assert [s["text"] for s in segs] == ["hello there", "world", "styled tail"], segs
    assert segs[0]["start_ms"] == 1000 and segs[0]["end_ms"] == 3000

    # Rolling captions SHIFT their window; matching a plain prefix misses them
    # entirely and inflates the transcript ~3x.
    roll = [
        {"start_ms": i * 1000, "end_ms": i * 1000 + 1000, "text": t}
        for i, t in enumerate(
            ["the quick brown", "quick brown fox", "brown fox jumps", "fox jumps over"]
        )
    ]
    assert [s["text"] for s in dedupe_rolling(roll)] == [
        "the quick brown",
        "fox",
        "jumps",
        "over",
    ], dedupe_rolling(roll)
    # A cue that adds nothing extends the previous segment instead of repeating it.
    same = [
        {"start_ms": 0, "end_ms": 1000, "text": "hello world"},
        {"start_ms": 1000, "end_ms": 2000, "text": "hello world"},
    ]
    assert dedupe_rolling(same) == [{"start_ms": 0, "end_ms": 2000, "text": "hello world"}]
    # A word the speaker repeats across two cues is speech: json3 and manual
    # tracks keep it, only a long overlap is a scrolling window.
    twice = [
        {"start_ms": 0, "end_ms": 1000, "text": "No."},
        {"start_ms": 1000, "end_ms": 2000, "text": "No."},
    ]
    assert dedupe_rolling(twice, MANUAL_OVERLAP) == twice
    assert len(dedupe_rolling(roll[:1] * 2, MANUAL_OVERLAP)) == 1

    # YouTube puts a line holding one space inside a cue. It does not end the cue.
    yt = (
        "WEBVTT\n\n00:00:01.040 --> 00:00:03.830 align:start\n \nhi<00:00:01.439><c> there</c>\n\n"
        "00:00:03.830 --> 00:00:03.840 align:start\nhi there\n \n\n"
    )
    assert parse_vtt(yt) == [{"start_ms": 1040, "end_ms": 3840, "text": "hi there"}], parse_vtt(yt)
    # Hours are optional in WebVTT, and entities are escaped text, not content.
    short = parse_vtt("WEBVTT\n\n00:01.500 --> 00:02.000\n&gt;&gt; Q&amp;A\n", MANUAL_OVERLAP)
    assert short == [{"start_ms": 1500, "end_ms": 2000, "text": ">> Q&A"}], short

    assert word_overlap(["a", "b"], ["c", "d"]) == 0
    assert word_overlap([], ["a"]) == 0

    # A scrolling 3-word window must reconstruct the original word stream
    # exactly, and must strip the ~3x bloat it introduces.
    stream = [f"w{i % 97}" for i in range(600)]
    win = [
        {"start_ms": i * 700, "end_ms": i * 700 + 2100, "text": " ".join(stream[i : i + 3])}
        for i in range(len(stream) - 2)
    ]
    rebuilt = " ".join(s["text"] for s in dedupe_rolling(win)).split()
    assert rebuilt == stream, f"lost {len(stream) - len(rebuilt)} words"
    raw_chars = sum(len(c["text"]) for c in win)
    assert raw_chars / sum(len(s["text"]) for s in dedupe_rolling(win)) > 2.5

    j3 = json.dumps(
        {
            "events": [
                {"tStartMs": 500, "dDurationMs": 900, "segs": [{"utf8": "a "}, {"utf8": "b"}]},
                {"tStartMs": 1400, "segs": [{"utf8": "\n"}]},
            ]
        }
    )
    assert parse_json3(j3) == [{"start_ms": 500, "end_ms": 1400, "text": "a b"}]

    import random

    assert repetition_ratio("abcd" * 400) >= REP_FAIL, "looping ASR must read as repetitive"

    # Length invariance: the whole-transcript version of this metric saturated
    # with duration and failed every long video. Healthy prose must stay under
    # REP_WARN at 1 minute AND at 2 hours.
    random.seed(7)
    vocab = [
        "the",
        "quick",
        "brown",
        "fox",
        "jumps",
        "over",
        "lazy",
        "dog",
        "retrieval",
        "augmented",
        "generation",
        "embedding",
        "vector",
        "database",
        "index",
        "chunk",
        "semantic",
        "search",
        "latency",
        "throughput",
        "model",
        "context",
        "window",
        "token",
        "cost",
        "inference",
        "prompt",
        "cache",
        "evaluation",
    ]
    for minutes in (1, 30, 120):
        prose = " ".join(random.choice(vocab) for _ in range(minutes * 150))  # noqa: S311 - jitter and humanisation timing, never cryptographic
        eff = "".join(c.lower() for c in prose if c.isalnum())
        assert repetition_ratio(eff) < REP_WARN, f"healthy {minutes}min prose flagged"

    # A legitimate step-by-step tutorial is repetitive but must not FAIL.
    steps = "".join(f"step{i}clickthebuttonthenwait" for i in range(300))
    assert REP_WARN <= repetition_ratio(steps) < REP_FAIL, "enumerated steps must warn, not fail"

    good = [
        {
            "start_ms": i * 1000,
            "end_ms": i * 1000 + 900,
            "text": " ".join(random.choice(vocab) for _ in range(12)),  # noqa: S311 - jitter and humanisation timing, never cryptographic
        }
        for i in range(60)
    ]
    assert assess(good, 60.0, "auto")["status"] == "pass", assess(good, 60.0, "auto")
    assert assess([], 60.0, "auto")["status"] == "fail"
    loop = [
        {"start_ms": i * 1000, "end_ms": i * 1000 + 1000, "text": "thanks for watching"}
        for i in range(120)
    ]
    assert "highly_repetitive" in assess(loop, 120.0, "asr")["reasons"]
    sparse = [{"start_ms": 0, "end_ms": 1000, "text": "x" * 50}]
    assert assess(sparse, 600.0, "asr")["status"] == "fail"

    noise = "WARNING: Your yt-dlp version is older than 90 days!\n" * 20
    for message, code in (
        ("ERROR: [youtube] x: Sign in to confirm your age. This video may be", "restricted"),
        ("ERROR: [youtube] x: Sign in to confirm you're not a bot.", "bot_check"),
        ("ERROR: HTTP Error 429: Too Many Requests", "rate_limited"),
        ("ERROR: the real cause", "ytdlp_failed"),
    ):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.suppress(SystemExit):
            diagnose_ytdlp(noise + message)
        said = json.loads(err.getvalue())
        assert said["error"] == code, said
        assert code != "ytdlp_failed" or "the real cause" in said["message"], said

    check_with_fake_tools()
    print("self-check OK")
    return 0


def check_with_fake_tools() -> None:
    """The whole run against stand-ins for yt-dlp, ffmpeg and whisper-cli: no
    network, no model. Captions fail, so the ladder has to reach ASR."""
    fake = f"""#!{sys.executable}
import json, pathlib, sys
a = sys.argv
name = pathlib.Path(a[0]).name
if name == "ffprobe":
    print("N/A")
elif "--dump-json" in a and "dubbed" in a[-1]:
    original = {{"language": "en-US", "language_preference": 10}}
    captions = {{"ar-orig": [{{"ext": "vtt"}}], "en-orig": [{{"ext": "vtt"}}]}}
    print(json.dumps({{"id": "y", "duration": 9, "language": "ar", "formats": [original], "automatic_captions": captions}}))
elif "--write-auto-subs" in a:
    assert a[a.index("--sub-langs") + 1] == "en-orig", a
    pathlib.Path("captions.en-orig.vtt").write_text("WEBVTT\\n\\n00:00.000 --> 00:09.000\\nhello there\\n")
elif "--dump-json" in a:
    print(json.dumps({{"id": "x", "title": "t", "duration": 9, "subtitles": {{"en": [{{"ext": "vtt"}}]}}}}))
elif "--write-subs" in a:
    sys.exit("ERROR: HTTP Error 429: Too Many Requests")
elif name == "yt-dlp":
    pathlib.Path("audio.wav").write_bytes(b"new")
elif name == "whisper-cli":
    assert "-nt" not in a and a[a.index("-l") + 1] == "auto", a
    assert pathlib.Path(a[a.index("-f") + 1]).read_bytes() == b"new"
    row = {{"offsets": {{"from": 0, "to": 8000}}, "text": " Guten Tag und willkommen"}}
    out = {{"result": {{"language": "de"}}, "transcription": [row]}}
    pathlib.Path(a[a.index("-of") + 1] + ".json").write_text(json.dumps(out))
"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for name in ("yt-dlp", "ffmpeg", "ffprobe", "whisper-cli", "ggml-small.bin"):
            (root / name).write_text(fake)
            (root / name).chmod(0o755)
        # Leftovers of another video, and a folder name with template characters.
        out = root / "100% dönè"
        out.mkdir()
        (out / "captions.en.vtt").write_text("WEBVTT\n\n00:01.000 --> 00:09.000\nold video\n")
        (out / "audio.wav").write_bytes(b"old")
        env = {**os.environ, "PATH": td, "WHISPER_CPP_MODEL": str(root / "ggml-small.bin")}
        p = subprocess.run(
            [sys.executable, __file__, "https://example.com/v", "--out", str(out)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert p.returncode == 0, p.stderr
        said = json.loads(p.stdout)
        assert (said["kind"], said["language"]) == ("asr", "de"), said
        assert said["asr"]["backend"] == "whisper.cpp", said
        text = (out / "transcript.json").read_text(encoding="utf-8")
        assert "willkommen" in text and "old video" not in text, text
        assert not list(out.glob(".tmp-*")), "scratch folder left behind"

        # A dubbed video: yt-dlp names the dub, the captions are the original.
        p = subprocess.run(
            [sys.executable, __file__, "https://example.com/dubbed", "--out", str(root / "d")],
            capture_output=True,
            text=True,
            env=env,
        )
        assert p.returncode == 0, p.stderr
        meta = json.loads((root / "d" / "metadata.json").read_text(encoding="utf-8"))
        assert (meta["caption_track"], meta["language"]) == ("en-orig", "en"), meta


if __name__ == "__main__":
    sys.exit(main())
