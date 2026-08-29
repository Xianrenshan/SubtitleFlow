"""Step2 → Step3 之间的隐式契约：SRT/TXT 文本格式与 LLM 输出解析。

流水线各步之间不传对象，只传"文件名 + 文本格式"，所以这里的格式断言就是步骤间的接口测试。
"""
import re

import pytest

from backend.pipeline.step3_analyze_and_translate import (
    _build_sample_text,
    _fallback_system_prompt,
    extract_json,
    parse_subtitle_entries,
    split_chinese_line,
)
from backend.pipeline.subtitle_reconstruction import format_timestamp

SRT_TIME = re.compile(r"^\d{2}:\d{2}:\d{2},\d{3}$")


# ========== format_timestamp ==========
@pytest.mark.parametrize("seconds,expected", [
    (0, "00:00:00,000"),
    (1.5, "00:00:01,500"),
    (61.25, "00:01:01,250"),
    (599.0, "00:09:59,000"),
    (3599.75, "00:59:59,750"),
    (3661.5, "01:01:01,500"),
])
def test_format_timestamp_matches_srt(seconds, expected):
    assert format_timestamp(seconds) == expected


def test_format_timestamp_always_matches_step3_regex():
    r"""step3.parse_subtitle_entries 用 \d{2}:\d{2}:\d{2},\d{3} 硬匹配，格式一变整条流水线读不到字幕。"""
    for seconds in (0, 0.5, 59.9, 60.0, 3599.9, 3661.25, 7199.0):
        assert SRT_TIME.match(format_timestamp(seconds)), format_timestamp(seconds)


def test_step2_and_engine_formatters_stay_in_sync():
    """两份逐字重复的 format_timestamp：改一处忘另一处，.srt 与 .txt 的时间戳格式就会分叉。"""
    from backend.pipeline.step2_whisper import format_timestamp as step2_fmt

    for seconds in (0, 0.5, 59.9, 61.25, 599.0, 3599.75, 3661.5):
        assert step2_fmt(seconds) == format_timestamp(seconds)


def test_timestamp_order_matches_chronological_order():
    values = [0, 9.5, 10.25, 59.9, 60.0, 3599.0, 3600.5, 7199.9]
    formatted = [format_timestamp(v) for v in values]
    assert formatted == sorted(formatted)


# ========== parse_subtitle_entries ==========
def _srt_block(idx, start, end, text):
    return f"{idx}\n{start} --> {end}\n{text}\n\n"


def test_parse_subtitle_entries_reads_reconstruction_output(tmp_path):
    content = (
        _srt_block(1, "00:00:00,000", "00:00:02,500", "Hello there,")
        + _srt_block(2, "00:00:02,500", "00:00:05,000", "the race was wild")
    )
    p = tmp_path / "clip.txt"
    p.write_text(content, encoding="utf-8")

    entries = parse_subtitle_entries(p)

    assert [e["index"] for e in entries] == [1, 2]
    assert entries[0]["start"] == "00:00:00,000"
    assert entries[1]["end"] == "00:00:05,000"
    assert entries[0]["text"] == "Hello there,"
    assert entries[1]["text"] == "the race was wild"


def test_parse_subtitle_entries_handles_multiline_text(tmp_path):
    p = tmp_path / "clip.txt"
    p.write_text(_srt_block(1, "00:00:00,000", "00:00:03,000", "第一行\n第二行"), encoding="utf-8")
    entries = parse_subtitle_entries(p)
    assert len(entries) == 1
    assert entries[0]["text"] == "第一行\n第二行"


def test_parse_subtitle_entries_on_empty_file(tmp_path):
    p = tmp_path / "clip.txt"
    p.write_text("", encoding="utf-8")
    assert parse_subtitle_entries(p) == []


def test_parse_subtitle_entries_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        parse_subtitle_entries(tmp_path / "nope.txt")


