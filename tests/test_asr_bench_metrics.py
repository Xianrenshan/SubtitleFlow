"""影子实验台的纯计算函数：不加载模型，也不写盘（除了 metrics 自己不写）。

Phonon 的 JSON→result 转换与热词拆分已迁到 backend.pipeline.asr_phonon（只留一份实现），
metrics 只做转出引用，所以这两组断言直接打新家。
"""
from backend.pipeline.asr_phonon import phonon_payload_to_result, prompt_to_hotwords
from backend.pipeline.subtitle_reconstruction import format_timestamp
from tools.asr_bench import metrics


def _entry(index, start, end, text):
    return {
        "index": index,
        "start": format_timestamp(start),
        "end": format_timestamp(end),
        "text": text,
    }


def test_parse_timestamp():
    assert metrics.parse_timestamp("00:00:00,000") == 0.0
    assert metrics.parse_timestamp("01:02:03,500") == 3723.5


def test_subtitle_stats_flags_hard_limits():
    entries = [
        _entry(1, 0.0, 1.0, "short"),
        _entry(2, 1.2, 9.0, "x" * 90),   # 超 84 字符、超 7 秒、与上一条间隔 0.2s
        _entry(3, 8.0, 10.0, "overlap"),  # 起点早于上一条终点
    ]
    stats = metrics.subtitle_stats(entries, video_duration=20.0, max_chars=84, max_duration=7.0)

    assert stats["count"] == 3
    assert stats["max_chars"] == 90
    assert stats["over_max_chars"] == 1
    assert stats["max_duration"] == 7.8
    assert stats["over_max_duration"] == 1
    assert stats["tight_gap_ratio"] == 1.0  # 0.2s 与负间隔都算紧
    assert stats["overlaps"] == 1
    assert stats["coverage"] == 0.5
    assert stats["first_start"] == "00:00:00,000"


def test_compare_word_stream_aligns_across_different_boundaries():
    """两条字幕边界不同（同一句被切成两条）时，不应报成差异——这是第一版真实踩的坑。"""
    left = [_entry(1, 0.0, 1.0, "Toto Wolff is not happy"),
            _entry(2, 1.0, 2.0, "with Cadillac")]
    right = [_entry(1, 0.0, 2.0, "Toto Wolff is not happy with Cadillac")]

    diff = metrics.compare_word_stream(left, right)
    assert diff["agreement"] == 1.0
    assert diff["block_count"] == 0


def test_compare_word_stream_flags_real_word_difference():
    left = [_entry(1, 0.0, 2.0, "Ben Salaham was critical to getting Cadillac in")]
    right = [_entry(1, 0.0, 2.0, "Dan Towr was critical to getting Cadillac in")]

    diff = metrics.compare_word_stream(left, right)
    assert diff["block_count"] == 1
    assert "salaham" in diff["blocks"][0]["left_diff"]
    assert diff["agreement"] < 0.9


def test_compare_word_stream_ignores_case_and_punctuation():
    left = [_entry(1, 0.0, 1.0, "Mercedes is attacking Cadillac!")]
    right = [_entry(1, 0.0, 1.0, "mercedes is attacking cadillac")]
    assert metrics.compare_word_stream(left, right)["agreement"] == 1.0


def test_phonon_payload_conversion_keeps_punctuation_and_drops_empty():
    payload = {
        "words": [
            {"text": "The", "start": 0.32, "end": 0.48},
            {"text": "  ", "start": 0.48, "end": 0.5},
            {"text": "transcript,", "start": 0.48, "end": 1.04},
        ],
        "truncated": True,
    }
    result, truncated = phonon_payload_to_result(payload)

    assert truncated is True
    words = result.segments[0].words
    assert [w.word for w in words] == ["The", "transcript,"]
    assert words[0].start == 0.32 and words[-1].end == 1.04


def test_phonon_payload_without_words_yields_empty_result():
    result, truncated = phonon_payload_to_result({"words": [], "truncated": False})
    assert result.segments == []
    assert truncated is False


def test_prompt_to_hotwords_dedupes_and_caps():
    prompt = "Man Utd, Old Trafford, man utd, Bruno Fernandes,  , Rashford"
    assert prompt_to_hotwords(prompt) == ["Man Utd", "Old Trafford", "Bruno Fernandes", "Rashford"]

    many = ", ".join(f"Term{i}" for i in range(40))
    assert len(prompt_to_hotwords(many, limit=25)) == 25
