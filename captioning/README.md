# Captioning

`wsu_caption.py` makes WebVTT (`.vtt`) caption files for audio and video. It
uses a local [Whisper](https://github.com/SYSTRAN/faster-whisper) speech-to-text
model, so there is no cloud account, API key, upload size limit, or per-minute
cost. Links are downloaded with [yt-dlp](https://github.com/yt-dlp/yt-dlp).

It replaces the older IBM Watson workflow (`caption-crunch.sh`,
`vid2watson.rb`, `watson2vtt.rb`), which is still in the git history.

## Setup

Requires Python 3.10+. No separate ffmpeg install is needed.

```bash
python3 -m venv .venv
.venv/bin/pip install -r captioning/requirements.txt
```

The first run downloads the chosen Whisper model (`small.en` is about 500 MB)
into the Hugging Face cache, `~/.cache/huggingface`.

## Usage

```bash
# Local files or whole directories
.venv/bin/python captioning/wsu_caption.py lecture.mp4 interviews/

# Links, given directly or one per line in a text file (# starts a comment)
.venv/bin/python captioning/wsu_caption.py https://youtu.be/XXXX --links links.txt
```

Each input produces these files in the output directory (`./captions` unless
you pass `-o DIR`):

| File | What it is |
| --- | --- |
| `<name>.en.vtt` | The captions. The language code comes from `--language`. |
| `<name>.en.txt` | A plain-text transcript in paragraphs, each starting with its time, e.g. `[00:01:23]`. Turn it off with `--no-transcript`. |
| `<name>.words.json` | Every word with its start and end time. Keep it to rebuild captions later. |
| `<name>.<ext>` | The downloaded media, for link inputs only. Audio only unless you pass `--video`. |

To preview, put the `.vtt` next to the video with the same base name and open
the video in VLC.

**Folders are mirrored.** When you pass a directory, its subfolders are
recreated in the output directory, so `interviews/a/intro.mp4` gets
`captions/a/intro.en.vtt` and `interviews/b/intro.mp4` gets
`captions/b/intro.en.vtt`. Files and links you name directly go at the top of
the output directory. An input given twice is captioned once. If two different
inputs would still write the same file, the script lists them and stops before
doing any work.

Earlier versions put everything at the top of the output directory. Those
captions are still recognized, so a rerun won't transcribe them again: a
`captions/intro.en.vtt` counts as done for `interviews/a/intro.mp4` when
`captions/intro.words.json` names that file as its source. New captions go in
the subfolders.

**Rerunning is safe.** Inputs that already have a `.vtt` in the output directory
are skipped, so an interrupted batch can be restarted. Links that are already
captioned are not downloaded again. Use `--overwrite` to redo them.

**Transcripts.** Recordings with no video, such as oral histories, need a
transcript rather than captions to meet WCAG 2.1 (success criterion 1.2.1). The `.txt` is also
easier to read and search than the `.vtt`. A new paragraph starts after a
sentence ends and the speaker pauses for 2 seconds, after any pause of 5
seconds, or at the next sentence end once a paragraph runs a minute. Like the
captions, it needs human review before it is published.

**Names and specialist terms.** Whisper often misspells names, places and
jargon. List the ones a recording is likely to contain in a text file, one per
line (`#` starts a comment line), and pass it with `--vocab`:

```text
# vocab.txt
Terrell Library
Manuscripts, Archives, and Special Collections
Palouse
Nez Perce
```

```bash
.venv/bin/python captioning/wsu_caption.py interviews/ --vocab vocab.txt
```

The terms are given to Whisper as hints for every 30-second window. Keep the
list short and specific to the recordings: Whisper only uses about the first
220 tokens (roughly 100–150 words), and the script warns when the list is
longer. A long or off-topic list can make Whisper hear the terms where they
weren't said, so check the output.

Any vocabulary, even a list of terms that never come up, also makes Whisper
write a tidier version of what was said. In a test on a 70-second library
instruction clip, a six-term list cut the captions from 224 words to 205: it
dropped repeated phrases ("we're getting … we are getting …"), fillers such as
"okay?" and "And probably", and added some odd capitals ("Word Bank"). Captions
should be verbatim, so use `--vocab` only for recordings where names matter,
and compare a sample against a run without it before captioning a batch.

The terms used are recorded in the `.words.json`. The vocabulary only applies when audio is transcribed, so it has
no effect when rebuilding from `.words.json` files.

**Changing the caption layout without re-transcribing.** Pass the
`.words.json` files back in with new layout options. Each `.vtt` (and `.txt`)
is rewritten next to its `.words.json`, wherever that is. This also makes
transcripts for recordings captioned before transcripts were added. This takes
seconds:

```bash
.venv/bin/python captioning/wsu_caption.py captions/*.words.json --max-chars 32

# Including subfolders
find captions -name '*.words.json' -exec .venv/bin/python captioning/wsu_caption.py --max-chars 32 {} +
```

## Options

| Option | Default | Notes |
| --- | --- | --- |
| `--model` | `small.en` | Accuracy vs speed: `base.en` < `small.en` < `medium.en` < `distil-large-v3` / `large-v3`. Names ending in `.en` are English only. |
| `--language` | `en` | Use `auto` to detect the language, or a code such as `es`. Either needs a multilingual model, e.g. `--model small`. |
| `--max-chars` | 42 | Characters per caption line. |
| `--max-lines` | 2 | Lines per caption. |
| `--max-duration` | 6 | Longest a caption stays on screen, in seconds. |
| `--min-duration` | 1 | Shortest a caption stays on screen. Short captions extend into the silence after them. |
| `--threads` | all cores | CPU threads for the model. |
| `--video` | off | Download full video rather than audio only. |
| `--vocab` | none | Text file of names and terms to expect, one per line. Can drop repeated or filler words; see above. |
| `--no-transcript` | off | Don't write the `.txt` transcript. |

A new caption also starts after a sentence ends or after a pause longer than
one second. When a caption gets too long, the script splits it at a comma or
other clause break when there is one.

## Performance

It runs on the CPU by default and uses an NVIDIA GPU automatically if one is
available. On a 4-core laptop, `small.en` runs at about real time: an hour of
audio takes roughly an hour. Use `base.en` for quick drafts, and a larger model
for captions that will be published without heavy editing.

Machine captions still need human review before they are used for
accessibility compliance, especially for names, technical terms, and
recordings with more than one speaker.

## Tests

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest captioning/tests
```

## Audio description (prototype)

> **Status: untested against the Claude API.** The request to Claude has
> never been run. The SDK call, the structured output and the server-side
> fallback settings are written from the documentation but haven't been
> checked against a live response, and the prompt hasn't been judged on real
> output. What has been tested:
> - The unit tests (`captioning/tests/test_wsu_describe.py`), including how
>   answers, refusals and answers cut off at `max_tokens` are handled.
> - The request built by the installed `anthropic` SDK (2.16), sent to a local
>   mock server, so the parameters are accepted by the SDK.
> - A `--dry-run` on a short synthetic slide video. Scene detection, keyframes
>   and fitting to speech pauses worked as expected.
>
> Start with a short clip and review the results before using it on
> collections.

`wsu_describe.py` drafts an audio description track: short narration of what
is on screen, timed to fit pauses in the speech. It uses Claude on keyframes,
so **this step sends still frames and the transcript to Anthropic's API**.
Check that a recording can go to a cloud service before running it.

```bash
export ANTHROPIC_API_KEY=...        # or run `ant auth login` once
.venv/bin/python captioning/wsu_describe.py lecture.mp4 --dry-run   # free: scenes, frames, cost estimate
.venv/bin/python captioning/wsu_describe.py lecture.mp4
```

How it works:

1. It splits the video into scenes wherever the picture changes, and takes a
   fresh look at least every 30 s (`--max-scene`).
2. It saves one keyframe per scene to `<name>.frames/`.
3. It finds pauses in speech using `<name>.words.json`. If that file doesn't
   exist yet, it runs Whisper first. It looks only at the top of `-o`, so for a
   video captioned from a folder, point `-o` at its mirrored subfolder (for
   example `-o captions/a`).
4. It sends the frames to Claude in batches of 20, each with the nearby speech
   and a word limit sized to its pause. Claude writes a description, or skips
   scenes that add nothing new.

Outputs:

| File | What it is |
| --- | --- |
| `<name>.<lang>.descriptions.vtt` | WebVTT descriptions track. |
| `<name>.descriptions.json` | Every scene with its frame, pause, word limit, text and a status. |

Scene statuses in the JSON:

| Status | Meaning |
| --- | --- |
| `fits` | The description fits in its pause. |
| `over_time` | Claude went over the word limit, so the narration overlaps speech. |
| `no_pause` | There's no gap in speech; this scene needs extended description, which means pausing the video. |
| `skipped` | Claude judged that nothing new is on screen. |
| `failed` | The API call failed or Claude declined. |

Rough cost with the default model (`claude-opus-5-5`): about 850 input tokens
per scene, so an hour-long lecture with about 150 scenes is roughly a dollar.
`--dry-run` prints the estimate for a specific file.

The output is a first draft for a describer to review against the keyframes in
the JSON. It is not a finished, compliant track. Many web players won't read a
VTT descriptions track aloud on their own; Able Player is one that will.
