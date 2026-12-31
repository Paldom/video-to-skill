# Changelog

All notable changes to this repository's skills are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning: [SemVer](https://semver.org) on the plugin manifest
(breaking skill-interface change → major, new skill → minor, fix → patch).

## [Unreleased]

### Fixed
- `video-transcribe`: on a dubbed video, `metadata.json` could name the language of a dub
  while the captions were in the original language. `language` is the spoken language;
  `caption_track` says which captions were used.

### Changed
- README: screenshots and the saved transcript can show secrets that the note leaves out.
- `video-notes`: declares the two skills it runs, has a test case with a key in a screenshot,
  and was measured for the first time. The README has the results under Limits.

## [0.3.1] - 2026-12-23

### Fixed
- `video-transcribe`: on a video with dubbed audio tracks the transcript could come from a
  dub, or from a machine translation of one. YouTube lists an "original" caption track per
  dub, and yt-dlp's `language` can name a dub too. The language now comes from the audio
  track yt-dlp marks as original, and its `<lang>-orig` captions are preferred over plain
  `<lang>`. Contributed by @alishohadaee (#8).

## [0.3.0] - 2026-12-23

### Fixed
- `video-transcribe`: a local video or an uncaptioned one that is not in English came
  back as a fluent **English translation** marked `en` and `pass` when whisper.cpp
  did the work. The spoken language is now detected, and recorded in the metadata.
- `video-transcribe`: whisper.cpp transcripts had one segment per 30 seconds, so
  every timestamp in a note could be half a minute off. Segments now follow the
  sentences.
- `video-transcribe`: a fresh `faster-whisper` install failed, because its current
  release cannot open files with PyAV 19. The script no longer depends on that step.
- `video-transcribe`: with `--force` in a folder used before, a failed caption
  download returned the previous video's captions, and its audio could be
  transcribed again.
- `video-transcribe`: words a speaker really repeats are kept in creator captions
  and in YouTube's json3 format; the first words of a YouTube VTT cue no longer come
  seconds late; captions with `MM:SS` times, without hours, are read.
- `video-transcribe`: an English machine translation was picked for a non-English
  video when YouTube declared no language, or the wrong one.
- `video-transcribe`: age-restricted videos are no longer reported as a bot check,
  the real yt-dlp error is shown instead of its warnings, and a playlist link says
  so instead of transcribing its first video.
- `video-keyframes`: the download command could leave `video.mp4.webm`, which the
  next command did not find. Vertical videos now keep a readable size.
- `video-keyframes`: a scrolling screen no longer writes thousands of full-size
  images (3601 for a 3-minute clip, budget 60).
- `video-keyframes`: `clip` returned frames of an earlier clip with wrong times, and
  wrong times beyond 999 frames.
- `video-keyframes`: stretches left empty after trimming to the budget are now
  sampled; before, a full budget left them blind. `timeline.json` has a new
  `largest_gap_s`.
- `video-keyframes`: an audio-only file or a window outside the video is an error,
  not an empty timeline.
- Both scripts: recordings without a stored duration (browser recordings), file names
  such as `10: standup.mp4`, folders with a `%` in the name, and a missing ffmpeg
  (also reported by @alishohadaee, #9).
- Both scripts: on Python 3.9, the `python3` that macOS ships, they say which version
  they need instead of ending in a traceback.
- Corrected: `-vsync` was removed in ffmpeg 9, not in 8.

### Added
- `video-keyframes`: `--ocr-lang` for text on screen that is not English.
- `video-transcribe`: finds models in `~/.cache/whisper-cpp/`, honours `--asr-model`
  with whisper.cpp, uses a voice-activity model when there is one, and checks that
  Whisper can run before it downloads audio. The summary names the backend and model.
- Missing tools and models come with the exact command, including a way to run
  `faster-whisper` without installing it.

### Changed
- `yt-dlp` is installed with the JavaScript runtime and extras that YouTube now needs.
- README rewritten around what you get, with an excerpt of a real note.
- The scripts' self-checks now run in `make check` and in CI, beside the skillskit 0.4
  tooling (live evals against a real agent, stricter checks).

### Security
- Transcripts, titles and on-screen text are treated as untrusted data in all three
  skills, not only in `video-notes`.
- The agent asks before it uses browser cookies (YouTube can suspend the account) and
  before it installs or downloads anything.
- Model downloads are pinned to a fixed revision.

## [0.2.0] - 2026-08-31

### Added
- Adopted the current skillskit gate: executed trigger evals scoring every trigger
  prompt against every skill description (rank-1 routing accuracy 86.7%), a security
  scan over skill content and bundled scripts, ruff lint and format, README-shape
  validation, pre-commit hooks and a write-time lint hook.

### Changed
- Skill descriptions sharpened where the eval gate showed a sibling outranking a
  skill on its own trigger prompts, or a stated non-trigger matching better than any
  trigger. Fixes changed the scope boundary, not just the wording.

### Fixed
- Findings the new lint gate surfaced in this repo's own scripts, fixed at the
  source; where a rule was wrong for a line it is suppressed there with its reason.

### Added
- `video-notes` — turns a YouTube URL or local video into one markdown knowledge
  note with inline screenshots and rendered timestamp deep links. Orchestrates
  the two skills below; ships a note template, genre routing, ordered evidence
  rules (credential redaction, pixels-over-narration, cite-or-flag) and
  prompt-injection handling for video-sourced text.
- `video-transcribe` — caption ladder (creator captions → original-language
  auto-captions → local Whisper) with a deterministic, model-free quality gate.
  Refuses YouTube auto-translations, which compound ASR and MT error.
- `video-keyframes` — scene-change frame capture with a threshold derived from
  each video's measured scene-score distribution, perceptual-hash dedup with
  pinned frames, OCR, and a `timeline.json` digest plus on-demand `frame-at` /
  `clip` re-sampling.
- `docs/setup-prompt.md` — paste-ready `/goal` running all three end to end.
- Repository scaffolded from the skills template.

### Fixed
- `video-keyframes`: coverage was checked on candidate frames but perceptual
  dedup runs afterwards and can empty a stretch entirely. On a 13.6-minute talk
  this opened a 280 s blind spot under a 120 s limit — and it swallowed the one
  slide carrying the setup commands. Coverage is now re-checked after dedup and
  after budget trimming, and blind stretches are interval-sampled.
- `video-transcribe`: rolling-caption dedup only matched a plain prefix, so it
  did nothing on YouTube's actual scrolling window ("a b" / "b c" / "c d") and
  left transcripts ~3x inflated. Now trims the overlapping suffix/prefix at word
  level and reconstructs the source stream exactly.
- `video-transcribe`: a caption-endpoint HTTP 429 no longer aborts the run.
  YouTube throttles `timedtext` independently of media download (observed:
  captions 429 while audio downloaded fine), so the ladder continues to ASR and
  records `caption_failure` in metadata.

### Notes
- The transcript repetition metric is measured **per 1000-character window**,
  not per transcript. A whole-transcript ratio saturates with duration (0.48 at
  1 min, 0.96 at 60 min on healthy prose), so a global threshold rejects every
  long video. Fail threshold is 0.93, above the 0.86 that a legitimate
  enumerated procedure measures.
- Scene thresholds are measured, not assumed: a full slide transition on a light
  deck scores ~0.03, so the conventional `gt(scene,0.4)` finds nothing there.
- ffmpeg 8 removed `-vsync` (it hard-errors); the scripts probe for `-fps_mode`
  and fall back only on older builds.
