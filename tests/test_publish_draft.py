"""`_publish.json` 的解析与校验（docs/bilibili-upload-plan.md 3.1）。

全部离线纯函数：不读 config.json 之外的任何东西、不联网、不碰数据库。
每例都从一个合法草稿深拷贝出发，只改被测的那一处，避免用例之间互相牵连。
"""
import copy
import json

import pytest

from backend.publishing.draft import (
    PUBLISH_FILENAME_SUFFIX,
    TITLE_MAX_CHARS,
    parse_publish_json,
    parse_timecode,
    publish_json_path,
    validate_publish_draft,
)

VALID_DRAFT = {
    "titles": [
        "耐克回不去了",
        "姆巴佩不要钱，要的是当股东",
        "市值跌掉八成，耐克的问题不在姆巴佩",
        "六十年的耐克，正在忘记自己是谁",
    ],
    "summary": (
        "2026年，姆巴佩在生涯巅峰离开代言多年的耐克，转投另一家运动品牌。"
        "视频把镜头拉回2017年：耐克当时把跑步品类交给直销渠道，砍掉大量线下合作门店，"
        "短期财报好看，长期却丢掉了社区跑者。随后登场的几位高管接连离任，"
        "产品线在潮流与专业之间来回摇摆。作者用三段销售数据说明：市值缩水的八成"
        "正发生在最近两个财季，而同期竞品的跑步品类仍在增长。"
    ),
    "ads": [
        {
            "start": "00:11:03,250",
            "end": "00:12:02,995",
            "type": "硬广口播+折扣码",
            "action": "delete",
            "note": "删掉后下一句直接进2017年战略，语义衔接",
        }
    ],
    "tags_suggest": ["耐克", "姆巴佩", "体育商业"],
}


def draft(**overrides):
    data = copy.deepcopy(VALID_DRAFT)
    for key, value in overrides.items():
        if value is _DROP:
            data.pop(key, None)
        else:
            data[key] = value
    return data


_DROP = object()


def test_valid_draft_has_no_errors():
    assert validate_publish_draft(draft()) == []


def test_title_count_out_of_range_is_reported():
    assert any("titles" in err for err in validate_publish_draft(
        draft(titles=["只有一条标题"])))
    assert any("titles" in err for err in validate_publish_draft(
        draft(titles=[f"标题{i}" for i in range(7)])))
    # 2 条与 6 条是边界内的合法值
    assert validate_publish_draft(draft(titles=["甲", "乙"])) == []
    assert validate_publish_draft(draft(titles=[f"标题{i}" for i in range(6)])) == []


def test_blank_and_overlong_titles_are_reported():
    errors = validate_publish_draft(draft(titles=["", "   ", "x" * (TITLE_MAX_CHARS + 1)]))
    assert sum(1 for err in errors if "titles" in err) == 3, errors
    # 恰好 80 字（strip 后）仍合法
    assert validate_publish_draft(draft(titles=["甲" * TITLE_MAX_CHARS, "乙"])) == []
    # 非字符串条目必须报错，不能当成空标题静默混过
    assert any("不是字符串" in err for err in validate_publish_draft(draft(titles=["甲", 123])))


def test_summary_is_required_and_capped():
    assert any("summary" in err for err in validate_publish_draft(draft(summary=_DROP)))
    assert any("summary" in err for err in validate_publish_draft(draft(summary="   ")))
    assert any("summary" in err for err in validate_publish_draft(draft(summary="字" * 2001)))
    assert validate_publish_draft(draft(summary="字" * 2000)) == []


