import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wsu_caption import (  # noqa: E402
    CueRules,
    Word,
    build_cues,
    download,
    gather_inputs,
    existing_captions,
    find_collisions,
    legacy_captions,
    load_words,
    main,
    parse_args,
    plan_outputs,
    render_vtt,
    save_words,
    stem_of,
    vtt_timestamp,
    wrap_lines,
)


def timed(text: str, start: float = 0.0, step: float = 0.3) -> list[Word]:
    """Words spaced evenly, Whisper-style with leading spaces."""
    return [
        Word(f" {w}", start + i * step, start + i * step + step * 0.8)
        for i, w in enumerate(text.split())
    ]


def test_timestamp_format():
    assert vtt_timestamp(0) == "00:00:00.000"
    assert vtt_timestamp(3725.4567) == "01:02:05.457"
    assert vtt_timestamp(-1) == "00:00:00.000"


def test_short_speech_is_one_cue_and_strips_spaces():
    cues = build_cues(timed("hello there everyone"))
    assert [c.text for c in cues] == ["hello there everyone"]


def test_breaks_after_sentence():
    cues = build_cues(timed("This is the first sentence. And here is a second one."))
    assert [c.text for c in cues] == ["This is the first sentence.", "And here is a second one."]


def test_tiny_sentence_is_not_split_off():
    cues = build_cues(timed("Yes. That is right."))
    assert len(cues) == 1


def test_long_pause_starts_new_cue():
    words = timed("before the pause") + timed("after it", start=10)
    assert [c.text for c in build_cues(words)] == ["before the pause", "after it"]


def test_respects_char_and_line_limits():
    rules = CueRules(max_chars_per_line=20, max_lines=2, max_duration=100)
    text = " ".join(["word"] * 40)
    for cue in build_cues(timed(text), rules):
        lines = cue.text.split("\n")
        assert len(lines) <= 2
        assert all(len(line) <= 20 for line in lines)


def test_respects_max_duration():
    rules = CueRules(max_duration=3, max_chars_per_line=200)
    cues = build_cues(timed(" ".join(["w"] * 50)), rules)
    assert len(cues) > 1
    assert all(c.end - c.start <= 3 + 1e-9 for c in cues)


def test_prefers_clause_boundary_when_full():
    rules = CueRules(max_chars_per_line=30, max_lines=1, max_duration=100)
    text = "we went to the store, and then we bought apples"
    cues = build_cues(timed(text), rules)
    assert cues[0].text == "we went to the store,"


def test_short_cue_extended_but_not_into_next():
    words = [Word("Hi.", 0.0, 0.2), Word("Next", 0.6, 0.9)]
    rules = CueRules(min_duration=1.0, max_pause=0.1)
    first, second = build_cues(words, rules)
    assert first.end == pytest.approx(0.5)  # next start minus min_gap
    assert second.end == pytest.approx(1.6)  # nothing follows, full min_duration


def test_overlapping_whisper_timestamps_are_clamped():
    words = [Word("One.", 0.0, 2.0), Word("Two.", 1.5, 3.0)]
    first, second = build_cues(words, CueRules(min_duration=0.5))
    assert first.end <= second.start
    assert first.end > first.start


def test_wrap_balances_lines():
    rules = CueRules(max_chars_per_line=42, max_lines=2)
    text = "the quick brown fox jumps over the lazy dog and keeps running"
    a, b = wrap_lines(text, rules).split("\n")
    assert abs(len(a) - len(b)) <= 8


def test_render_vtt():
    out = render_vtt(build_cues(timed("hello world")))
    assert out.startswith("WEBVTT\n\n00:00:00.000 --> ")
    assert out.endswith("hello world\n")


def test_words_roundtrip(tmp_path):
    path = tmp_path / "talk.words.json"
    words = timed("a b c")
    save_words(path, words, "en", "talk.mp4")
    assert load_words(path) == (words, "en")
    assert stem_of(path) == "talk"
    assert stem_of(tmp_path / "talk.v2.mp4") == "talk.v2"


def test_gather_inputs(tmp_path):
    (tmp_path / "a.mp4").touch()
    (tmp_path / "notes.txt").touch()
    links = tmp_path / "links.txt"
    links.write_text("# comment\nhttps://example.org/v\n\n")
    urls, files = gather_inputs([str(tmp_path)], links)
    assert urls == ["https://example.org/v"]
    assert files == [(tmp_path / "a.mp4", Path("."))]
    with pytest.raises(SystemExit):
        gather_inputs(["missing.mp4"], None)


def test_gather_inputs_mirrors_subfolders(tmp_path):
    for sub in ("a", "b"):
        (tmp_path / "in" / sub).mkdir(parents=True)
        (tmp_path / "in" / sub / "intro.mp4").touch()
    single = tmp_path / "solo.mp3"
    single.touch()
    _, files = gather_inputs([str(tmp_path / "in"), str(single)], None)
    assert files == [
        (tmp_path / "in" / "a" / "intro.mp4", Path("a")),
        (tmp_path / "in" / "b" / "intro.mp4", Path("b")),
        (single, Path(".")),
    ]
    assert find_collisions(files) == {}


def test_find_collisions_reports_same_output_name(tmp_path):
    files = [
        (tmp_path / "x" / "intro.mp4", Path(".")),
        (tmp_path / "y" / "intro.mov", Path(".")),
        (tmp_path / "intro.words.json", Path(".")),
        (tmp_path / "other.mp4", Path(".")),
    ]
    assert find_collisions(files) == {Path("intro"): [p for p, _ in files[:3]]}


