#!/usr/bin/env python3
"""Generate WebVTT captions for audio/video with a local Whisper model.

Replaces the old caption-crunch.sh / vid2watson.rb / watson2vtt.rb workflow.

    python wsu_caption.py lecture.mp4 https://youtu.be/... --links links.txt

Each input becomes ``<out>/<name>.<lang>.vtt``, a plain-text transcript
``<out>/<name>.<lang>.txt`` and ``<out>/<name>.words.json`` (word-level
timestamps). Passing a ``.words.json`` back in rebuilds the VTT with
the current cue settings without re-running the model.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
import textwrap
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger("wsu_caption")

MEDIA_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".mpg", ".mpeg", ".wmv",
    ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac", ".wma",
}
WORDS_SUFFIX = ".words.json"
CLAUSE_END = ",;:"
SENTENCE_END = ".?!"


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class CueRules:
    max_chars_per_line: int = 42
    max_lines: int = 2
    max_duration: float = 6.0
    min_duration: float = 1.0
    max_pause: float = 1.0  # silence longer than this always starts a new cue
    min_gap: float = 0.1  # space left before the next cue when extending one


# --------------------------------------------------------------------------
# Cue building (pure functions, no model needed)
# --------------------------------------------------------------------------


def _join(words: list[Word]) -> str:
    return " ".join(w.text for w in words)


OPENERS = "\"“‘([{¿¡"


def tidy_words(words: list[Word]) -> list[Word]:
    """Strip spaces from Whisper's words and drop empty ones.

    Whisper starts each new word with a space. A word without one that starts
    with punctuation, such as ``,000`` after `` 50`` or ``-hand`` after
    `` left``, continues the word before it, so the two are merged rather than
    written as ``50 ,000``.
    """
    out: list[Word] = []
    for raw in words:
        text = raw.text.strip()
        if not text:
            continue
        continues = (
            out
            and not raw.text[0].isspace()
            and not text[0].isalnum()
            and text[0] not in OPENERS
        )
        if continues:
            prev = out[-1]
            out[-1] = Word(prev.text + text, prev.start, max(prev.end, raw.end))
        else:
            out.append(Word(text, raw.start, raw.end))
    return out


def _clause_split(words: list[Word]) -> int:
    """Index to split an over-full cue at: after the last clause punctuation in
    its second half, otherwise after the last word."""
    for i in range(len(words) - 1, len(words) // 2 - 1, -1):
        if words[i].text[-1] in CLAUSE_END + SENTENCE_END:
            return i + 1
    return len(words)


def build_cues(words: list[Word], rules: CueRules = CueRules()) -> list[Cue]:
    """Group timed words into caption cues that respect ``rules``."""
    max_chars = rules.max_chars_per_line * rules.max_lines
    groups: list[list[Word]] = []
    current: list[Word] = []

    for word in tidy_words(words):
        if current:
            prev = current[-1]
            pause = word.start - prev.end > rules.max_pause
            sentence_done = (
                prev.text[-1] in SENTENCE_END
                and prev.end - current[0].start >= rules.min_duration
            )
            too_long = (
                word.end - current[0].start > rules.max_duration
                or len(_join(current)) + 1 + len(word.text) > max_chars
            )
            if pause or sentence_done:
                groups.append(current)
                current = []
            elif too_long:
                cut = _clause_split(current)
                groups.append(current[:cut])
                current = current[cut:]
        current.append(word)
    if current:
        groups.append(current)

    cues = [
        Cue(g[0].start, g[-1].end, wrap_lines(_join(g), rules)) for g in groups
    ]
    _fix_timing(cues, rules)
    return cues


def _fix_timing(cues: list[Cue], rules: CueRules) -> None:
    """Remove overlaps and stretch short cues into the following silence."""
    for i, cue in enumerate(cues):
        limit = cues[i + 1].start - rules.min_gap if i + 1 < len(cues) else math.inf
        if cue.end - cue.start < rules.min_duration:
            cue.end = cue.start + rules.min_duration
        cue.end = min(cue.end, limit)
        if cue.end <= cue.start:  # next cue starts almost immediately
            cue.end = cue.start + 0.01


def wrap_lines(text: str, rules: CueRules) -> str:
    """Break cue text into at most ``max_lines`` lines of similar length."""
    limit = rules.max_chars_per_line
    if len(text) <= limit or rules.max_lines == 1:
        return text
    needed = min(rules.max_lines, math.ceil(len(text) / limit))
    for width in range(math.ceil(len(text) / needed), limit + 1):
        lines = textwrap.wrap(text, width, break_long_words=False)
        if len(lines) <= rules.max_lines:
            return "\n".join(lines)
    return "\n".join(textwrap.wrap(text, limit, break_long_words=False))


def vtt_timestamp(seconds: float) -> str:
    ms = round(max(seconds, 0) * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def render_vtt(cues: list[Cue]) -> str:
    blocks = ["WEBVTT"]
    for cue in cues:
        blocks.append(
            f"{vtt_timestamp(cue.start)} --> {vtt_timestamp(cue.end)}\n{cue.text}"
        )
    return "\n\n".join(blocks) + "\n"


def render_transcript(
    words: list[Word],
    paragraph_pause: float = 2.0,
    long_pause: float = 5.0,
    max_paragraph: float = 60.0,
) -> str:
    """Plain-text transcript: paragraphs, each starting with ``[hh:mm:ss]``.

    A paragraph ends at a sentence end followed by a pause of at least
    ``paragraph_pause`` seconds, at a sentence end once it has run
    ``max_paragraph`` seconds, or at any pause of ``long_pause`` seconds.
    """
    paragraphs: list[list[Word]] = []
    current: list[Word] = []
    for word in tidy_words(words):
        if current:
            prev = current[-1]
            pause = word.start - prev.end
            sentence_end = prev.text[-1] in SENTENCE_END
            if (
                pause >= long_pause
                or (sentence_end and pause >= paragraph_pause)
                or (sentence_end and prev.end - current[0].start >= max_paragraph)
            ):
                paragraphs.append(current)
                current = []
        current.append(word)
    if current:
        paragraphs.append(current)
    blocks = [f"[{vtt_timestamp(p[0].start)[:8]}] {_join(p)}" for p in paragraphs]
    return "\n\n".join(blocks) + "\n" if blocks else ""


# --------------------------------------------------------------------------
# Words JSON (lets cue settings be re-applied without re-transcribing)
# --------------------------------------------------------------------------


def save_words(
    path: Path, words: list[Word], language: str, source: str, vocab: list[str] | None = None
) -> None:
    payload: dict = {"source": source, "language": language}
    if vocab:
        payload["vocab"] = vocab  # terms Whisper was primed with, for the record
    payload["words"] = [asdict(w) for w in words]
    path.write_text(json.dumps(payload, indent=1), encoding="utf-8")


def load_words(path: Path) -> tuple[list[Word], str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Word(**w) for w in data["words"]], data["language"]


# --------------------------------------------------------------------------
# Download and transcription
# --------------------------------------------------------------------------


def download(
    urls: list[str], dest: Path, video: bool, skip_existing: bool = True
) -> tuple[list[Path], list[str]]:
    """Fetch each URL (or playlist) with yt-dlp. Returns (files, failed_urls).

    With ``skip_existing``, videos that already have captions in ``dest`` are
    not downloaded again; their expected path is still returned so the caller
    can count them as skipped.
    """
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    opts = {
        "format": "bv*+ba/b" if video else "ba/b",
        "outtmpl": str(dest / "%(title).120B [%(id)s].%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    files: list[Path] = []
    failed: list[str] = []
    with YoutubeDL(opts) as ydl:
        if skip_existing:

            def already_captioned(info: dict, *, incomplete: bool = False) -> str | None:
                if incomplete or not info.get("id"):
                    return None
                stem = Path(ydl.prepare_filename(info)).stem
                if existing_captions(dest, stem):
                    return f"already captioned: {stem}"
                return None

            ydl.params["match_filter"] = already_captioned
        for url in urls:
            log.info("Downloading %s", url)
            try:
                info = ydl.extract_info(url, download=True)
            except DownloadError as exc:
                log.error("Download failed for %s: %s", url, exc)
                failed.append(url)
                continue
            for entry in info.get("entries") or [info]:
                if not entry:
                    continue
                done = entry.get("requested_downloads") or [{}]
                files.append(Path(done[0].get("filepath") or ydl.prepare_filename(entry)))
    return files, failed


def load_model(name: str, threads: int):
    from faster_whisper import WhisperModel

    log.info("Loading Whisper model %s", name)
    return WhisperModel(name, device="auto", compute_type="auto", cpu_threads=threads)


def read_vocab(path: Path) -> list[str]:
    """Terms from a vocabulary file: one per line, ``#`` starts a comment line,
    blank lines and repeats ignored."""
    terms: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        term = line.strip()
        if term and not term.startswith("#") and term not in terms:
            terms.append(term)
    return terms


def vocab_prompt(terms: list[str]) -> str | None:
    return ", ".join(terms) or None


def check_vocab_length(model, hotwords: str) -> None:
    """Warn when the vocabulary is longer than Whisper will use. faster-whisper
    keeps only the first ``max_length // 2 - 1`` tokens of it."""
    tokenizer = getattr(model, "hf_tokenizer", None)
    if tokenizer is None:
        return
    used = getattr(model, "max_length", 448) // 2 - 1
    count = len(tokenizer.encode(" " + hotwords).ids)
    if count > used:
        log.warning(
            "Vocabulary is %d tokens; Whisper only uses the first %d, so terms near "
            "the end of the file are ignored. Keep the list to the terms that matter most.",
            count, used,
        )


