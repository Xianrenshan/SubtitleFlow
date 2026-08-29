"""字幕增量打包引擎（subtitle_reconstruction.reconstruct_and_save）。

165 行启发式：倒序找切点（句末标点 > 停顿 > 逗号 > 连词）、CPS 软延伸、
最短/最长时长钳制、重叠回退。Step2 的断句质量全压在这一个函数上，
而它只按 duck-typing 读 result.segments[].words[]，所以完全能离线钉住。

词流构造约定：每个词 2 字符、step 0.2s、词长 0.15s（相邻间隙恒 0.05s，不会误触发停顿规则）。
k 个词的文本长度 = 3k-1，因此 k=29 时 86 字符 > 默认 max_clause_chars=84 才触发切分，
而总时长 5.75s < 默认 max_duration_sec=7.0，保证只有"字数超标"这一个触发源。
"""
import json
from types import SimpleNamespace

import pytest

from backend.pipeline.subtitle_reconstruction import reconstruct_and_save


def mk(segments):
    return SimpleNamespace(
        segments=[
            SimpleNamespace(words=[SimpleNamespace(word=w, start=s, end=e) for w, s, e in seg])
            for seg in segments
        ]
    )


def words_stream(n, step=0.2, dur=0.15):
    return [("ab" if i % 2 else "cd", i * step, i * step + dur) for i in range(n)]


def replace(words, idx, new_word):
    w = list(words)
    w[idx] = (new_word, w[idx][1], w[idx][2])
    return w


def make_pause(words, idx, extra):
    """把 idx 及其后的所有词整体后移 extra 秒，在 idx-1 与 idx 之间制造间隙。"""
    w = list(words)
    for i in range(idx, len(w)):
        w[i] = (w[i][0], w[i][1] + extra, w[i][2] + extra)
    return w


def run_engine(tmp_path, words, config=None, name="clip"):
    srt, txt, wj = reconstruct_and_save(mk([words]), tmp_path, name, config or {})
    return json.loads(wj.read_text(encoding="utf-8")), srt, txt


# ========== 切分优先级 ==========
def test_clause_ending_beats_a_later_pause(tmp_path):
    """句末标点优先于更靠后的长停顿——即 readme 宣传的"标点>停顿>连词"。"""
    words = make_pause(replace(words_stream(29), 10, "end."), 21, 0.5)
    words = replace(words, 5, "x,")

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries) >= 2
    assert entries[0]["text"].endswith("end."), entries[0]["text"]
    assert len(entries[0]["words"]) == 11, "切点应落在句末标点所在词之后，而不是 0.5s 停顿处"


def test_pause_beats_comma_and_conjunction(tmp_path):
    words = make_pause(replace(words_stream(29), 21, "pause"), 21, 0.5)
    words = replace(words, 5, "x,")

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries[0]["words"]) == 21, "无句末标点时应退到 ≥0.3s 停顿处切分"


def test_comma_beats_conjunction(tmp_path):
    words = replace(words_stream(29), 3, "and")
    words = replace(words, 5, "x,")

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries[0]["words"]) == 6, "无句末标点也无停顿时，应在逗号后切"


def test_conjunction_is_the_last_resort(tmp_path):
    words = replace(words_stream(29), 3, "and")

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries[0]["words"]) == 3, "只剩连词线索时在连词前切，连词本身留给下一条"


def test_no_cue_splits_at_largest_gap(tmp_path):
    """全部线索都没有时，兜底应在最大间隙处硬切。0.25s 间隙不算"停顿"但算最大间隙。"""
    words = make_pause(words_stream(29), 19, 0.20)

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries[0]["words"]) == 19


# ========== 时长钳制 ==========
def test_target_cps_extends_display_time(tmp_path):
    """说得快（0.12s 内 62 字符）时向后延伸显示时间，而不是把句子切碎。"""
    words = [("w" * 20, i * 0.05, i * 0.05 + 0.02) for i in range(3)]

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries) == 1
    span = entries[0]["end"] - entries[0]["start"]
    assert span == pytest.approx(len(entries[0]["text"]) / 14.0, abs=0.05)


