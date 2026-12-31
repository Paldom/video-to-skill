<p align="center">
  <img src="assets/icon.svg" alt="video-to-skill icon" width="96"/>
</p>

# Video to Skill

**Agent skills that turn a YouTube link or a local recording into Markdown notes you can check: every claim links to its second, and the slides and commands that matter are embedded as screenshots.**

[Quick start](#quick-start) · [What a note looks like](#what-a-note-looks-like) · [Skills](#skills) · [How it works](#how-it-works) · [Limits](#limits) · [Full example](docs/example.md)

[![CI](https://github.com/Paldom/video-to-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/Paldom/video-to-skill/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![skills.sh](https://skills.sh/b/Paldom/video-to-skill)](https://skills.sh/Paldom/video-to-skill)

🎬 **a video** → 📝 **timed transcript** → 🖼️ **the frames that show something new** → 📒 **`note.md` with links and screenshots**

For anyone who learns from talks, tutorials and screen recordings and wants the content in Obsidian, a wiki or a repo. A summary made from the transcript alone misses what was only on screen. These three [Agent Skills](https://agentskills.io) keep what was said, what was shown, and when.

## What you get

- 🔗 **Claims you can check.** Each one links to the second it was said, and the links are built from the transcript's own timings.
- 🖥️ **Commands copied from the screen.** Flags, versions and file names are read off the frame, because narration skips them and OCR garbles them.
- 🗣️ **A transcript for any video with speech.** The creator's captions first, then YouTube's in the original language, then Whisper on your machine. Never a machine translation.
- 🚦 **A warning when the transcript is bad.** A script flags loops, gaps and missing text before anything is built on it.
- 🎞️ **Slides without the duplicates.** The scene threshold is measured for each video, so light slide decks work and a long talk stays at 100 frames or fewer.
- 🔐 **No keys needed, and secrets left out of the text.** The skills need no API key, and the agent is told not to copy a password or key it sees on screen. Screenshots, `transcript.json` and `timeline.json` are saved as they are, so check them before you share a note.

## Quick start

You need Node.js for `npx`, an agent that reads Agent Skills (Claude Code, Codex, Cursor and others), `python3` 3.10 or newer, and `ffmpeg`. Links need `yt-dlp` too: [What to install](#what-to-install).

```bash
npx skills add Paldom/video-to-skill
```

Then paste a link, name a file, or ask in plain words:

```text
/video-notes https://www.youtube.com/watch?v=wykPErJ8M-8
turn ~/Videos/onboarding.mp4 into notes for our wiki
what's on screen at 4:20 in demo.mp4?
```

The first one writes a folder named after the video, with `note.md`, the screenshots it uses, and the transcript it cites.

## What a note looks like

Part of the note from the first command above, a 13-minute Apple talk that ships with creator captions:

> **Setting up your own agent** — [04:36](https://www.youtube.com/watch?v=wykPErJ8M-8&t=276s)
>
> <img src="docs/frames/gap_00301188.jpg" alt="Slide from the talk with two commands: pip install mlx-lm, and mlx_lm.server with a model name" width="560"/>
>
> **Figure.** The setup slide. The narration says only "run `mlx_lm.server` with a model that supports tool calling" — the concrete model identifier `mlx-community/Qwen-3.5-4B-8bit` appears only on screen.

On that run the script kept 50 frames, and the agent opened 3 of them. OCR had read the package name as `mlx-1m`; the note has `mlx-lm`, because commands are taken from the image. The whole note, with its chapters, quotes and list of gaps, is in [docs/example.md](docs/example.md).

## Skills

| Skill | Use it when | What you get | Try |
| --- | --- | --- | --- |
| [`video-notes`](skills/video-notes/) | You want the content of a video as a document | One Markdown note with takeaways, chapters, screenshots, quotes, open questions and a record of its sources. It runs the other two for you | `/video-notes <link or file>` |
| [`video-transcribe`](skills/video-transcribe/) | You only need the words | `transcript.json` with millisecond timings, `metadata.json`, and a verdict: pass, warning or fail | `/video-transcribe interview.mov` |
| [`video-keyframes`](skills/video-keyframes/) | You only need what was on screen | The frames that show something new, their text, and `timeline.json`, which lists what was visible when | `/video-keyframes demo.mp4` |

## How it works

```mermaid
flowchart LR
  V["Video link or file"] --> T["Transcript<br/>captions, else Whisper"]
  T --> Q{"Quality check"}
  Q -->|fail| S["Stop and say why"]
  Q -->|pass or warning| G{"Anything to see?"}
  G -->|slides, code, screens| F["Key frames + OCR<br/>timeline.json"]
  G -->|podcast, interview| N["note.md"]
  F --> N
```

The agent reads the timeline as text first and opens only the few images the note needs. The scripts do the exact work (timings, frame selection, the quality check) and the agent does the judging and writing. To run it as one unattended goal with a check after each step, paste [docs/setup-prompt.md](docs/setup-prompt.md).

## What to install

| Tool | Needed for | Install |
| --- | --- | --- |
| `ffmpeg` | everything | `brew install ffmpeg` or `sudo apt install ffmpeg` |
| `yt-dlp` with a JavaScript runtime | links | `brew install yt-dlp` or `uv tool install 'yt-dlp[default,deno,curl-cffi]'` |
| Whisper | videos without captions, local files | On Apple Silicon `brew install whisper-cpp`; elsewhere the skill runs `faster-whisper` through [`uv`](https://docs.astral.sh/uv/) with nothing installed globally. The default model is about 490 MB |
| `tesseract` | text on screen (optional) | `brew install tesseract` or `sudo apt install tesseract-ocr` |

You do not have to prepare all of it: when something is missing, the skill stops and shows the exact command.

| Other ways to install the skills | Command |
| --- | --- |
| Specific agents | `npx skills add Paldom/video-to-skill -a codex -a cursor` |
| GitHub CLI 2.90 or newer | `gh skill install Paldom/video-to-skill` |
| One skill, pinned to a release | `gh skill install Paldom/video-to-skill video-transcribe --pin v0.3.1` |
| Claude Code plugin | `/plugin marketplace add Paldom/video-to-skill`, then `/plugin install video-to-skill@video-to-skill` |

`video-notes` needs the other two, so install all three unless you only want the words or the frames.

## Limits

- It writes notes. Despite the repository's name, it does not generate a new skill from a video.
- Agents do not always pick `video-notes` by themselves. In a test with the model Sonnet 5.6 on 31 December 2026, it was picked for 5 of 8 requests that needed it, and for none of the 8 that did not. Type `/video-notes` to be sure.
- It is not proven that `video-notes` makes better notes than the other two skills alone. In the same test, 15 of 15 notes passed all checks with it and 12 of 15 without it, which can be chance. All three failures were one task, with a key visible in a screenshot. [Record](skills/video-notes/evals/evidence.jsonl)
- YouTube sometimes blocks a network, above all data centers and VPNs. Captions can fail while the audio still downloads, and then Whisper takes over. If YouTube blocks everything, use a local file.
- Your agent's model reads the transcript and the frames it opens. Transcription and OCR run on your machine, but a confidential recording still reaches your model provider.
- Whisper guesses. Names and jargon come out wrong, so the note says when its source is Whisper and not captions.
- One video per run, no playlists. Beyond about three hours, run it in parts, or the gaps between frames grow.
- An animation that explains itself only through movement is not captured by still frames.
- Clickable timestamps are for YouTube. Local files and other sites get plain `[HH:MM:SS]`. Of the sites `yt-dlp` supports, only YouTube has been tried.
- Tried on macOS. Linux should work; Windows is untested.
- Downloading from YouTube conflicts with its Terms of Service, and captions can be copyrighted. The skills are for personal notes on videos you may watch.

## Repository structure

```
skills/           # the three skills: SKILL.md, evals/, scripts/, references/
docs/             # full example, setup prompt, authoring guide, eval method
scripts/          # the gate that hooks and CI run
skills.sh.json    # groupings for the skills.sh page
.claude-plugin/   # plugin and marketplace manifests
```

Agent instructions are in [AGENTS.md](AGENTS.md), and `make check` runs the full gate. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## Contributing and support

Contributions are welcome: [CONTRIBUTING.md](CONTRIBUTING.md) has the skill-proposal process and the PR checklist, and the [Code of Conduct](CODE_OF_CONDUCT.md) applies. Questions go to [SUPPORT.md](SUPPORT.md), bugs and proposals to the [issue templates](../../issues/new/choose), security problems privately as [SECURITY.md](SECURITY.md) describes.

## License

[MIT](LICENSE) © 2026 Paldom

<!-- attribution:start -->
---

[![Built with skillskit](https://img.shields.io/badge/built%20with-skillskit-F5A623)](https://github.com/Paldom/skillskit)

Scaffolded with [skillskit](https://github.com/Paldom/skillskit) — eval-first Agent
Skills tooling. This line is yours to delete; nothing checks for it.
<!-- attribution:end -->
