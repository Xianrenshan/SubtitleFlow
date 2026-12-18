"""投稿后自动归档（阶段 A2）：run_publish 的贯通、失败不推翻投稿、已归档不重复归档。

全部离线：B站 客户端与归档函数都是桩，不发起网络请求、不移动任何真实目录；
不依赖 DB（load_publish / update_publish / get_task 全部替换为内存记录）。
"""
import asyncio
from datetime import datetime
from types import SimpleNamespace

from backend.publishing import service as publish_service
from backend.utils.archive_service import ArchiveError


def _prepare(monkeypatch, tmp_path, *, archived_at=None, archive_error=None):
    """run_publish 的离线环境：返回 (写库记录列表, archive_task 收到的 task_id 列表)。"""
    video = tmp_path / "Some Video [dQw4w9WgXcQ].mp4"
    video.write_bytes(b"\x00" * 64)
    record = SimpleNamespace(
        task_id="task-1", video_path=str(video), cover_path=None, title="耐克回不去了",
        summary="简介", tid=21, tags="耐克", timing=0, season_id=None)
    updates = []
    archived = []

    async def fake_load(publish_id):
        return record

    async def fake_update(publish_id, **fields):
        updates.append(fields)

    async def fake_get_task(task_id):
        return SimpleNamespace(task_id=task_id, archived_at=archived_at)

    async def fake_archive(task_id):
        if archive_error:
            raise ArchiveError(archive_error)
        archived.append(task_id)

    monkeypatch.setattr(publish_service, "load_publish", fake_load)
    monkeypatch.setattr(publish_service, "update_publish", fake_update)
    monkeypatch.setattr(publish_service, "get_task", fake_get_task)
    monkeypatch.setattr(publish_service, "bili_credentials", lambda: ("sessdata", "jct"))
    monkeypatch.setattr(publish_service, "bili_copyright", lambda: 1)
    monkeypatch.setattr(publish_service.client, "check_login", lambda sess: {})
    monkeypatch.setattr(publish_service.client, "preupload",
                        lambda sess, path: {"upos_uri": "n123/abc.mp4", "biz_id": 99887766})
    monkeypatch.setattr(publish_service.client, "upload_chunks",
                        lambda sess, pre, path, **kwargs: {})
    monkeypatch.setattr(publish_service.client, "submit_archive",
                        lambda sess, payload: {"bvid": "BV1xx411c7mD", "aid": 111, "cid": 222})
    monkeypatch.setattr(publish_service.archive_service, "archive_task", fake_archive)
    return updates, archived


def _merged(updates):
    merged = {}
    for fields in updates:
        merged.update(fields)
    return merged


def test_auto_archive_called_after_submit(monkeypatch, tmp_path):
    """auto_archive=True：投稿写库 submitted 之后调用 archive_task(task_id)。"""
    updates, archived = _prepare(monkeypatch, tmp_path)

    asyncio.run(publish_service.run_publish(
        "pid-1", "", copyright=1, auto_archive=True))

    assert archived == ["task-1"], "投稿成功且勾选自动归档时必须调用归档"
    merged = _merged(updates)
    assert merged["status"] == "submitted"
    assert merged["bvid"] == "BV1xx411c7mD"


def test_auto_archive_off_by_default(monkeypatch, tmp_path):
    """默认不归档：老调用方式（不传 auto_archive）行为不变。"""
    updates, archived = _prepare(monkeypatch, tmp_path)

    asyncio.run(publish_service.run_publish("pid-1", "", copyright=1))

    assert archived == []
    assert _merged(updates)["status"] == "submitted"


def test_auto_archive_failure_keeps_submitted(monkeypatch, tmp_path):
    """归档失败只写 error_message：status 仍为 submitted，投稿结果不推翻。"""
    updates, archived = _prepare(monkeypatch, tmp_path,
                                 archive_error="归档目录已存在残留: /x/task-1")

    asyncio.run(publish_service.run_publish(
        "pid-1", "", copyright=1, auto_archive=True))

    assert archived == []
    merged = _merged(updates)
    assert merged["status"] == "submitted"
    assert merged["bvid"] == "BV1xx411c7mD"
    assert "自动归档失败" in merged["error_message"]
    assert "残留" in merged["error_message"]


def test_auto_archive_skips_already_archived_task(monkeypatch, tmp_path):
    """任务已归档时不再调用归档，也不写 error_message。"""
    updates, archived = _prepare(monkeypatch, tmp_path, archived_at=datetime(2026, 12, 18))

    asyncio.run(publish_service.run_publish(
        "pid-1", "", copyright=1, auto_archive=True))

    assert archived == []
    merged = _merged(updates)
    assert merged["status"] == "submitted"
    assert merged["error_message"] is None