def test_min_duration_floor_is_enforced(tmp_path):
    entries, _, _ = run_engine(tmp_path, [("ok", 0.0, 0.1)])
    assert entries[0]["end"] - entries[0]["start"] == pytest.approx(0.8)


def test_max_duration_ceiling_is_enforced(tmp_path):
    cfg = {"subtitle_reconstruction": {"max_clause_chars": 10000, "max_duration_sec": 7.0}}
    words = [("w" * 70, i * 0.05, i * 0.05 + 0.02) for i in range(3)]

    entries, _, _ = run_engine(tmp_path, words, config=cfg)

    assert len(entries) == 1
    assert entries[0]["end"] - entries[0]["start"] == pytest.approx(7.0)


# ========== 重叠修复 ==========
def test_overlapping_entries_are_pulled_back(tmp_path):
    """CPS 延伸会把上一条的 end 推到下一条 start 之后，引擎必须回退而不是留下重叠。"""
    words = replace(words_stream(29, step=0.05, dur=0.02), 10, "end.")

    entries, _, _ = run_engine(tmp_path, words)

    assert len(entries) >= 2
    for prev, cur in zip(entries, entries[1:]):
        assert prev["end"] <= cur["start"], (prev["end"], cur["start"])
    assert entries[0]["end"] == pytest.approx(entries[1]["start"] - 0.05)


# ========== 跨 segment 扁平化 ==========
def test_words_from_multiple_segments_form_one_stream(tmp_path):
    seg1 = [("alpha", 0.0, 0.2), ("beta", 0.2, 0.4)]
    seg2 = [("gamma", 0.4, 0.6), ("delta", 0.6, 0.8)]

    _, _, wj = reconstruct_and_save(mk([seg1, seg2]), tmp_path, "clip", {})
    entries = json.loads(wj.read_text(encoding="utf-8"))

    assert len(entries) == 1, "Whisper 的 segment 物理边界不应当成为字幕边界"
    assert entries[0]["text"] == "alpha beta gamma delta"


def test_blank_word_tokens_are_ignored(tmp_path):
    """Whisper 偶发产出纯空格词，不能让它占一个位置。"""
    entries, _, _ = run_engine(tmp_path, [("a", 0.0, 0.2), ("   ", 0.2, 0.4), ("b", 0.4, 0.6)])

    assert entries[0]["text"] == "a b"
    assert [w["word"] for w in entries[0]["words"]] == ["a", "b"]


# ========== 落盘产物 ==========
def test_empty_transcript_writes_three_empty_artifacts(tmp_path):
    srt, txt, wj = reconstruct_and_save(mk([]), tmp_path, "clip", {})

    assert srt.read_text(encoding="utf-8") == ""
    assert txt.read_text(encoding="utf-8") == ""
    assert wj.name == "clip_words.json"
    assert json.loads(wj.read_text(encoding="utf-8")) == []


def test_words_json_strips_newlines_from_word_tokens(tmp_path):
    entries, _, _ = run_engine(tmp_path, [("first\n", 0.0, 0.2), ("second", 0.2, 0.4)])

    assert [w["word"] for w in entries[0]["words"]] == ["first", "second"]
    assert "\n" not in entries[0]["text"]


def test_output_is_numbered_sequentially_and_loses_no_text(tmp_path):
    words = replace(words_stream(29, step=0.05, dur=0.02), 10, "end.")

    entries, srt, txt = run_engine(tmp_path, words)

    assert srt.read_text(encoding="utf-8") == txt.read_text(encoding="utf-8")
    assert [e["index"] for e in entries] == list(range(1, len(entries) + 1))
    # 切分只搬时间，不吃字
    assert " ".join(e["text"] for e in entries) == " ".join(w for w, _, _ in words)
