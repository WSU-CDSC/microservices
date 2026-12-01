import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wsu_caption import Word  # noqa: E402
from wsu_describe import (  # noqa: E402
    Scene,
    build_request_content,
    choose_slot,
    description_cues,
    describe_scenes,
    detect_scenes,
    keyframe_time,
    plan,
    speech_gaps,
    words_for,
)


def test_detect_scenes_cuts_on_change_and_max_length():
    samples = [(t / 2, 0.0) for t in range(1, 41)]  # 20 s, no change
    samples[9] = (5.0, 50.0)  # big change at 5 s
    assert detect_scenes(samples, 20.0, threshold=12, min_len=2, max_len=8) == [
        (0.0, 5.0), (5.0, 13.0), (13.0, 20.0)
    ]


def test_detect_scenes_ignores_flicker_within_min_length():
    samples = [(0.5, 40.0), (1.0, 40.0), (3.0, 40.0)]
    assert detect_scenes(samples, 4.0, threshold=12, min_len=2, max_len=30) == [(0.0, 3.0), (3.0, 4.0)]


def test_keyframe_time_avoids_transition():
    assert keyframe_time(10, 30) == 11
    assert keyframe_time(10, 11) == 10.5


def test_speech_gaps_include_start_end_and_overlaps():
    words = [Word("a", 2.0, 3.0), Word("b", 2.5, 4.0), Word("c", 4.2, 5.0), Word("d", 8.0, 9.0)]
    assert speech_gaps(words, 12.0, min_gap=1.0) == [(0.0, 2.0), (5.0, 8.0), (9.0, 12.0)]


def test_choose_slot_prefers_first_comfortable_pause():
    gaps = [(1.0, 2.0), (4.0, 8.0), (10.0, 20.0)]
    assert choose_slot(0.0, 15.0, gaps) == (4.0, 8.0)


def test_choose_slot_falls_back_to_longest_and_can_lead_in():
    gaps = [(9.2, 10.4), (12.0, 13.0)]
    assert choose_slot(10.0, 14.0, gaps) == (9.2, 10.4)  # starts 0.8 s before the cut
    assert choose_slot(10.0, 14.0, []) is None


def test_words_for():
    assert words_for(3.3, 160) == 8
    assert words_for(0.2, 160) == 0
    assert words_for(60, 160) == 30


def test_plan_and_cue_placement():
    words = [Word("hello", 0.0, 1.0), Word("again", 6.0, 7.0)]
    scenes = plan([(0.0, 5.0), (5.0, 7.0)], words, 7.0, wpm=160, min_gap=1.0)
    first, second = scenes
    assert first.slot == (1.0, 5.0) and first.word_limit == 9
    assert second.slot == (4.0, 6.0)  # lead-in pause before the cut
    first.describe, first.text = True, "A title slide."
    second.describe, second.text = True, "Text reads: one two three four five six seven eight."
    cues = description_cues(scenes, wpm=160)
    assert cues[0].start == 1.15 and first.status == "fits"
    assert second.status == "over_time"


def test_descriptions_do_not_overlap():
    a = Scene(1, 0, 5, 1, slot=(1.0, 6.0), describe=True, text=" ".join(["w"] * 8))  # 3 s
    b = Scene(2, 5, 9, 6, slot=(4.0, 9.0), describe=True, text="Short.")
    first, second = description_cues([a, b], wpm=160)
    assert second.start >= first.end + 0.3


def test_no_pause_is_flagged():
    scene = Scene(1, 0, 5, 1, describe=True, text="A chart.")
    description_cues([scene], wpm=160)
    assert scene.status == "no_pause"


def test_request_content_interleaves_frames(tmp_path):
    img = tmp_path / "f.jpg"
    img.write_bytes(b"\xff\xd8fake")
    s = Scene(3, 61.0, 70.0, 62.0, keyframe=str(img), word_limit=7, speech="welcome")
    earlier = Scene(1, 0, 5, 1, text="A podium.", describe=True)
    content = build_request_content("talk", [s], [earlier])
    assert "A podium." in content[0]["text"]
    assert "Scene 3, 00:01:01.000" in content[1]["text"] and "Word limit: 7" in content[1]["text"]
    assert content[2]["type"] == "image"


def test_no_pause_description_does_not_overlap_previous():
    a = Scene(1, 0.0, 2.0, 1.0, slot=(0.0, 1.5), describe=True, text="one two three four five six")
    b = Scene(2, 2.0, 4.0, 3.0, slot=None, describe=True, text="seven eight")
    first, second = description_cues([a, b], wpm=160)
    assert second.start >= first.end


# --- Claude responses, with a stand-in client (no network) ----------------


def _response(text, stop_reason="end_turn", category=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category=category) if stop_reason == "refusal" else None,
        usage=SimpleNamespace(input_tokens=100, output_tokens=20),
    )


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


@pytest.fixture
def scenes(tmp_path):
    pytest.importorskip("anthropic")
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"jpeg")
    return [Scene(i, i * 5.0, i * 5.0 + 5, i * 5.0 + 1, keyframe=str(frame)) for i in (1, 2, 3)]


def test_describe_scenes_reads_answer(scenes):
    answer = {"descriptions": [
        {"scene": 1, "describe": True, "text": " A podium. "},
        {"scene": 2, "describe": False, "text": "ignored"},
        {"scene": 99, "describe": True, "text": "not in batch"},
    ]}
    client = FakeClient(_response(json.dumps(answer)))
    usage = describe_scenes(scenes, "t", "claude-opus-5-5", "medium", 20, client=client)
    assert [(s.status, s.text) for s in scenes] == [
        ("described", "A podium."), ("skipped", ""), ("failed", ""),
    ]
    assert usage["requests"] == 1
    request = client.requests[0]
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["fallbacks"] == "default"


@pytest.mark.parametrize("stop_reason, note", [("refusal", "declined"), ("max_tokens", "max_tokens")])
def test_cut_short_batch_fails_without_losing_others(scenes, stop_reason, note):
    good = json.dumps({"descriptions": [{"scene": 3, "describe": True, "text": "A chart."}]})
    client = FakeClient(_response('{"descriptions": [{"sc', stop_reason, "cyber"), _response(good))
    describe_scenes(scenes, "t", "claude-opus-5-5", "medium", 2, client=client)
    assert [s.status for s in scenes] == ["failed", "failed", "described"]
    assert note in scenes[0].notes[0]
    # the second batch still gets the earlier context (none described yet) and runs
    assert len(client.requests) == 2
