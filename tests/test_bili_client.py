"""`client.py` 的纯函数：投稿 body 字段与 B站 错误分流（docs/bilibili-upload-plan.md 9 节）。

全部离线：不建连接、不打 B站 接口、不读 config.json（client 不依赖配置）。
"""
from datetime import datetime, timedelta, timezone

import pytest

from backend.publishing import client

SOURCE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def payload(**overrides):
    kwargs = dict(
        title="耐克回不去了",
        filename="Some Video [dQw4w9WgXcQ].mp4",
        cid=268000001,
        desc="这里是简介",
        tid=21,
        tag="耐克,姆巴佩",
        cover="https://i0.hdslb.com/bfs/archive/cover.jpg",
        source=SOURCE,
    )
    kwargs.update(overrides)
    return client.build_archive_payload(**kwargs)


def test_build_archive_payload_carries_every_required_field():
    body = payload()

    # 视频项：filename / title / cid 来自预上传，desc 留空
    assert body["videos"] == [{
        "filename": "Some Video [dQw4w9WgXcQ].mp4",
        "title": "耐克回不去了",
        "desc": "",
        "cid": 268000001,
    }]
    assert body["title"] == "耐克回不去了"
    assert body["desc"] == "这里是简介"
    assert body["tid"] == 21
    assert body["tag"] == "耐克,姆巴佩"
    assert body["cover"] == "https://i0.hdslb.com/bfs/archive/cover.jpg"
    assert body["cover43"] == ""
    assert body["desc_format_id"] == 9999
    assert body["recreate"] == -1
    assert body["dynamic"] == ""
    assert body["interactive"] == 0
    assert body["act_reserve_create"] == 0
    assert body["no_disturbance"] == 0
    assert body["no_reprint"] == 0
    assert body["dolby"] == 0
    assert body["lossless_music"] == 0
    assert body["up_selection_reply"] is False
    assert body["up_close_reply"] is False
    assert body["up_close_danmu"] is False
    assert body["web_os"] == 3


def test_build_archive_payload_is_reprint_with_source():
    """转载（copyright=2）必须带 source；缺了直接报错，不能交给 B站 去拒。"""
    body = payload()
    assert body["copyright"] == 2
    assert body["source"] == SOURCE

    for bad_source in ("", "   ", None):
        with pytest.raises(ValueError):
            payload(source=bad_source)


def test_build_archive_payload_home_made_allows_empty_source():
    """copyright=1（自制）不要求 source：body 里 source 为空串。"""
    body = payload(copyright=1, source="")
    assert body["copyright"] == 1
    assert body["source"] == ""
    # 传了 source 也按自制置空（B站 侧不应展示来源）
    assert payload(copyright=1)["source"] == ""


def test_build_archive_payload_rejects_unknown_copyright():
    """只认 1（自制）/ 2（转载），其他值直接报错，不猜。"""
    for bad in (0, 3, "x", None):
        with pytest.raises(ValueError):
            payload(copyright=bad)


def test_build_archive_payload_disables_cc_subtitle():
    """subtitle.open=1 = 不启用 CC 字幕（本项目字幕已烧录进画面）。"""
    assert payload()["subtitle"] == {"open": 1, "lan": ""}


def test_build_archive_payload_rejects_incomplete_input():
    with pytest.raises(ValueError):
        payload(title="  ")
    with pytest.raises(ValueError):
        payload(filename="")
    with pytest.raises(ValueError):
        payload(cid="not-a-number")


def test_classify_bili_error_three_way_split():
    assert client.classify_bili_error(-101, "账号未登录") == client.KIND_COOKIE_EXPIRED
    assert client.classify_bili_error(-111, "csrf 校验失败") == client.KIND_CSRF_INVALID
    # 其余一律 other：原样透出，不改写
    for code in (0, -400, 10001, -404, "21070", None):
        assert client.classify_bili_error(code, "whatever") == client.KIND_OTHER


def test_bili_api_error_keeps_original_code_and_message():
    expired = client.BiliAPIError(-101, "账号未登录")
    assert expired.code == -101
    assert expired.message == "账号未登录"
    assert expired.kind == client.KIND_COOKIE_EXPIRED
    assert expired.user_message() == "Cookie 已失效，请重新获取 SESSDATA"

    csrf = client.BiliAPIError(-111, "csrf 校验失败")
    assert csrf.kind == client.KIND_CSRF_INVALID
    assert csrf.user_message() == "csrf 校验失败，请重新获取 bili_jct"

    other = client.BiliAPIError(21070, "稿件标题太短")
    assert other.kind == client.KIND_OTHER
    # 不吞：code 与 message 都要出现在文案里
    assert "21070" in other.user_message()
    assert "稿件标题太短" in other.user_message()