def test_reconstruction_output_round_trips_through_step3(tmp_path, fake_whisper_result):
    """引擎写出的 .txt 必须能被 step3 原样读回，且切分不得吞字——这是 Step2→Step3 唯一的接口。"""
    from backend.pipeline.subtitle_reconstruction import reconstruct_and_save

    words = [(w, i * 0.55, i * 0.55 + 0.35) for i, w in enumerate(
        "the race was wild but the champion kept pushing through the final laps anyway".split())]
    result = fake_whisper_result([words])
    srt, txt, _ = reconstruct_and_save(result, tmp_path, "clip", {})

    entries = parse_subtitle_entries(txt)
    assert len(entries) > 1, "总时长已超 max_duration_sec，应当被切成多条"
    assert " ".join(e["text"] for e in entries) == " ".join(w for w, _, _ in words)
    assert all(SRT_TIME.match(e["start"]) and SRT_TIME.match(e["end"]) for e in entries)
    assert srt.read_text(encoding="utf-8") == txt.read_text(encoding="utf-8")


# ========== extract_json ==========
def test_extract_json_plain():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_ignores_surrounding_prose():
    assert extract_json('这是分析结果：\n{"summary": "ok", "count": 2}\n希望有用') == {
        "summary": "ok", "count": 2}


def test_extract_json_unwraps_markdown_fence():
    assert extract_json('```json\n{"titles": ["a", "b"]}\n```') == {"titles": ["a", "b"]}


def test_extract_json_tolerates_nested_objects():
    assert extract_json('{"a": {"b": [1, 2]}}') == {"a": {"b": [1, 2]}}


@pytest.mark.parametrize("text", ["", "完全没有任何结构", '{"broken": '])
def test_extract_json_returns_none_when_absent_or_malformed(text):
    assert extract_json(text) is None


# ========== split_chinese_line ==========
def test_split_chinese_line_keeps_short_text_intact():
    assert split_chinese_line("短句不处理", max_chars=40) == "短句不处理"


def test_split_chinese_line_breaks_on_punctuation_and_loses_nothing():
    text = "第一段说完了，第二段也说完了，第三段还在继续说着一些有的没的话。"
    out = split_chinese_line(text, max_chars=15)
    lines = out.split("\n")
    assert len(lines) > 1
    assert "".join(lines) == text
    assert all(len(line) <= 15 for line in lines)


# ========== _fallback_system_prompt ==========
def test_fallback_prompt_injects_terms_and_style():
    prompt = _fallback_system_prompt({
        "terms": [{"en": "Hackenon", "zh": "哈基宁"}],
        "asr_hints": ["'Serie R' 应为意甲"],
        "style": "口语化",
    })
    assert "'Hackenon'→哈基宁" in prompt
    assert "'Serie R' 应为意甲" in prompt
    assert "**Style**: 口语化" in prompt


def test_fallback_prompt_still_has_format_lock_when_empty():
    prompt = _fallback_system_prompt({})
    assert "LINE COUNT MUST MATCH EXACTLY" in prompt
    assert "FORMAT LOCK" in prompt


# ========== _build_sample_text ==========
def test_sample_text_empty():
    assert _build_sample_text([]) == ""


def test_sample_text_keeps_index_order_and_uses_index_label():
    entries = [{"index": i + 1, "text": f"line {i + 1}"} for i in range(5)]
    lines = _build_sample_text(entries).split("\n")
    assert lines == [f"[{i + 1}] line {i + 1}" for i in range(5)]


def test_sample_text_below_cap_is_not_trimmed():
    """600 条只产生 30+20+55=105 个候选，低于 150 上限，不该触发随机裁剪。"""
    entries = [{"index": i + 1, "text": f"l{i}"} for i in range(600)]
    assert len(_build_sample_text(entries).split("\n")) == 105


def test_sample_text_caps_at_150_lines():
    entries = [{"index": i + 1, "text": f"l{i}"} for i in range(2000)]
    assert len(_build_sample_text(entries).split("\n")) == 150