def transcribe(
    model, media: Path, language: str | None, hotwords: str | None = None
) -> tuple[list[Word], str]:
    # The vocabulary goes in as hotwords, not initial_prompt: with
    # condition_on_previous_text=False, faster-whisper drops initial_prompt
    # after the first 30 s window, but adds hotwords to every window.
    segments, info = model.transcribe(
        str(media),
        language=language,
        word_timestamps=True,
        vad_filter=True,
        condition_on_previous_text=False,  # avoids runaway repetition on long files
        hotwords=hotwords,
    )
    words = [
        Word(w.word, w.start, w.end)
        for seg in segments  # generator: decoding happens here
        for w in (seg.words or [])
    ]
    return words, info.language


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def stem_of(path: Path) -> str:
    name = path.name
    return name[: -len(WORDS_SUFFIX)] if name.endswith(WORDS_SUFFIX) else path.stem


def gather_inputs(
    items: list[str], links_file: Path | None
) -> tuple[list[str], list[tuple[Path, Path]]]:
    """Split inputs into URLs and local files (directories are scanned).

    Each file comes with the subfolder of the output directory its captions
    go in. Files found by scanning a directory keep their place below it, so
    ``interviews/a/intro.mp4`` and ``interviews/b/intro.mp4`` don't collide.
    Files named directly go at the top of the output directory.
    """
    if links_file:
        lines = links_file.read_text(encoding="utf-8").splitlines()
        items = items + [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    urls: list[str] = []
    files: list[tuple[Path, Path]] = []
    for item in items:
        if item.startswith(("http://", "https://")):
            urls.append(item)
            continue
        path = Path(item)
        if path.is_dir():
            files.extend(
                (p, p.parent.relative_to(path))
                for p in sorted(path.rglob("*"))
                if p.suffix.lower() in MEDIA_EXTS
            )
        elif path.is_file():
            files.append((path, Path(".")))
        else:
            raise SystemExit(f"Not a URL, file, or directory: {item}")
    return urls, files


def plan_outputs(files: list[tuple[Path, Path]], out: Path) -> list[tuple[Path, Path]]:
    """Pair each input with the directory its outputs go in, dropping repeats.

    Media goes in ``out/<subfolder>``. A ``.words.json`` is rebuilt in place,
    next to itself, so mirrored subfolders stay intact. The same file given
    twice (a repeated link, or a folder plus one of its subfolders) is kept
    once, at its first position.
    """
    seen: set[Path] = set()
    jobs: list[tuple[Path, Path]] = []
    for path, subdir in files:
        key = path.resolve()
        if key in seen:
            log.debug("Ignoring repeated input %s", path)
            continue
        seen.add(key)
        dest = path.parent if path.name.endswith(WORDS_SUFFIX) else out / subdir
        jobs.append((path, dest))
    return jobs


def find_collisions(jobs: list[tuple[Path, Path]]) -> dict[Path, list[Path]]:
    """Inputs whose outputs would land on the same name: {output base: inputs}."""
    by_target: dict[Path, list[Path]] = {}
    for path, dest in jobs:
        by_target.setdefault(dest / stem_of(path), []).append(path)
    return {t: paths for t, paths in by_target.items() if len(paths) > 1}


def legacy_captions(out: Path, stem: str, media: Path) -> list[Path]:
    """Captions for ``media`` left at the top of ``out`` by versions before
    folders were mirrored. A bare ``<stem>.en.vtt`` could belong to any input
    with that name, so it only counts if the ``.words.json`` beside it
    records ``media`` as its source."""
    words_path = out / f"{stem}{WORDS_SUFFIX}"
    try:
        source = json.loads(words_path.read_text(encoding="utf-8"))["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if source != str(media) and Path(source).resolve() != media.resolve():
        return []
    return existing_captions(out, stem)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Generate WebVTT captions with a local Whisper model.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("inputs", nargs="*", help="media files, directories, URLs, or .words.json files")
    p.add_argument("--links", type=Path, help="text file with one URL per line (# comments allowed)")
    p.add_argument("-o", "--out", type=Path, default=Path("captions"), help="output directory")
    p.add_argument("--model", default="small.en", help="Whisper model name or local path")
    p.add_argument("--language", default="en", help="spoken language code, or 'auto' to detect")
    p.add_argument("--threads", type=int, default=0, help="CPU threads for the model (0 = all)")
    p.add_argument("--video", action="store_true", help="download full video, not just audio")
    p.add_argument("--overwrite", action="store_true", help="redo inputs that already have captions")
    p.add_argument(
        "--vocab",
        type=Path,
        help="text file of names and terms to expect, one per line; can drop repeated "
        "or filler words, so compare with a run without it",
    )
    p.add_argument("--no-transcript", action="store_true", help="don't write the plain-text .txt transcript")
    g = p.add_argument_group("cue layout")
    g.add_argument("--max-chars", type=int, default=CueRules.max_chars_per_line, help="characters per line")
    g.add_argument("--max-lines", type=int, default=CueRules.max_lines, help="lines per cue")
    g.add_argument("--max-duration", type=float, default=CueRules.max_duration, help="seconds per cue")
    g.add_argument("--min-duration", type=float, default=CueRules.min_duration, help="seconds per cue")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    if not args.inputs and not args.links:
        p.error("give at least one input or --links")
    if args.model.endswith(".en") and args.language != "en":
        p.error(f"{args.model} is English-only; use a multilingual model for --language {args.language}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    rules = CueRules(
        max_chars_per_line=args.max_chars,
        max_lines=args.max_lines,
        max_duration=args.max_duration,
        min_duration=args.min_duration,
    )
    language = None if args.language == "auto" else args.language
    vocab = read_vocab(args.vocab) if args.vocab else []
    hotwords = vocab_prompt(vocab)
    if vocab:
        log.info("Using %d vocabulary terms from %s", len(vocab), args.vocab)
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    urls, files = gather_inputs(args.inputs, args.links)
    failed: list[str] = []
    if urls:
        downloaded, failed = download(urls, out, args.video, skip_existing=not args.overwrite)
        files += [(p, Path(".")) for p in downloaded]

    jobs = plan_outputs(files, out)
    collisions = find_collisions(jobs)
    if collisions:
        for target, paths in collisions.items():
            log.error("These inputs would all write %s.*:", target)
            for p in paths:
                log.error("  %s", p)
        log.error("Rename them, or caption them in separate runs with different -o directories.")
        return 2

    model = None
    done = skipped = 0
    for path, dest in jobs:
        stem = stem_of(path)
        try:
            dest.mkdir(parents=True, exist_ok=True)
            if path.name.endswith(WORDS_SUFFIX):
                words, lang = load_words(path)
            else:
                existing = existing_captions(dest, stem)
                if not existing and dest != out:
                    existing = legacy_captions(out, stem, path)
                if existing and not args.overwrite:
                    log.info("Skipping %s (already captioned: %s)", path.name, existing[0])
                    skipped += 1
                    continue
                if model is None:
                    model = load_model(args.model, args.threads)
                    if hotwords:
                        check_vocab_length(model, hotwords)
                log.info("Transcribing %s", path.name)
                words, lang = transcribe(model, path, language, hotwords)
                save_words(dest / f"{stem}{WORDS_SUFFIX}", words, lang, str(path.resolve()), vocab)
            if not words:
                log.warning("No speech found in %s; no captions written", path.name)
                continue
            vtt = dest / f"{stem}.{lang}.vtt"
            vtt.write_text(render_vtt(build_cues(words, rules)), encoding="utf-8")
            log.info("Wrote %s", vtt)
            if not args.no_transcript:
                txt = dest / f"{stem}.{lang}.txt"
                txt.write_text(render_transcript(words), encoding="utf-8")
                log.info("Wrote %s", txt)
            done += 1
        except Exception:
            log.exception("Failed on %s", path)
            failed.append(str(path))

    log.info("Captioned %d, skipped %d, failed %d", done, skipped, len(failed))
    for item in failed:
        log.info("  failed: %s", item)
    return 1 if failed else 0


def existing_captions(out: Path, stem: str) -> list[Path]:
    """Caption files already made for ``stem``: exactly ``<stem>.<lang>.vtt``.

    Not ``talk.v2.en.vtt`` (another input) or ``talk.en.descriptions.vtt``
    (wsu_describe.py output). Stems can contain glob characters, e.g. yt-dlp's
    ``[video-id]``, so match names rather than globbing.
    """
    pattern = re.compile(re.escape(stem) + r"\.[a-z]{2,3}(?:-[A-Za-z0-9]+)?\.vtt")
    return sorted(p for p in out.glob("*.vtt") if pattern.fullmatch(p.name))


if __name__ == "__main__":
    sys.exit(main())