def test_ads_timecode_format_and_order_are_checked():
    # 允许空数组
    assert validate_publish_draft(draft(ads=[])) == []
    # 缺毫秒 / 少位 / 纯秒数 / 缺字段，一律报错
    for bad in ("00:11:03", "11:03,250", "663.25"):
        errors = validate_publish_draft(
            draft(ads=[{"start": bad, "end": "00:12:02,995"}]))
        assert any("start" in err for err in errors), bad
    assert any("end" in err for err in validate_publish_draft(
        draft(ads=[{"start": "00:11:03,250"}])))
    # start 必须严格早于 end（相等也不行）
    assert any("早于" in err for err in validate_publish_draft(
        draft(ads=[{"start": "00:12:02,995", "end": "00:11:03,250"}])))
    assert any("早于" in err for err in validate_publish_draft(
        draft(ads=[{"start": "00:11:03,250", "end": "00:11:03,250"}])))
    # 非对象条目与可选字段类型
    assert any("不是对象" in err for err in validate_publish_draft(draft(ads=["00:11:03,250"])))
    assert any("type" in err for err in validate_publish_draft(
        draft(ads=[{"start": "00:11:03,250", "end": "00:12:02,995", "type": 1}])))


def test_tags_suggest_limits():
    assert validate_publish_draft(draft(tags_suggest=_DROP)) == []
    assert any("tags_suggest" in err for err in validate_publish_draft(
        draft(tags_suggest=[f"标签{i}" for i in range(11)])))
    assert any("tags_suggest" in err for err in validate_publish_draft(
        draft(tags_suggest=["长" * 21 for _ in range(10)])))
    assert any("tags_suggest" in err for err in validate_publish_draft(
        draft(tags_suggest=["甲", 2])))


def test_tid_must_be_positive_int_and_accepts_numeric_string():
    # 合法：正整数 / 纯数字字符串
    assert validate_publish_draft(draft(tid=21)) == []
    assert validate_publish_draft(draft(tid="21")) == []
    # 非法：0 / 负数 / 浮点 / 布尔 / 非数字字符串 / null，都报错不静默丢弃
    for bad in (0, -1, 1.5, True, "abc", "", None):
        errors = validate_publish_draft(draft(tid=bad))
        assert any("tid 必须是正整数" in err for err in errors), bad


def test_season_id_must_be_positive_int_or_null():
    # 合法：正整数 / 纯数字字符串 / null
    assert validate_publish_draft(draft(season_id=123)) == []
    assert validate_publish_draft(draft(season_id="123")) == []
    assert validate_publish_draft(draft(season_id=None)) == []
    # 非法：0 视为非法，负数 / 浮点 / 布尔 / 非数字字符串同样报错
    for bad in (0, -1, 1.5, True, "abc"):
        errors = validate_publish_draft(draft(season_id=bad))
        assert any("season_id 必须是正整数或 null" in err for err in errors), bad


def test_parse_publish_json_separates_no_draft_from_bad_draft():
    # 空内容 / 空白 / 空对象 → 无文案，且不算错误
    for raw in ("", "   \n", "{}"):
        assert parse_publish_json(raw) == (None, [])

    # 坏 JSON / 顶层不是对象 → 无文案 + 错误（前端标红，不 500）
    data, errors = parse_publish_json("{titles: [}")
    assert data is None and errors and "JSON 解析失败" in errors[0]
    data, errors = parse_publish_json('["只有数组"]')
    assert data is None and errors == ["文案文件顶层必须是 JSON 对象"]

    # 合法文件：草稿原样返回，错误列表为空
    data, errors = parse_publish_json(json.dumps(VALID_DRAFT, ensure_ascii=False))
    assert errors == [] and data["titles"] == VALID_DRAFT["titles"]

    # 有内容但不合规：草稿照常返回，错误逐条给出（不静默丢弃）
    broken = draft(titles=["只有一条"])
    data, errors = parse_publish_json(json.dumps(broken, ensure_ascii=False))
    assert data is not None and any("titles" in err for err in errors)


def test_parse_timecode_and_publish_json_path(tmp_path):
    assert parse_timecode("00:00:00,000") == 0.0
    assert parse_timecode("00:11:03,250") == pytest.approx(663.25)
    assert parse_timecode("01:02:03,004") == pytest.approx(3723.004)
    for bad in ("00:11:03", "663.25", "", None):
        with pytest.raises(ValueError):
            parse_timecode(bad)

    path = publish_json_path("task-abc", "Some Video [dQw4w9WgXcQ].mp4", tmp_path)
    assert path == tmp_path / "output" / "task-abc" / "Some Video [dQw4w9WgXcQ]_publish.json"
    assert path.name.endswith(PUBLISH_FILENAME_SUFFIX)
