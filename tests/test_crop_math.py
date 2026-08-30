"""裁剪时间轴数学：时间段校验 + "删除段→保留段"补集换算。

这两处纯逻辑直接决定裁出来的视频对不对，且都是分支密集的边界条件。
"""
import pytest

from backend.api.crop import _remove_to_keep
from backend.pipeline.crop_service import time_str_to_seconds, validate_segments


# ========== time_str_to_seconds ==========
@pytest.mark.parametrize("raw,expected", [
    ("01:02:03", 3723.0),
    ("00:00:00", 0.0),
    ("02:03", 123.0),
    ("15", 15.0),
    ("1.5", 1.5),
    ("01:02:03.5", 3723.5),
    ("  30  ", 30.0),
])
def test_time_str_to_seconds_accepts_all_supported_forms(raw, expected):
    assert time_str_to_seconds(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "01:ab:03", ""])
def test_time_str_to_seconds_rejects_garbage(raw):
    with pytest.raises(ValueError):
        time_str_to_seconds(raw)


# ========== validate_segments ==========
def seg(start, end):
    return {"start": start, "end": end}


def test_valid_segments_pass():
    segments = [seg("0", "10"), seg("10", "20")]
    assert validate_segments(segments, video_duration=30) is None
    # 校验不得改写调用方的段列表（crop.py 之后还要继续用它喂 ffmpeg）
    assert segments == [seg("0", "10"), seg("10", "20")]


def test_adjacent_boundary_is_not_an_overlap():
    assert validate_segments([seg("0", "10"), seg("10", "20"), seg("20", "25")], video_duration=25) is None


def test_overlap_by_an_epsilon_is_rejected():
    """相邻是合法边界，早 0.001 秒就是重叠——钳的必须是 <= 而不是 <。"""
    with pytest.raises(ValueError, match="不能重叠"):
        validate_segments([seg("0", "10"), seg("9.999", "20")], video_duration=25)


def test_unordered_but_disjoint_segments_pass():
    assert validate_segments([seg("20", "25"), seg("0", "10")], video_duration=30) is None


def test_unordered_overlap_is_still_rejected():
    """乱序传入的重叠也必须被抓住——钉住内部先排序再比较，删掉排序这行就红。"""
    with pytest.raises(ValueError, match="不能重叠"):
        validate_segments([seg("10", "20"), seg("0", "12")], video_duration=30)


def test_empty_segment_list_rejected():
    with pytest.raises(ValueError, match="至少需要一个"):
        validate_segments([], video_duration=30)


def test_inverted_range_rejected():
    with pytest.raises(ValueError, match="开始时间必须小于结束时间"):
        validate_segments([seg("10", "10")], video_duration=30)


def test_out_of_bounds_end_rejected():
    with pytest.raises(ValueError, match="超出视频范围"):
        validate_segments([seg("0", "31")], video_duration=30)


def test_negative_start_rejected():
    with pytest.raises(ValueError, match="超出视频范围"):
        validate_segments([seg("-1", "5")], video_duration=30)


def test_overlap_rejected():
    with pytest.raises(ValueError, match="不能重叠"):
        validate_segments([seg("0", "12"), seg("10", "20")], video_duration=30)


# ========== _remove_to_keep ==========
def test_removing_nothing_keeps_whole_video():
    assert _remove_to_keep([], 60.0) == [{"start": "0", "end": "60.0"}]


def test_removal_in_the_middle_yields_two_keeps():
    assert _remove_to_keep([seg("10", "20")], 60.0) == [
        {"start": "0.0", "end": "10.0"},
        {"start": "20.0", "end": "60.0"},
    ]


def test_removal_at_head_and_tail():
    assert _remove_to_keep([seg("0", "5"), seg("55", "60")], 60.0) == [
        {"start": "5.0", "end": "55.0"},
    ]


def test_overlapping_removals_are_merged():
    assert _remove_to_keep([seg("10", "20"), seg("15", "25")], 60.0) == [
        {"start": "0.0", "end": "10.0"},
        {"start": "25.0", "end": "60.0"},
    ]


def test_adjacent_removals_are_merged():
    assert _remove_to_keep([seg("10", "20"), seg("20", "30")], 60.0) == [
        {"start": "0.0", "end": "10.0"},
        {"start": "30.0", "end": "60.0"},
    ]


def test_unsorted_removals_still_produce_ordered_keeps():
    assert _remove_to_keep([seg("40", "50"), seg("10", "20")], 60.0) == [
        {"start": "0.0", "end": "10.0"},
        {"start": "20.0", "end": "40.0"},
        {"start": "50.0", "end": "60.0"},
    ]


def test_removing_entire_video_raises():
    with pytest.raises(ValueError, match="无内容可保留"):
        _remove_to_keep([seg("0", "60")], 60.0)


def test_keep_ranges_are_ordered_and_disjoint():
    keeps = _remove_to_keep([seg("5", "8"), seg("20", "25"), seg("59.5", "61")], 60.0)
    bounds = [(float(k["start"]), float(k["end"])) for k in keeps]
    assert all(s < e for s, e in bounds)
    assert all(e <= bounds[i + 1][0] for i, (s, e) in enumerate(bounds[:-1]))
    assert sum(e - s for s, e in bounds) == pytest.approx(60 - 3 - 5 - 0.5)