def test_main_refuses_colliding_inputs(tmp_path):
    for sub in ("x", "y"):
        (tmp_path / sub).mkdir()
        (tmp_path / sub / "intro.mp4").touch()
    out = tmp_path / "out"
    args = [str(tmp_path / "x" / "intro.mp4"), str(tmp_path / "y" / "intro.mp4"), "-o", str(out)]
    assert main(args) == 2  # fails before loading a model
    assert not list(out.iterdir())


def test_main_skips_captioned_inputs_in_subfolders(tmp_path):
    (tmp_path / "in" / "a").mkdir(parents=True)
    (tmp_path / "in" / "a" / "intro.mp4").touch()
    out = tmp_path / "out"
    (out / "a").mkdir(parents=True)
    (out / "a" / "intro.en.vtt").touch()
    assert main([str(tmp_path / "in"), "-o", str(out)]) == 0  # skipped, no model needed


def test_existing_captions_handles_ytdlp_ids(tmp_path):
    stem = "Lecture [abc123]"
    (tmp_path / f"{stem}.en.vtt").touch()
    assert existing_captions(tmp_path, stem) == [tmp_path / f"{stem}.en.vtt"]


def test_existing_captions_ignores_other_inputs_and_descriptions(tmp_path):
    (tmp_path / "talk.v2.en.vtt").touch()  # captions for talk.v2.mp4
    (tmp_path / "talk.en.descriptions.vtt").touch()  # wsu_describe.py output
    assert existing_captions(tmp_path, "talk") == []
    (tmp_path / "talk.es.vtt").touch()
    assert existing_captions(tmp_path, "talk") == [tmp_path / "talk.es.vtt"]


def test_english_model_rejects_other_language():
    with pytest.raises(SystemExit):
        parse_args(["x.mp4", "--language", "es"])
    assert parse_args(["x.mp4", "--model", "small", "--language", "auto"]).language == "auto"


def test_download_skips_links_that_are_already_captioned(tmp_path, monkeypatch):
    """The yt-dlp match_filter rejects videos whose captions exist, before download."""
    import types

    (tmp_path / "Done talk [aaa].en.vtt").touch()
    seen: dict[str, object] = {}

    class FakeYDL:
        def __init__(self, params):
            self.params = dict(params)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def prepare_filename(self, info):
            return str(tmp_path / f"{info['title']} [{info['id']}].m4a")

        def extract_info(self, url, download):
            info = {"id": url[-3:], "title": "Done talk" if url.endswith("aaa") else "New talk"}
            seen[url] = self.params["match_filter"](info, incomplete=False)
            return info

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    fake_utils = types.ModuleType("yt_dlp.utils")
    fake_utils.DownloadError = Exception
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    monkeypatch.setitem(sys.modules, "yt_dlp.utils", fake_utils)

    files, failed = download(["https://x/aaa", "https://x/bbb"], tmp_path, video=False)
    assert seen["https://x/aaa"] and "already captioned" in seen["https://x/aaa"]
    assert seen["https://x/bbb"] is None
    assert [f.name for f in files] == ["Done talk [aaa].m4a", "New talk [bbb].m4a"]
    assert failed == []


def test_plan_outputs_rebuilds_words_in_place_and_drops_repeats(tmp_path):
    media = tmp_path / "in" / "a" / "intro.mp4"
    words = tmp_path / "captions" / "a" / "intro.words.json"
    out = tmp_path / "captions"
    files = [
        (media, Path("a")),
        (media, Path(".")),  # same file again, e.g. folder plus subfolder
        (words, Path(".")),
    ]
    assert plan_outputs(files, out) == [(media, out / "a"), (words, words.parent)]


def test_rebuild_from_words_writes_next_to_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    words = tmp_path / "captions" / "a" / "intro.words.json"
    words.parent.mkdir(parents=True)
    save_words(words, timed("hello there."), "en", "in/a/intro.mp4")
    assert main([str(words)]) == 0
    assert (words.parent / "intro.en.vtt").exists()
    assert not (tmp_path / "captions" / "intro.en.vtt").exists()


def test_repeated_input_is_not_a_collision(tmp_path):
    media = tmp_path / "intro.mp4"
    media.touch()
    out = tmp_path / "out"
    out.mkdir()
    (out / "intro.en.vtt").touch()  # already done, so no model is needed
    assert main([str(media), str(media), "-o", str(out)]) == 0


def test_captions_at_old_flat_location_count_only_for_their_source(tmp_path):
    (tmp_path / "in" / "a").mkdir(parents=True)
    (tmp_path / "in" / "b").mkdir(parents=True)
    a = tmp_path / "in" / "a" / "intro.mp4"
    b = tmp_path / "in" / "b" / "intro.mp4"
    a.touch()
    b.touch()
    out = tmp_path / "out"
    out.mkdir()
    (out / "intro.en.vtt").touch()
    save_words(out / "intro.words.json", timed("hi"), "en", str(a))
    assert legacy_captions(out, "intro", a) == [out / "intro.en.vtt"]
    assert legacy_captions(out, "intro", b) == []
    assert legacy_captions(out, "other", a) == []  # no words file
    # End to end: scanning the folder skips a, whose captions are at the old spot.
    b.unlink()
    assert main([str(tmp_path / "in"), "-o", str(out)]) == 0