def test_youtube_source_url_from_filename():
    assert client.youtube_source_url("Some Video [dQw4w9WgXcQ].mp4") == SOURCE
    # 缺 11 位 ID 时返回空串，由调用方报错，不生成半截链接
    assert client.youtube_source_url("no-id-here.mp4") == ""
    assert client.youtube_source_url("") == ""


# ==================== P2：定时 ====================

def test_build_archive_payload_timing_is_second_timestamp():
    """定时按秒级时间戳进 body 的 `dtime`：2026-12-19 19:00 +08:00 → 1797678000。"""
    timing = datetime(2026, 12, 19, 19, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    body = payload(timing=timing)
    assert body["dtime"] == 1797678000
    assert len(str(body["dtime"])) == 10, "dtime 必须是 10 位秒级时间戳"
    # B站 只认 dtime，旧键 timing 会被静默忽略，绝不能再出现在 body 里
    assert "timing" not in body


def test_naive_timing_is_local_not_utc():
    """naive datetime 按服务器本地时区（北京时间）解释，当 UTC 会整体偏 8 小时。"""
    naive = datetime(2026, 12, 19, 19, 0, 0)
    assert client.timing_to_epoch_seconds(naive) == int(naive.timestamp())


def test_build_archive_payload_immediate_publish_uses_zero_timing():
    """不传 timing = 立即发布，body 里是 dtime=0（B站 web 端同款默认值）。"""
    assert payload()["dtime"] == 0


# ==================== P2：合集 ====================

def test_build_archive_payload_carries_season_id():
    assert payload(season_id=2468)["season_id"] == 2468
    # 不进合集时不带该字段，保持 P1 的 body 形态
    assert "season_id" not in payload()
    assert "season_id" not in payload(season_id=0)


def test_normalize_seasons_maps_creative_center_shape():
    raw = {"seasons": [
        {"id": 2468, "title": "体育商业", "ep_count": 12},
        {"season_id": 1357, "title": "F1", "episodes": [{}, {}]},
        {"title": "没有 id 的脏数据"},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 2468, "title": "体育商业", "video_count": 12},
        {"season_id": 1357, "title": "F1", "video_count": 2},
    ]
    assert client.normalize_seasons(None) == []


# ==================== 返修：分区接口 v2 与合集真实返回形状 ====================

# member 端 v2 实测返回（扁平子分区数组，只有 5 条推荐分区）；末尾一条为同父分区合并用例
PARTITIONS_FLAT_SAMPLE = [
    {"id": 245, "parent": 223, "parent_name": "汽车", "name": "赛车"},
    {"id": 249, "parent": 234, "parent_name": "运动", "name": "足球"},
    {"id": 21, "parent": 160, "parent_name": "生活", "name": "日常"},
    {"id": 254, "parent": 160, "parent_name": "生活", "name": "手工"},
]

# 老树形结构（children / sub 两种子键）
PARTITIONS_TREE_SAMPLE = [
    {"tid": 234, "name": "运动", "sub": [
        {"tid": 249, "name": "足球"},
        {"tid": 235, "name": "篮球"},
    ]},
    {"tid": 160, "name": "生活", "children": [{"tid": 21, "name": "日常"}]},
]

# 创作中心实测返回：合集信息包在 `season` 里
SEASONS_SAMPLE = {"seasons": [
    {"season": {"id": 123456, "title": "体育商业"},
     "seasonStat": {"ep_count": 12}, "sections": [{}], "part_episodes": [{}, {}]},
    {"season": {"id": 234567, "title": "F1"}},
    {"season": {"title": "没有 id 的脏数据"}, "seasonStat": {}},
]}


def test_normalize_partitions_groups_flat_recommendations_by_parent():
    assert client.normalize_partitions(PARTITIONS_FLAT_SAMPLE) == [
        {"tid": 223, "name": "汽车", "sub": [{"tid": 245, "name": "赛车"}]},
        {"tid": 234, "name": "运动", "sub": [{"tid": 249, "name": "足球"}]},
        # 同一 parent 的多条合并进同一个 sub
        {"tid": 160, "name": "生活", "sub": [
            {"tid": 21, "name": "日常"},
            {"tid": 254, "name": "手工"},
        ]},
    ]
    assert client.normalize_partitions([]) == []
    assert client.normalize_partitions(None) == []


def test_normalize_partitions_tree_shape_keeps_tid_and_children():
    assert client.normalize_partitions(PARTITIONS_TREE_SAMPLE) == [
        {"tid": 234, "name": "运动", "sub": [
            {"tid": 249, "name": "足球"},
            {"tid": 235, "name": "篮球"},
        ]},
        {"tid": 160, "name": "生活", "sub": [{"tid": 21, "name": "日常"}]},
    ]


def test_normalize_seasons_unwraps_season_object():
    assert client.normalize_seasons(SEASONS_SAMPLE) == [
        {"season_id": 123456, "title": "体育商业", "video_count": 12},
        {"season_id": 234567, "title": "F1", "video_count": 0},
    ]


# ==================== 修复：合集数量被 part_episodes 截在 4 ====================

# `GET /x2/creative/web/seasons` 实测返回：「飞盘」合集真实 6 条（2 + 4 两个小节），
# season.ep_count 为 None、seasonStat 没有数量字段，part_episodes 只是 4 条预览
SEASONS_SECTIONS_SAMPLE = {"seasons": [
    {"season": {"id": 900001, "title": "飞盘", "ep_count": None},
     "seasonStat": {"view": 1234, "like": 56, "fav": 7},
     "sections": {"sections": [
         {"id": 11, "title": "教学", "epCount": 2},
         {"id": 12, "title": "比赛", "epCount": 4},
     ]},
     "part_episodes": [{}, {}, {}, {}]},
]}


def test_normalize_seasons_sums_section_ep_counts():
    """真实结构：总计取 sections.sections 各小节 epCount 之和，不能停在 part_episodes 的 4。"""
    assert client.normalize_seasons(SEASONS_SECTIONS_SAMPLE) == [
        {"season_id": 900001, "title": "飞盘", "video_count": 6},
    ]


def test_normalize_seasons_accepts_sections_as_plain_list():
    """sections 直接是 list 时同样能解，ep_count 下划线写法也认。"""
    raw = {"seasons": [
        {"season": {"id": 900002, "title": "F1 Academy"},
         "sections": [{"ep_count": 3}, {"epCount": 2}],
         "part_episodes": [{}, {}, {}, {}]},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 900002, "title": "F1 Academy", "video_count": 5},
    ]


def test_normalize_seasons_falls_back_to_part_episodes_without_sections():
    """没有 sections 时回退 part_episodes 条数（老返回形状保持原行为）。"""
    raw = {"seasons": [
        {"season": {"id": 900003, "title": "无小节"},
         "seasonStat": {"view": 1},
         "part_episodes": [{}, {}, {}]},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 900003, "title": "无小节", "video_count": 3},
    ]


def test_normalize_seasons_sections_without_ep_count_falls_back_to_stat():
    """sections 在但 epCount 全是 None：继续回退，不得把总数写成 0。"""
    raw = {"seasons": [
        {"season": {"id": 900004, "title": "全空小节", "ep_count": None},
         "seasonStat": {"ep_count": 9},
         "sections": {"sections": [{"epCount": None}, {"ep_count": None}, {}]},
         "part_episodes": [{}, {}, {}, {}]},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 900004, "title": "全空小节", "video_count": 9},
    ]


def test_normalize_seasons_sections_without_ep_count_and_empty_stat_uses_parts():
    """sections 解析不出、seasonStat 也无数量时落到 part_episodes，而不是 0。"""
    raw = {"seasons": [
        {"season": {"id": 900005, "title": "无计数"},
         "seasonStat": {},
         "sections": {"sections": []},
         "part_episodes": [{}, {}]},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 900005, "title": "无计数", "video_count": 2},
    ]


def test_normalize_seasons_keeps_season_ep_count_over_sections():
    """旧结构 season.ep_count 仍是最高优先，不因新增 sections 求和而被覆盖。"""
    raw = {"seasons": [
        {"season": {"id": 900006, "title": "旧结构", "ep_count": 12},
         "sections": {"sections": [{"epCount": 2}]},
         "part_episodes": [{}, {}, {}, {}]},
    ]}
    assert client.normalize_seasons(raw) == [
        {"season_id": 900006, "title": "旧结构", "video_count": 12},
    ]

