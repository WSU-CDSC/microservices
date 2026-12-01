#!/usr/bin/env python3
"""Draft audio description for video, using Claude on scene keyframes.

    python wsu_describe.py lecture.mp4 [-o captions] [--dry-run]

Steps:
  1. Sample the video and cut it into scenes where the picture changes.
  2. Save one keyframe per scene (``<out>/<name>.frames/``).
  3. Find pauses in speech from ``<out>/<name>.words.json`` (made by
     wsu_caption.py; transcribed here with Whisper if missing).
  4. Send keyframes, with the speech around them and a word limit sized to
     the nearest pause, to Claude, which returns one short description per
     scene (or says nothing new is on screen).
  5. Write ``<name>.<lang>.descriptions.vtt`` (a WebVTT descriptions track)
     and ``<name>.descriptions.json`` (everything, for human review).

The output is a first draft for a describer to edit, not a finished track.
Needs ANTHROPIC_API_KEY (or an `ant auth login` profile) unless --dry-run.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from wsu_caption import (
    WORDS_SUFFIX,
    Cue,
    Word,
    load_model,
    load_words,
    render_vtt,
    save_words,
    stem_of,
    transcribe,
    vtt_timestamp,
)

log = logging.getLogger("wsu_describe")

DEFAULT_MODEL = "claude-opus-5-5"
FRAME_WIDTH = 1024  # keyframe width sent to Claude; ~800 input tokens per frame at 16:9


@dataclass
class Scene:
    index: int
    start: float
    end: float
    keyframe_time: float
    keyframe: str = ""  # path to the saved JPEG
    slot: tuple[float, float] | None = None  # pause in speech to narrate in
    word_limit: int = 0
    speech: str = ""
    describe: bool | None = None
    text: str = ""
    status: str = "pending"
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Planning (pure functions)
# --------------------------------------------------------------------------


def detect_scenes(
    samples: list[tuple[float, float]],
    duration: float,
    threshold: float,
    min_len: float,
    max_len: float,
) -> list[tuple[float, float]]:
    """Cut points from (time, difference-from-previous-sample) pairs.

    A new scene starts when the picture changes by at least ``threshold``
    (mean absolute grey-level change, 0-255) and the current scene is at
    least ``min_len`` long, or when the current scene reaches ``max_len``,
    so long static shots still get looked at now and then.
    """
    scenes: list[tuple[float, float]] = []
    start = 0.0
    for t, diff in samples:
        long_enough = t - start >= min_len
        if (diff >= threshold and long_enough) or t - start >= max_len:
            scenes.append((start, t))
            start = t
    if duration - start > 0.05 or not scenes:
        scenes.append((start, max(duration, start)))
    return scenes


def keyframe_time(start: float, end: float) -> float:
    """A moment just after the cut, clear of any transition."""
    return min(start + 1.0, (start + end) / 2)


def speech_gaps(words: list[Word], duration: float, min_gap: float) -> list[tuple[float, float]]:
    """Pauses in speech at least ``min_gap`` seconds long."""
    gaps: list[tuple[float, float]] = []
    spoken_until = 0.0
    for w in sorted(words, key=lambda w: w.start):
        if w.start - spoken_until >= min_gap:
            gaps.append((spoken_until, w.start))
        spoken_until = max(spoken_until, w.end)
    if duration - spoken_until >= min_gap:
        gaps.append((spoken_until, duration))
    return gaps


def choose_slot(
    start: float,
    end: float,
    gaps: list[tuple[float, float]],
    lead_in: float = 1.0,
    comfortable: float = 2.5,
) -> tuple[float, float] | None:
    """Pick the pause to narrate a scene in: the first one in the scene (or
    starting up to ``lead_in`` s before it) that is ``comfortable`` seconds
    long, otherwise the longest one available."""
    window_start, best = start - lead_in, None
    for g_start, g_end in gaps:
        s, e = max(g_start, window_start), min(g_end, end)
        if e - s <= 0:
            continue
        if e - s >= comfortable:
            return (s, e)
        if best is None or e - s > best[1] - best[0]:
            best = (s, e)
    return best


def words_for(seconds: float, wpm: float, cap: int = 30) -> int:
    """Narration words that fit in ``seconds`` (keeping 0.3 s of air)."""
    return max(0, min(cap, math.floor((seconds - 0.3) * wpm / 60)))


def speech_between(words: list[Word], start: float, end: float, pad: float = 2.0) -> str:
    return " ".join(w.text.strip() for w in words if w.end > start - pad and w.start < end + pad)


def plan(
    scene_bounds: list[tuple[float, float]],
    words: list[Word],
    duration: float,
    wpm: float,
    min_gap: float,
) -> list[Scene]:
    gaps = speech_gaps(words, duration, min_gap)
    scenes = []
    for i, (start, end) in enumerate(scene_bounds, 1):
        scene = Scene(i, start, end, keyframe_time(start, end))
        scene.speech = speech_between(words, start, end)
        scene.slot = choose_slot(start, end, gaps)
        if scene.slot:
            scene.word_limit = words_for(scene.slot[1] - scene.slot[0], wpm)
        scenes.append(scene)
    return scenes


def description_cues(scenes: list[Scene], wpm: float) -> list[Cue]:
    """Place each description in its pause; flag ones that won't fit."""
    cues = []
    spoken_until = -math.inf  # end of the previous description
    for s in scenes:
        if not (s.describe and s.text):
            continue
        n_words = len(s.text.split())
        spoken = max(1.0, n_words * 60 / wpm)
        if s.slot and s.slot[1] - s.slot[0] >= 1.0:
            start = max(s.slot[0] + 0.15, spoken_until + 0.3)
            end = start + spoken
            if end > s.slot[1]:
                s.status = "over_time"
                s.notes.append(f"needs {spoken:.1f}s, pause is {s.slot[1] - s.slot[0]:.1f}s")
            else:
                s.status = "fits"
        else:
            start = max(s.start, spoken_until + 0.3)
            end = start + spoken
            s.status = "no_pause"
            s.notes.append("no pause in speech; needs extended description (pause the video)")
        cues.append(Cue(start, end, s.text))
        spoken_until = end
    cues.sort(key=lambda c: c.start)
    return cues


