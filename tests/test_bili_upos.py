"""B站 上传链路的离线单测：预上传平铺响应、upos 三段式、投稿 filename 与 add/v3 兜底。

2026-12 实测结论（见 backend/publishing/client.py 注释）：
- 预上传地址是 `/preupload`，返回平铺 JSON（无 `data` 包裹），成功看 `OK == 1`；
- `profile` 必须是 `ugcupos/bup`，线路按 bda2 → tx → qn → ws 重试；
- upos 是「初始化 → 分片 PUT → 合并」三段式，合并响应 OK == 1 才算成功；
- 投稿 `videos[].filename` 用 upos_uri 的文件名去扩展名；
- `add/v3` 返回 404 / code=-1 时回退 `add`。

全部离线：用假 session 记录请求与返回，不建连接、不发起真实上传。
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.publishing import client
from backend.publishing import service as publish_service


class FakeResponse:
    """requests.Response 的最小替身：只要 ok / status_code / headers / text / json()。"""

    def __init__(self, body=None, *, status_code=200, headers=None, text=None):
        self._body = body
        self.status_code = status_code
        self.headers = headers or {}
        self._text = text

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    @property
    def text(self) -> str:
        if self._text is not None:
            return self._text
        return "" if self._body is None else json.dumps(self._body, ensure_ascii=False)

    def json(self):
        if self._body is None:
            raise ValueError("no json body")
        return self._body


class FakeSession:
    """记录每次调用，按 handler(method, url, kwargs) 返回假响应。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.cookies = {}

    def get(self, url, **kwargs):
        return self._record("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._record("POST", url, kwargs)

    def put(self, url, **kwargs):
        return self._record("PUT", url, kwargs)

    def request(self, method, url, **kwargs):
        return self._record(method.upper(), url, kwargs)

    def _record(self, method, url, kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.handler(method, url, kwargs)


PREUPLOAD_OK = {
    "OK": 1,
    "endpoint": "//upos-sz-mirrorcos.bilivideo.com",
    "upos_uri": "upos://ugcupos/6f1c2d3e4a.mp4",
    "auth": "upos-auth-token",
    "biz_id": 99887766,
    "chunk_size": 10485760,
}


def write_video(tmp_path, name="Some Video.mp4", size=10):
    path = tmp_path / name
    path.write_bytes(b"v" * size)
    return path


# ==================== 预上传：平铺 JSON 解析 ====================

def test_parse_preupload_reads_flat_json():
    assert client.parse_preupload(dict(PREUPLOAD_OK)) == {
        "endpoint": "//upos-sz-mirrorcos.bilivideo.com",
        "upos_uri": "upos://ugcupos/6f1c2d3e4a.mp4",
        "auth": "upos-auth-token",
        "biz_id": 99887766,
        "chunk_size": 10485760,
    }


def test_parse_preupload_defaults_chunk_size_to_ten_megabytes():
    """chunk_size 缺失或为 0 都回退 10485760。"""
    without = dict(PREUPLOAD_OK)
    without.pop("chunk_size")
    assert client.parse_preupload(without)["chunk_size"] == 10485760
    assert client.parse_preupload({**PREUPLOAD_OK, "chunk_size": 0})["chunk_size"] == 10485760


def test_parse_preupload_rejects_ok_not_one():
    with pytest.raises(client.BiliAPIError) as excinfo:
        client.parse_preupload({"OK": 0, "message": "bucket not allowed"})
    assert excinfo.value.code == 0
    assert excinfo.value.message == "bucket not allowed"

    # 老接口那种 {code, data} 形状没有 OK，必须报错而不是当作成功
    with pytest.raises(client.BiliAPIError):
        client.parse_preupload({"code": 0, "data": {"endpoint": "//x"}})
    with pytest.raises(client.BiliAPIError):
        client.parse_preupload("not-a-dict")


def test_parse_preupload_rejects_missing_fields():
    body = dict(PREUPLOAD_OK)
    body.pop("upos_uri")
    with pytest.raises(client.BiliAPIError) as excinfo:
        client.parse_preupload(body)
    assert "upos_uri" in excinfo.value.message


# ==================== 预上传：请求形状与线路重试 ====================

def test_preupload_uses_new_endpoint_and_upos_profile(tmp_path):
    video = write_video(tmp_path)
    sess = FakeSession(lambda method, url, kwargs: FakeResponse(dict(PREUPLOAD_OK)))

    pre = client.preupload(sess, str(video))

    assert pre["biz_id"] == 99887766
    call = sess.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://member.bilibili.com/preupload"
    params = call["params"]
    assert params["r"] == "upos"
    assert params["profile"] == "ugcupos/bup"
    assert params["ssl"] == 0
    assert params["version"] == "2.8.12"
    assert params["build"] == 2081200
    assert params["name"] == "Some Video.mp4"
    assert params["size"] == 10
    assert params["upcdn"] == "bda2"
    assert params["probe_version"] == "20221109"


def test_preupload_retries_next_upcdn_then_succeeds(tmp_path):
    video = write_video(tmp_path)
    seen = []

    def handler(method, url, kwargs):
        seen.append(kwargs["params"]["upcdn"])
        if len(seen) < 3:
            return FakeResponse({"OK": 0, "message": "cdn unavailable"})
        return FakeResponse(dict(PREUPLOAD_OK))

    pre = client.preupload(FakeSession(handler), str(video))
    assert seen == ["bda2", "tx", "qn"]
    assert pre["biz_id"] == 99887766


def test_preupload_raises_after_all_cdns_fail(tmp_path):
    video = write_video(tmp_path)
    seen = []

    def handler(method, url, kwargs):
        seen.append(kwargs["params"]["upcdn"])
        return FakeResponse({"OK": 0, "message": "cdn unavailable"})

    with pytest.raises(client.BiliAPIError) as excinfo:
        client.preupload(FakeSession(handler), str(video))
    assert seen == ["bda2", "tx", "qn", "ws"]
    assert "cdn unavailable" in excinfo.value.message


# ==================== upos：URL 与三段式 ====================

def test_upos_url_joins_endpoint_and_uri():
    assert client._upos_url("//upos-sz-mirrorcos.bilivideo.com",
                            "upos://ugcupos/6f1c2d3e4a.mp4") == \
        "https://upos-sz-mirrorcos.bilivideo.com/ugcupos/6f1c2d3e4a.mp4"
    assert client._upos_url("upos-sz-mirror.bilivideo.com", "ugcupos/a.m4v") == \
        "https://upos-sz-mirror.bilivideo.com/ugcupos/a.m4v"
    assert client._upos_url("https://example.test/", "/ugcupos/b.mp4") == \
        "https://example.test/ugcupos/b.mp4"


def test_upload_chunks_three_stage_protocol(tmp_path):
    video = write_video(tmp_path, "a.mp4", size=10)
    pre = client.parse_preupload(dict(PREUPLOAD_OK))
    seen = []

    def handler(method, url, kwargs):
        seen.append((method, url, kwargs))
        if method == "POST" and "uploads" in url:
            return FakeResponse({"OK": 1, "upload_id": "UP-123"})
        if method == "PUT":
            number = kwargs["params"]["partNumber"]
            return FakeResponse({"OK": 1}, headers={"ETag": f'"etag-{number}"'})
        if method == "POST":
            return FakeResponse({"OK": 1})
        raise AssertionError(f"unexpected {method} {url}")

    progress = []
    result = client.upload_chunks(
        FakeSession(handler), pre, str(video), chunk_size=4,
        on_progress=lambda sent, total: progress.append((sent, total)))

    assert result == {"upload_id": "UP-123", "chunks": 3}
    # 1) 初始化：POST {url}?uploads&output=json + X-Upos-Auth
    init = seen[0]
    assert init[0] == "POST"
    assert init[1] == ("https://upos-sz-mirrorcos.bilivideo.com/ugcupos/6f1c2d3e4a.mp4"
                       "?uploads&output=json")
    assert init[2]["headers"] == {"X-Upos-Auth": "upos-auth-token"}
    # 2) 分片：partNumber 从 1 开始，body 就是分片字节
    parts = [call for call in seen if call[0] == "PUT"]
    assert [p[2]["params"] for p in parts] == [
        {"partNumber": 1, "uploadId": "UP-123"},
        {"partNumber": 2, "uploadId": "UP-123"},
        {"partNumber": 3, "uploadId": "UP-123"},
    ]
    assert [len(p[2]["data"]) for p in parts] == [4, 4, 2]
    assert all(p[2]["headers"]["X-Upos-Auth"] == "upos-auth-token" for p in parts)
    # 3) 合并：query 固定，body 是 {"parts": [{partNumber, eTag}]}
    finish = seen[-1]
    assert finish[0] == "POST"
    assert finish[2]["params"] == {
        "name": "a.mp4", "uploadId": "UP-123", "biz_id": 99887766,
        "output": "json", "profile": "ugcupos/bup",
    }
    assert finish[2]["json"] == {"parts": [
        {"partNumber": 1, "eTag": '"etag-1"'},
        {"partNumber": 2, "eTag": '"etag-2"'},
        {"partNumber": 3, "eTag": '"etag-3"'},
    ]}
    assert progress == [(4, 10), (8, 10), (10, 10)]


def test_upload_chunks_rejects_init_without_upload_id(tmp_path):
    video = write_video(tmp_path, "a.mp4", size=4)

    def handler(method, url, kwargs):
        return FakeResponse({"OK": 1})

    with pytest.raises(client.BiliAPIError) as excinfo:
        client.upload_chunks(FakeSession(handler), client.parse_preupload(dict(PREUPLOAD_OK)),
                             str(video))
    assert "upload_id" in excinfo.value.message


@pytest.mark.parametrize("finish_body, expected", [
    ({"OK": 0, "message": "commit failed"}, "commit failed"),
    ({"message": "no ok field"}, "OK=1"),
])
def test_upload_chunks_raises_when_merge_is_not_ok(tmp_path, finish_body, expected):
    video = write_video(tmp_path, "a.mp4", size=4)

    def handler(method, url, kwargs):
        if method == "POST" and "uploads" in url:
            return FakeResponse({"OK": 1, "upload_id": "UP-1"})
        if method == "PUT":
            return FakeResponse({"OK": 1}, headers={"ETag": '"e1"'})
        return FakeResponse(finish_body)

    with pytest.raises(client.BiliAPIError) as excinfo:
        client.upload_chunks(FakeSession(handler), client.parse_preupload(dict(PREUPLOAD_OK)),
                             str(video))
    assert expected in str(excinfo.value)


def test_part_etag_falls_back_to_hardcoded_value():
    """响应头与响应体都没 etag 时兜底返回 "etag"（biliup 同款），不返回空串。"""
    assert client._part_etag(FakeResponse({"OK": 1})) == "etag"
    assert client._part_etag(FakeResponse(None)) == "etag"


# ==================== 投稿 filename 与 add/v3 兜底 ====================

def test_archive_filename_uses_upos_basename_without_extension():
    assert client.archive_filename("upos://ugcupos/6f1c2d3e4a.mp4") == "6f1c2d3e4a"
    assert client.archive_filename("ugcupos/6f1c2d3e4a") == "6f1c2d3e4a"
    assert client.archive_filename("") == ""


def test_submit_archive_falls_back_to_legacy_add_on_404():
    seen = []

    def handler(method, url, kwargs):
        seen.append(url)
        if url.endswith("/x/vu/web/add/v3"):
            return FakeResponse(None, status_code=404, text="<html>404</html>")
        return FakeResponse({"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 111, "cid": 222}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}

    assert client.submit_archive(sess, {"title": "t"}) == {
        "bvid": "BV1xx411c7mD", "aid": 111, "cid": 222}
    assert seen == [
        "https://member.bilibili.com/x/vu/web/add/v3",
        "https://member.bilibili.com/x/vu/web/add",
    ]
    assert sess.calls[-1]["params"] == {"csrf": "jct-token"}


def test_submit_archive_falls_back_on_code_minus_one():
    seen = []

    def handler(method, url, kwargs):
        seen.append(url)
        if url.endswith("/x/vu/web/add/v3"):
            return FakeResponse({"code": -1, "message": "接口不存在"})
        return FakeResponse({"code": 0, "data": {"bvid": "BV1", "aid": 1, "cid": 2}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    assert client.submit_archive(sess, {"title": "t"})["bvid"] == "BV1"
    assert len(seen) == 2


def test_submit_archive_keeps_business_error_without_fallback():
    calls = []

    def handler(method, url, kwargs):
        calls.append(url)
        return FakeResponse({"code": 21070, "message": "稿件标题太短"})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    with pytest.raises(client.BiliAPIError) as excinfo:
        client.submit_archive(sess, {"title": "t"})
    assert excinfo.value.code == 21070
    assert len(calls) == 1, "业务错误不许用回退接口重投一次"


def test_submit_archive_scheduled_uses_legacy_add_first():
    """定时发布（dtime > 0）必须先走 add：add/v3 会静默忽略 dtime，导致变成立即发布。"""
    seen = []

    def handler(method, url, kwargs):
        seen.append(url)
        return FakeResponse({"code": 0, "data": {"bvid": "BV1", "aid": 1, "cid": 2}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    assert client.submit_archive(sess, {"title": "t", "dtime": 1797678000})["bvid"] == "BV1"
    assert seen == ["https://member.bilibili.com/x/vu/web/add"]
    assert sess.calls[0]["json"] == {"title": "t", "dtime": 1797678000}
    assert sess.calls[0]["params"] == {"csrf": "jct-token"}


def test_submit_archive_immediate_uses_add_v3_first():
    """立即发布（dtime = 0）保持已验证路径：add/v3 优先。"""
    seen = []

    def handler(method, url, kwargs):
        seen.append(url)
        return FakeResponse({"code": 0, "data": {"bvid": "BV1", "aid": 1, "cid": 2}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    client.submit_archive(sess, {"title": "t", "dtime": 0})
    assert seen == ["https://member.bilibili.com/x/vu/web/add/v3"]


def test_submit_archive_scheduled_falls_back_to_add_v3_on_code_minus_one():
    """定时路径下 add 返回 -1 才回退 add/v3，且回退请求仍带 dtime。"""
    seen = []

    def handler(method, url, kwargs):
        seen.append(url)
        if url.endswith("/x/vu/web/add"):
            return FakeResponse({"code": -1, "message": "接口不存在"})
        return FakeResponse({"code": 0, "data": {"bvid": "BV1", "aid": 1, "cid": 2}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    assert client.submit_archive(sess, {"title": "t", "dtime": 1797678000})["bvid"] == "BV1"
    assert seen == [
        "https://member.bilibili.com/x/vu/web/add",
        "https://member.bilibili.com/x/vu/web/add/v3",
    ]
    assert sess.calls[-1]["json"]["dtime"] == 1797678000


def _prepare_run_publish(monkeypatch, tmp_path, *, season_id=None):
    """run_publish 的离线环境：上传与投稿全是桩，返回写库记录列表。"""
    video = write_video(tmp_path, "Some Video [dQw4w9WgXcQ].mp4", size=6)
    record = SimpleNamespace(
        video_path=str(video), cover_path=None, title="耐克回不去了",
        summary="简介", tid=21, tags="耐克", timing=0, season_id=season_id)
    updates = []

    async def fake_load(publish_id):
        return record

    async def fake_update(publish_id, **fields):
        updates.append(fields)

    monkeypatch.setattr(publish_service, "load_publish", fake_load)
    monkeypatch.setattr(publish_service, "update_publish", fake_update)
    monkeypatch.setattr(publish_service, "bili_credentials", lambda: ("sessdata", "jct"))
    monkeypatch.setattr(publish_service, "bili_copyright", lambda: 2)
    monkeypatch.setattr(publish_service.client, "check_login", lambda sess: {})
    monkeypatch.setattr(publish_service.client, "preupload",
                        lambda sess, path: client.parse_preupload(dict(PREUPLOAD_OK)))
    monkeypatch.setattr(publish_service.client, "upload_chunks",
                        lambda sess, pre, path, **kwargs: {"upload_id": "UP", "chunks": 1})
    monkeypatch.setattr(publish_service.client, "submit_archive",
                        lambda sess, payload: {"bvid": "BV1xx411c7mD", "aid": 111, "cid": 222})
    return updates


def test_run_publish_sends_upos_filename_to_archive(monkeypatch, tmp_path):
    """编排层必须把 upos_uri 派生名当 videos[].filename，而不是原始视频文件名。"""
    updates = _prepare_run_publish(monkeypatch, tmp_path)
    captured = {}

    def fake_submit(sess, payload):
        captured.update(payload)
        return {"bvid": "BV1xx411c7mD", "aid": 111, "cid": 222}

    monkeypatch.setattr(publish_service.client, "submit_archive", fake_submit)

    asyncio.run(publish_service.run_publish("pid-1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    assert captured["videos"][0]["filename"] == "6f1c2d3e4a"
    assert captured["videos"][0]["cid"] == 99887766
    assert updates[-1]["status"] == "submitted"


def test_run_publish_always_adds_to_season_after_submit(monkeypatch, tmp_path):
    """投稿成功后只要带 season_id 就无条件补一次合集：定时路径的 add 会静默忽略该字段。"""
    updates = _prepare_run_publish(monkeypatch, tmp_path, season_id=2468)
    calls = []

    def fake_add(sess, aid, cid, season_id, title):
        calls.append((aid, cid, season_id, title))

    monkeypatch.setattr(publish_service.client, "add_to_season", fake_add)

    asyncio.run(publish_service.run_publish("pid-1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    assert calls == [(111, 222, 2468, "耐克回不去了")], "season_id 存在时必须带标题调用 add_to_season"
    assert updates[-1]["status"] == "submitted"
    assert "error_message" not in updates[-1]


def test_run_publish_keeps_submitted_when_add_to_season_fails(monkeypatch, tmp_path):
    """加入合集失败只写 error_message：status 仍为 submitted，投稿结果不推翻。"""
    updates = _prepare_run_publish(monkeypatch, tmp_path, season_id=2468)

    def fake_add(sess, aid, cid, season_id, title):
        raise client.BiliAPIError(20001, "合集不存在")

    monkeypatch.setattr(publish_service.client, "add_to_season", fake_add)

    asyncio.run(publish_service.run_publish("pid-1", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

    merged = {}
    for fields in updates:
        merged.update(fields)
    assert merged["status"] == "submitted"
    assert merged["bvid"] == "BV1xx411c7mD"
    assert "加入合集失败" in merged["error_message"]
    assert "20001" in merged["error_message"]


# ==================== 合集：取小节 ID + JSON body ====================

SEASON_DETAIL_OK = {"code": 0, "data": {
    "season": {"id": 2468}, "no_section": 1,
    "sections": {"sections": [{"id": 77, "type": 1}]},
}}


def _season_session(post_body):
    def handler(method, url, kwargs):
        if method == "GET":
            return FakeResponse(SEASON_DETAIL_OK)
        return FakeResponse(post_body)

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}
    return sess


def test_add_to_season_uses_first_section_id_and_json_body():
    """小节 ID 必须从合集详情里取；POST body 是 sectionId + episodes，csrf 放 query。"""
    sess = _season_session({"code": 0, "message": "0"})

    client.add_to_season(sess, 111, 222, 2468, "耐克回不去了")

    get_call, post_call = sess.calls
    assert get_call["method"] == "GET"
    assert get_call["url"] == "https://member.bilibili.com/x2/creative/web/season"
    assert get_call["params"] == {"id": 2468}

    assert post_call["method"] == "POST"
    assert post_call["url"] == ("https://member.bilibili.com/x2/creative/web/"
                                "season/section/episodes/add")
    assert post_call["params"] == {"csrf": "jct-token"}, "csrf 必须在 query 里"
    assert post_call["headers"]["Referer"] == \
        "https://member.bilibili.com/platform/upload-manager/ep"
    assert post_call["json"] == {
        "sectionId": 77,
        "episodes": [{
            "title": "耐克回不去了",
            "aid": 111,
            "cid": 222,
            "charging_pay": 0,
            "member_first": 0,
            "limited_free": False,
        }],
    }
    assert "csrf" not in post_call["json"]


def test_add_to_season_treats_code_20080_as_success():
    """20080 是「稿件已在该合集里」，重复调用必须当成功，不能再报失败。"""
    sess = _season_session({"code": 20080, "message": "该稿件已在该合集中"})

    client.add_to_season(sess, 111, 222, 2468, "耐克回不去了")   # 不抛即通过

    assert len(sess.calls) == 2


@pytest.mark.parametrize("sections", [{"sections": []}, {}, []])
def test_add_to_season_raises_when_season_has_no_section(sections):
    """sections 为空时报错说明无法加入：绝不传 0（传 0 会假成功）。"""
    def handler(method, url, kwargs):
        return FakeResponse({"code": 0, "data": {"sections": sections}})

    sess = FakeSession(handler)
    sess.cookies = {"bili_jct": "jct-token"}

    with pytest.raises(client.BiliAPIError) as excinfo:
        client.add_to_season(sess, 111, 222, 2468, "耐克回不去了")

    assert "小节" in excinfo.value.message
    assert [call["method"] for call in sess.calls] == ["GET"], "取不到小节就不该发 POST"


def test_add_to_season_raises_on_other_codes():
    """其余 code 原样抛 BiliAPIError，不吞、不改写成含糊文案。"""
    sess = _season_session({"code": 20001, "message": "合集不存在"})

    with pytest.raises(client.BiliAPIError) as excinfo:
        client.add_to_season(sess, 111, 222, 2468, "耐克回不去了")

    assert excinfo.value.code == 20001
    assert "合集不存在" in excinfo.value.user_message()
