"""批量发布 D1：草稿持久化、读优先级合并、活跃投稿列表、取消标记与分片循环中止。

全离线：临时 DB（conftest 注入）、临时 output 目录、B站 客户端全部打桩。
"""
import asyncio
import json
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from backend.api import publish as publish_api
from backend.config import backend_config
from backend.database import AsyncSessionLocal, create_task, init_db, update_task
from backend.models import PublishRecord
from backend.publishing import service as publish_service
from backend.publishing.draft import publish_json_path

FILENAME = "Demo Video [dQw4w9WgXcQ].mp4"

VALID_JSON_DRAFT = {
    "titles": ["原标题一", "原标题二", "原标题三"],
    "summary": "来自 _publish.json 的简介",
    "ads": [{"start": "00:01:00,000", "end": "00:02:00,000",
             "type": "硬广", "action": "delete", "note": "删掉"}],
    "tags_suggest": ["耐克", "姆巴佩"],
}


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    """把产物目录指到临时目录，绝不读写真实 output/。"""
    monkeypatch.setattr(backend_config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(backend_config, "ARCHIVE_DIR", tmp_path / "output_archive")


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api")
    return TestClient(app)


def _seed_task(tmp_path, *, archived: bool = False, filename: str = FILENAME) -> str:
    async def seed() -> str:
        await init_db()
        task_id = str(uuid.uuid4())
        video = tmp_path / f"{task_id}.mp4"
        video.write_bytes(b"\x00" * 16)
        await create_task(task_id, str(video), original_filename=filename, status="success")
        await update_task(task_id, output_video_path=str(video))
        if archived:
            await update_task(task_id, archived_at=datetime.utcnow())
        return task_id

    return asyncio.run(seed())


def _write_publish_json(task_id: str, data: dict, filename: str = FILENAME) -> None:
    path = publish_json_path(task_id, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _add_publish_record(task_id: str, *, status: str, publish_id: str | None = None,
                        title: str = "投稿标题", progress: int = 10,
                        bvid: str | None = None) -> str:
    publish_id = publish_id or str(uuid.uuid4())

    async def add() -> None:
        await init_db()
        async with AsyncSessionLocal() as session:
            session.add(PublishRecord(
                publish_id=publish_id, task_id=task_id, crop_id=None,
                video_path="/fake/video.mp4", title=title, status=status,
                progress=progress, bvid=bvid))
            await session.commit()

    asyncio.run(add())
    return publish_id


def _record_status(publish_id: str) -> str | None:
    async def query() -> str | None:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(PublishRecord).where(PublishRecord.publish_id == publish_id))
            record = result.scalar_one_or_none()
            return record.status if record else None

    return asyncio.run(query())


# ==================== 草稿 PUT / GET 与读优先级 ====================

def test_put_then_get_reads_saved_draft_and_partial_update_keeps_old_values(client, tmp_path):
    task_id = _seed_task(tmp_path)

    res = client.put(f"/api/publish/draft/{task_id}", json={
        "title": "改后的标题",
        "summary": "改后的简介",
        "tags": ["耐克", "体育商业"],
        "tid": 21,
        "copyright": 2,
        "source": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "crop_id": None,
        "timing": "2026-12-25 19:00:00",
        "season_id": 0,
        "auto_archive": True,
    })
    assert res.status_code == 200, res.text

    data = client.get(f"/api/publish/draft/{task_id}").json()
    assert data["draft_source"] == "saved"
    assert data["has_draft"] is True
    draft = data["draft"]
    assert draft["title"] == "改后的标题"
    assert draft["summary"] == "改后的简介"
    assert draft["tags"] == ["耐克", "体育商业"]
    assert draft["tid"] == 21
    assert draft["copyright"] == 2
    assert draft["source"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert draft["timing"] == "2026-12-25 19:00:00"
    assert draft["season_id"] == 0
    assert draft["auto_archive"] is True

    # 只更新出现的键：未出现的键保持原值
    res = client.put(f"/api/publish/draft/{task_id}", json={"title": "只改标题"})
    assert res.status_code == 200, res.text
    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["title"] == "只改标题"
    assert draft["summary"] == "改后的简介"
    assert draft["tags"] == ["耐克", "体育商业"]
    assert draft["tid"] == 21


def test_get_draft_source_file_when_only_publish_json(client, tmp_path):
    task_id = _seed_task(tmp_path)
    _write_publish_json(task_id, VALID_JSON_DRAFT)

    data = client.get(f"/api/publish/draft/{task_id}").json()
    assert data["draft_source"] == "file"
    assert data["has_draft"] is True
    assert data["draft"]["titles"] == VALID_JSON_DRAFT["titles"]
    assert data["draft"]["summary"] == VALID_JSON_DRAFT["summary"]
    assert data["draft"]["tags_suggest"] == VALID_JSON_DRAFT["tags_suggest"]


def test_get_draft_source_none_when_no_draft_and_no_json(client, tmp_path):
    task_id = _seed_task(tmp_path)

    data = client.get(f"/api/publish/draft/{task_id}").json()
    assert data["draft_source"] == "none"
    assert data["has_draft"] is False
    assert data["draft"] is None


def test_saved_partial_draft_merges_with_publish_json(client, tmp_path):
    task_id = _seed_task(tmp_path)
    _write_publish_json(task_id, VALID_JSON_DRAFT)

    res = client.put(f"/api/publish/draft/{task_id}", json={"title": "只保存标题"})
    assert res.status_code == 200, res.text

    data = client.get(f"/api/publish/draft/{task_id}").json()
    assert data["draft_source"] == "saved"
    draft = data["draft"]
    assert draft["title"] == "只保存标题"
    # 未填字段仍取 json 的值
    assert draft["titles"] == VALID_JSON_DRAFT["titles"]
    assert draft["summary"] == VALID_JSON_DRAFT["summary"]
    assert draft["ads"] == VALID_JSON_DRAFT["ads"]
    assert draft["tags_suggest"] == VALID_JSON_DRAFT["tags_suggest"]
    assert draft["tags"] == VALID_JSON_DRAFT["tags_suggest"]

    # 草稿保存 tags 后覆盖 json 的 tags_suggest，其余字段继续由 json 兜底
    res = client.put(f"/api/publish/draft/{task_id}", json={"tags": ["新标签"]})
    assert res.status_code == 200, res.text
    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["tags"] == ["新标签"]
    assert draft["tags_suggest"] == ["新标签"]
    assert draft["summary"] == VALID_JSON_DRAFT["summary"]


def test_merge_tid_and_season_id_priority(client, tmp_path):
    task_id = _seed_task(tmp_path)
    _write_publish_json(task_id, {**VALID_JSON_DRAFT, "tid": 160, "season_id": 456})

    # 只有 json：带上 json 推荐的 tid / season_id
    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["tid"] == 160
    assert draft["season_id"] == 456

    # 草稿保存的 tid / season_id 覆盖 json
    res = client.put(f"/api/publish/draft/{task_id}",
                     json={"tid": 21, "season_id": 789})
    assert res.status_code == 200, res.text
    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["tid"] == 21
    assert draft["season_id"] == 789

    # 草稿显式存 season_id=0（不进合集）时也覆盖 json 推荐值
    res = client.put(f"/api/publish/draft/{task_id}", json={"season_id": 0})
    assert res.status_code == 200, res.text
    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["season_id"] == 0


def test_merge_omits_tid_and_season_id_when_neither_has_them(client, tmp_path):
    task_id = _seed_task(tmp_path)
    _write_publish_json(task_id, VALID_JSON_DRAFT)
    res = client.put(f"/api/publish/draft/{task_id}", json={"title": "只保存标题"})
    assert res.status_code == 200, res.text

    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert "tid" not in draft
    assert "season_id" not in draft


def test_merge_normalizes_json_numeric_string_tid(client, tmp_path):
    task_id = _seed_task(tmp_path)
    _write_publish_json(task_id, {**VALID_JSON_DRAFT, "tid": "160", "season_id": "456"})

    draft = client.get(f"/api/publish/draft/{task_id}").json()["draft"]
    assert draft["tid"] == 160
    assert draft["season_id"] == 456


@pytest.mark.parametrize("payload, field", [
    ({"tags": []}, "tags"),
    ({"tags": [f"标签{i}" for i in range(11)]}, "tags"),
    ({"tags": ["长" * 21 for _ in range(10)]}, "tags"),
    ({"timing": "2026-12-25 19:00"}, "timing"),
    ({"timing": "2026-13-40 25:61:61"}, "timing"),
    ({"copyright": 3}, "copyright"),
    ({"tid": -1}, "tid"),
    ({"title": "x" * 81}, "title"),
    ({"summary": ""}, "summary"),
    ({"titles": ["只有一条"]}, "titles"),
])
def test_put_rejects_invalid_fields(client, tmp_path, payload, field):
    task_id = _seed_task(tmp_path)

    res = client.put(f"/api/publish/draft/{task_id}", json=payload)
    assert res.status_code == 422, res.text
    assert field in str(res.json()["detail"])


def test_put_archived_task_returns_409(client, tmp_path):
    task_id = _seed_task(tmp_path, archived=True)

    res = client.put(f"/api/publish/draft/{task_id}", json={"title": "改标题"})
    assert res.status_code == 409, res.text
    assert "已归档" in res.json()["detail"]


# ==================== 活跃投稿列表 ====================

def test_active_lists_only_uploading_and_submitting(client, tmp_path):
    async def clear() -> None:
        await init_db()
        async with AsyncSessionLocal() as session:
            await session.execute(delete(PublishRecord))
            await session.commit()

    asyncio.run(clear())
    assert client.get("/api/publish/active").json() == []

    task_id = _seed_task(tmp_path)
    uploading_id = _add_publish_record(task_id, status="uploading", progress=30)
    submitting_id = _add_publish_record(task_id, status="submitting", progress=90)
    _add_publish_record(task_id, status="submitted", progress=100, bvid="BV1submitted")
    _add_publish_record(task_id, status="published", progress=100, bvid="BV1published")
    _add_publish_record(task_id, status="failed", progress=10)

    res = client.get("/api/publish/active")
    assert res.status_code == 200, res.text
    items = res.json()
    assert {item["publish_id"] for item in items} == {uploading_id, submitting_id}
    assert {item["status"] for item in items} == {"uploading", "submitting"}
    for item in items:
        assert item["task_id"] == task_id
        assert item["task_title"] == FILENAME
        assert "progress" in item and "bvid" in item


# ==================== DELETE 取消 ====================

def test_delete_cancels_uploading_and_rejects_submitted(client, tmp_path):
    task_id = _seed_task(tmp_path)
    uploading_id = _add_publish_record(task_id, status="uploading", progress=20)
    submitting_id = _add_publish_record(task_id, status="submitting", progress=90)
    submitted_id = _add_publish_record(task_id, status="submitted", progress=100,
                                       bvid="BV1submitted")

    res = client.delete(f"/api/publish/{uploading_id}")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelled"
    assert _record_status(uploading_id) == "cancelled"
    assert publish_service.is_cancelled(uploading_id) is True
    publish_service.clear_cancelled(uploading_id)

    res = client.delete(f"/api/publish/{submitting_id}")
    assert res.status_code == 200, res.text
    assert _record_status(submitting_id) == "cancelled"
    publish_service.clear_cancelled(submitting_id)

    res = client.delete(f"/api/publish/{submitted_id}")
    assert res.status_code == 409, res.text
    assert "已提交" in res.json()["detail"]
    assert "B 站" in res.json()["detail"]
    assert _record_status(submitted_id) == "submitted"

    assert client.delete(f"/api/publish/{uuid.uuid4()}").status_code == 404


# ==================== service：分片循环中检测取消 ====================

def test_run_publish_stops_without_submit_when_cancelled_during_chunks(monkeypatch, tmp_path):
    video = tmp_path / "Some Video [dQw4w9WgXcQ].mp4"
    video.write_bytes(b"\x00" * 32)
    record = SimpleNamespace(
        task_id="task-cancel", video_path=str(video), cover_path=None,
        title="耐克回不去了", summary="简介", tid=21, tags="耐克",
        timing=0, season_id=None, status="uploading")
    updates = []
    submitted = []

    async def fake_load(publish_id):
        return record

    async def fake_update(publish_id, **fields):
        updates.append(fields)

    monkeypatch.setattr(publish_service, "load_publish", fake_load)
    monkeypatch.setattr(publish_service, "update_publish", fake_update)
    monkeypatch.setattr(publish_service, "bili_credentials", lambda: ("sessdata", "jct"))
    monkeypatch.setattr(publish_service, "bili_copyright", lambda: 1)
    monkeypatch.setattr(publish_service.client, "check_login", lambda sess: {})
    monkeypatch.setattr(publish_service.client, "preupload",
                        lambda sess, path: {"upos_uri": "n123/abc.mp4", "biz_id": 99887766})

    def fake_upload_chunks(sess, pre, path, *, chunk_size=0, on_progress=None,
                           should_cancel=None):
        # 模拟第 1 片后用户取消：PublishRecord 已被置 cancelled，进度回调在片间触发
        record.status = "cancelled"
        if on_progress:
            on_progress(1, 2)
        if should_cancel and should_cancel():
            raise publish_service.client.UploadCancelled("cancelled")
        return {"upload_id": "UP-1", "chunks": 2}

    def fake_submit_archive(sess, payload):
        submitted.append(payload)
        return {"bvid": "BV1xx411c7mD", "aid": 111, "cid": 222}

    monkeypatch.setattr(publish_service.client, "upload_chunks", fake_upload_chunks)
    monkeypatch.setattr(publish_service.client, "submit_archive", fake_submit_archive)

    asyncio.run(publish_service.run_publish("pid-cancel", ""))

    assert submitted == [], "已取消后不许调用 submit_archive"
    assert not any(fields.get("status") == "failed" for fields in updates)
    assert any(fields.get("status") == "cancelled" for fields in updates)


# ==================== 迁移幂等 ====================

def test_init_db_creates_publish_drafts_idempotently():
    async def scenario():
        await init_db()
        await init_db()
        from sqlalchemy import text
        async with AsyncSessionLocal() as session:
            result = await session.execute(text("PRAGMA table_info(publish_drafts)"))
            return [row[1] for row in result.fetchall()]

    columns = asyncio.run(scenario())
    assert set(columns) >= {
        "task_id", "title", "summary", "tags", "tid", "copyright", "source",
        "crop_id", "timing", "season_id", "auto_archive", "updated_at",
    }
