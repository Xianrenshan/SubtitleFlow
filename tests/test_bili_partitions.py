"""静态分区表 `frontend/data/bili-partitions.json` 的结构校验（离线）。

数据一次性抓取自 bilibili-API-collect《视频分区一览》
（https://sessionhu.github.io/bilibili-API-collect/docs/video/video_zone.html），
运行时不联网；这里只读文件，钉住「两级结构、tid 全局唯一、能按 tid 反查名称」。
"""
import json
from pathlib import Path

PARTITIONS_PATH = (Path(__file__).resolve().parent.parent
                   / "frontend" / "data" / "bili-partitions.json")


def load_partitions() -> dict:
    return json.loads(PARTITIONS_PATH.read_text(encoding="utf-8"))


def build_index(data: dict) -> dict[int, str]:
    """tid → 名称（子分区写成「大区/子分区」），模拟前端按 tid 反查展示名。"""
    index: dict[int, str] = {}
    for part in data["partitions"]:
        index[part["tid"]] = part["name"]
        for sub in part["sub"]:
            index[sub["tid"]] = f'{part["name"]}/{sub["name"]}'
    return index


def test_partition_file_is_two_level_with_unique_tids():
    data = load_partitions()
    # 来源与生成时间必须写在文件里，别让人以为这份数据是接口实时拉的
    assert "bilibili-API-collect" in data["_meta"]["source"]
    assert data["_meta"]["source_url"].startswith("https://")
    assert data["_meta"]["generated_at"]

    partitions = data["partitions"]
    assert len(partitions) > 0

    seen: set[int] = set()
    for part in partitions:
        assert isinstance(part["tid"], int) and part["tid"] > 0
        assert part["name"]
        # 两级：每个大区都必须有子分区，弹窗下拉只列子分区
        assert isinstance(part["sub"], list) and part["sub"], part["name"]
        for sub in part["sub"]:
            assert isinstance(sub["tid"], int) and sub["tid"] > 0
            assert sub["name"]
        tids = [part["tid"]] + [sub["tid"] for sub in part["sub"]]
        assert len(tids) == len(set(tids)), part["name"]
        for tid in tids:
            assert tid not in seen, f"tid 重复: {tid}"
            seen.add(tid)


def test_reverse_lookup_by_tid():
    index = build_index(load_partitions())
    assert index[234] == "运动"
    assert index[249] == "运动/足球"
    assert index[238] == "运动/运动综合"
    assert index[181] == "影视"
    assert index[256] == "影视/短片"
    assert index[177] == "纪录片"
    assert index[11] == "电视剧"


def test_sports_zone_has_no_frisbee_category():
    """运动（tid 234）当前没有「飞盘」子分区：别凭印象编一个 tid 出来。"""
    sports = next(p for p in load_partitions()["partitions"] if p["tid"] == 234)
    names = [sub["name"] for sub in sports["sub"]]
    assert names == ["篮球", "足球", "健身", "竞技体育", "运动文化", "运动综合"]
    assert not any("飞盘" in name for name in names)