# --------------------------------------------------------------------------
# Video
# --------------------------------------------------------------------------


def sample_video(path: Path, every: float) -> tuple[list[tuple[float, float]], float]:
    """Decode the video, comparing small greyscale thumbnails every ``every``
    seconds. Returns ([(time, diff from previous sample)], duration)."""
    import av
    import numpy as np

    samples: list[tuple[float, float]] = []
    prev = None
    next_t = 0.0
    last_t = 0.0
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        for frame in container.decode(stream):
            if frame.time is None:
                continue
            last_t = frame.time
            if frame.time < next_t:
                continue
            next_t = frame.time + every
            thumb = frame.to_ndarray(format="gray", width=64, height=36).astype(np.int16)
            if prev is not None:
                samples.append((frame.time, float(np.abs(thumb - prev).mean())))
            prev = thumb
        duration = container.duration / av.time_base if container.duration else last_t
    return samples, max(duration, last_t)


def save_keyframes(path: Path, scenes: list[Scene], frames_dir: Path) -> None:
    import av

    frames_dir.mkdir(parents=True, exist_ok=True)
    pending = sorted(scenes, key=lambda s: s.keyframe_time)
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        for frame in container.decode(stream):
            if not pending:
                break
            if frame.time is None or frame.time < pending[0].keyframe_time:
                continue
            height = round(FRAME_WIDTH * frame.height / frame.width / 2) * 2
            image = frame.to_image(width=FRAME_WIDTH, height=height)
            while pending and frame.time >= pending[0].keyframe_time:
                scene = pending.pop(0)
                out = frames_dir / f"scene-{scene.index:04d}.jpg"
                image.save(out, quality=85)
                scene.keyframe = str(out)


# --------------------------------------------------------------------------
# Claude
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You write audio description for video from Washington State University \
Libraries: lectures, events, oral histories and archival footage. Blind and \
low-vision viewers hear your descriptions read aloud in pauses in the \
soundtrack.

You get one still frame per scene, the speech around that scene, and a word \
limit sized to the pause available. For each scene, write a description that:
- covers what matters visually and is not already clear from the audio: who \
or what is on screen, the setting, actions that can be seen in a still, and \
significant on-screen text (titles, name captions, slide headings, signs), \
which you introduce with "Text reads:" or "On screen:".
- is in present tense, plain language and objective. Describe what is \
visible; do not interpret mood or intent beyond what is plainly shown.
- does not name a person unless the name appears on screen or the speech \
clearly establishes who they are. Otherwise describe them (for example "a man \
in a dark suit at a podium").
- does not repeat what the speaker is saying, and does not guess at anything \
you cannot see clearly.
- stays within the word limit. A word limit of 0 means there is no pause: \
describe only if the frame shows something essential, in 12 words or fewer.

Set describe to false when the frame adds nothing a listener needs, for \
example when the same speaker is shown in the same setting as a scene you \
already described. Keep descriptions consistent with the earlier ones you are \
shown: once someone or something has been introduced, refer to it the same \
way and do not re-describe it.\
"""


def _image_block(path: str) -> dict:
    data = base64.standard_b64encode(Path(path).read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}


def build_request_content(title: str, batch: list[Scene], earlier: list[Scene]) -> list[dict]:
    intro = [f'Video: "{title}".']
    if earlier:
        intro.append("Descriptions already written for earlier scenes, for continuity:")
        intro += [f"- {vtt_timestamp(s.start)}: {s.text}" for s in earlier[-12:]]
    content: list[dict] = [{"type": "text", "text": "\n".join(intro)}]
    for s in batch:
        speech = f'"{s.speech}"' if s.speech else "(no speech)"
        content.append({
            "type": "text",
            "text": (
                f"Scene {s.index}, {vtt_timestamp(s.start)} to {vtt_timestamp(s.end)}. "
                f"Word limit: {s.word_limit}. Speech around this scene: {speech}"
            ),
        })
        content.append(_image_block(s.keyframe))
    content.append({"type": "text", "text": "Return one entry for each scene above, in order."})
    return content


# JSON schema for Claude's answer (structured output guarantees it matches,
# unless the response is cut short by a refusal or max_tokens).
DESCRIPTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "descriptions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "scene": {"type": "integer"},
                    "describe": {"type": "boolean"},
                    "text": {"type": "string"},
                },
                "required": ["scene", "describe", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["descriptions"],
    "additionalProperties": False,
}


def parse_descriptions(response) -> tuple[list[dict] | None, str]:
    """(descriptions, "") from a response, or (None, why) when there are none.

    Checks stop_reason before parsing: a refused or truncated response holds
    partial JSON, which would otherwise raise and lose the whole video.
    """
    if response.stop_reason == "refusal":
        category = getattr(response.stop_details, "category", None)
        return None, f"declined (refusal{f', {category}' if category else ''})"
    if response.stop_reason == "max_tokens":
        return None, "answer cut off at max_tokens; try a smaller --batch-size"
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        data = json.loads(text)
        return [d for d in data["descriptions"] if isinstance(d, dict)], ""
    except (ValueError, KeyError, TypeError) as exc:
        return None, f"unreadable answer ({response.stop_reason}): {exc}"


def describe_scenes(
    scenes: list[Scene], title: str, model: str, effort: str, batch_size: int, client=None
) -> dict:
    import anthropic

    client = client or anthropic.Anthropic()
    usage = {"input_tokens": 0, "output_tokens": 0, "requests": 0}
    done: list[Scene] = []

    for i in range(0, len(scenes), batch_size):
        batch = scenes[i : i + batch_size]
        by_index = {s.index: s for s in batch}
        label = f"scenes {batch[0].index}-{batch[-1].index}"
        log.info("Describing %s of %d", label, len(scenes))
        try:
            response = client.beta.messages.create(
                model=model,
                max_tokens=16000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": build_request_content(title, batch, done)}],
                output_config={
                    "effort": effort,
                    "format": {"type": "json_schema", "schema": DESCRIPTIONS_SCHEMA},
                },
                # On a safety decline, the API retries on a fallback model in the same call.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.BadRequestError as exc:
            log.error("Request rejected for %s: %s", label, exc.message)
            _mark_failed(batch, f"request rejected: {exc.message}")
            continue
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
            log.error("API error for %s (after retries): %s", label, exc)
            _mark_failed(batch, f"API error: {exc}")
            continue

        usage["requests"] += 1
        usage["input_tokens"] += response.usage.input_tokens
        usage["output_tokens"] += response.usage.output_tokens
        items, problem = parse_descriptions(response)
        if items is None:
            log.error("No descriptions for %s: %s", label, problem)
            _mark_failed(batch, problem)
            continue

        for item in items:
            scene = by_index.get(item.get("scene"))
            if scene is None:
                continue
            scene.describe = bool(item.get("describe"))
            scene.text = str(item.get("text", "")).strip() if scene.describe else ""
            scene.status = "described" if scene.text else "skipped"
        for scene in batch:
            if scene.status == "pending":
                _mark_failed([scene], "missing from Claude's answer")
            elif scene.status == "described":
                done.append(scene)
    return usage


def _mark_failed(scenes: list[Scene], note: str) -> None:
    for s in scenes:
        s.status = "failed"
        s.notes.append(note)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def get_words(video: Path, out: Path, whisper_model: str) -> tuple[list[Word], str]:
    words_path = out / f"{stem_of(video)}{WORDS_SUFFIX}"
    if words_path.exists():
        log.info("Using speech timings from %s", words_path)
        return load_words(words_path)
    log.info("No %s yet; transcribing with Whisper first", words_path.name)
    words, lang = transcribe(load_model(whisper_model, 0), video, "en" if whisper_model.endswith(".en") else None)
    save_words(words_path, words, lang, str(video))
    return words, lang


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Draft audio description with Claude on scene keyframes.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("videos", nargs="+", type=Path)
    p.add_argument("-o", "--out", type=Path, default=Path("captions"), help="output directory (same as wsu_caption.py)")
    p.add_argument("--dry-run", action="store_true", help="detect scenes, save frames and plan; don't call Claude")
    p.add_argument("--model", default=DEFAULT_MODEL, help="Claude model")
    p.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--batch-size", type=int, default=20, help="scenes (frames) per Claude request")
    p.add_argument("--whisper-model", default="small.en", help="used only if no .words.json exists yet")
    g = p.add_argument_group("scenes and timing")
    g.add_argument("--sample-every", type=float, default=0.5, help="seconds between compared frames")
    g.add_argument("--scene-threshold", type=float, default=12.0, help="picture change (0-255) that starts a scene")
    g.add_argument("--min-scene", type=float, default=2.0, help="shortest scene, seconds")
    g.add_argument("--max-scene", type=float, default=30.0, help="longest scene before a fresh look, seconds")
    g.add_argument("--min-pause", type=float, default=1.0, help="shortest speech pause to narrate in, seconds")
    g.add_argument("--wpm", type=float, default=160, help="narration speed, words per minute")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def process(video: Path, args: argparse.Namespace) -> bool:
    stem = stem_of(video)
    out: Path = args.out
    words, lang = get_words(video, out, args.whisper_model)

    log.info("Finding scenes in %s", video.name)
    samples, duration = sample_video(video, args.sample_every)
    bounds = detect_scenes(samples, duration, args.scene_threshold, args.min_scene, args.max_scene)
    scenes = plan(bounds, words, duration, args.wpm, args.min_pause)
    save_keyframes(video, scenes, out / f"{stem}.frames")
    scenes = [s for s in scenes if s.keyframe]  # a scene in the last instant may have no frame
    no_pause = sum(1 for s in scenes if not s.slot)
    log.info("%d scenes over %s; %d have no usable pause in speech", len(scenes), vtt_timestamp(duration), no_pause)

    usage = None
    if args.dry_run:
        est = len(scenes) * 850 + 1500 * math.ceil(len(scenes) / args.batch_size)
        log.info("Dry run: about %d input tokens across %d request(s) would be sent to %s",
                 est, math.ceil(len(scenes) / args.batch_size), args.model)
    else:
        usage = describe_scenes(scenes, stem, args.model, args.effort, args.batch_size)
        cues = description_cues(scenes, args.wpm)
        vtt = out / f"{stem}.{lang}.descriptions.vtt"
        vtt.write_text(render_vtt(cues), encoding="utf-8")
        log.info("Wrote %s (%d descriptions)", vtt, len(cues))
        log.info("Claude usage: %d requests, %d input / %d output tokens",
                 usage["requests"], usage["input_tokens"], usage["output_tokens"])

    report = {
        "source": str(video),
        "duration": duration,
        "model": None if args.dry_run else args.model,
        "usage": usage,
        "scenes": [asdict(s) for s in scenes],
    }
    report_path = out / f"{stem}.descriptions.json"
    report_path.write_text(json.dumps(report, indent=1), encoding="utf-8")
    counts: dict[str, int] = {}
    for s in scenes:
        counts[s.status] = counts.get(s.status, 0) + 1
    log.info("Wrote %s; scene status: %s", report_path, ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return counts.get("failed", 0) == 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("httpx", "httpx2", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args.out.mkdir(parents=True, exist_ok=True)
    ok = True
    for video in args.videos:
        try:
            ok = process(video, args) and ok
        except Exception:
            log.exception("Failed on %s", video)
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
