"""发布队列后置化 E1：建批次、worker 串行、幂等、停止、重启恢复、pending 活跃展示。

全离线：临时 DB（conftest）、临时产物目录、run_publish 全部 monkeypatch，不发起任何真实投稿。
"""
import asyncio
import uuid
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from backend.api import publish as publish_api
from backend.config import backend_config
from backend.database import AsyncSessionLocal, create_task, init_db, update_task
from backend.models import PublishBatch, PublishDraft, PublishRecord, TaskDB
from backend.publishing import queue_worker
from backend.publishing.service import update_publish

FILENAME = "Demo Video [dQw4w9WgXcQ].mp4"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(backend_config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(backend_config, "ARCHIVE_DIR", tmp_path / "output_archive")

    async def clear():
        await init_db()
        async with AsyncSessionLocal() as session:
            for model in (PublishRecord, PublishBatch, PublishDraft, TaskDB):
                await session.execute(delete(model))
            await session.commit()

    asyncio.run(clear())
    queue_worker.reset_worker()
    yield tmp_path
    queue_worker.reset_worker()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api")
    return TestClient(app)


async def _seed_task(tmp_path, *, status="success", archived=False, has_video=True) -> str:
    task_id = str(uuid.uuid4())
    video = tmp_path / f"{task_id}.mp4"
    if has_video:
        video.write_bytes(b"\x00" * 16)
    await create_task(task_id, str(video), original_filename=FILENAME, status=status)
    await update_task(task_id, output_video_path=str(video) if has_video else None)
    if archived:
        await update_task(task_id, archived_at=datetime.utcnow())
    return task_id


async def _save_draft(client, task_id: str, **fields) -> None:
    body = {"title": f"标题-{task_id[:6]}", "summary": "简介",
            "tags": ["标签一", "标签二"], "tid": 21, "copyright": 1}
    body.update(fields)
    res = client.put(f"/api/publish/draft/{task_id}", json=body)
    assert res.status_code == 200, res.text


async def _record_of(publish_id: str) -> PublishRecord | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord).where(PublishRecord.publish_id == publish_id))
        return result.scalar_one_or_none()


async def _batch_of(batch_id: str) -> PublishBatch | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishBatch).where(PublishBatch.batch_id == batch_id))
        return result.scalar_one_or_none()


# ==================== 建批次 ====================


def test_create_batch_queues_valid_items_and_skips_invalid(client, isolated_env):
    tmp_path = isolated_env

    async def scenario():
        good1 = await _seed_task(tmp_path)
        good2 = await _seed_task(tmp_path)
        failed = await _seed_task(tmp_path, status="failed")
        archived = await _seed_task(tmp_path, archived=True)
        no_video = await _seed_task(tmp_path, has_video=False)
        await _save_draft(client, good1, title="第一条", copyright=1, season_id=123)
        await _save_draft(client, good2, title="第二条", copyright=1)
        return good1, good2, failed, archived, no_video

    good1, good2, failed, archived, no_video = asyncio.run(scenario())

    res = client.post("/api/publish/batch", json={
        "task_ids": [good1, failed, good2, archived, no_video],
        "auto_archive_all": True,
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["queued"] == 2
    batch_id = data["batch_id"]

    skipped_ids = {item["task_id"] for item in data["skipped"]}
    assert skipped_ids == {failed, archived, no_video}
    for item in data["skipped"]:
        assert item["reason"]
        assert item["filename"] == FILENAME

    async def verify():
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(PublishRecord)
                .where(PublishRecord.batch_id == batch_id)
                .order_by(PublishRecord.batch_seq.asc()))
            records = list(result.scalars().all())
        batch = await _batch_of(batch_id)
        return records, batch

    records, batch = asyncio.run(verify())
    assert [r.batch_seq for r in records] == [1, 2]
    assert [r.task_id for r in records] == [good1, good2]
    assert all(r.status == "pending" for r in records)
    assert [r.title for r in records] == ["第一条", "第二条"]
    assert records[0].season_id == 123
    assert records[0].copyright == 1
    assert records[0].tags == "标签一,标签二"
    assert records[0].source  # 从文件名推导的转载来源快照
    assert batch.status == "running"
    assert batch.total == 2
    assert batch.auto_archive_all is True

    # 排队后改草稿不影响已入队快照
    client.put(f"/api/publish/draft/{good1}", json={"title": "改后的标题"})
    record = asyncio.run(_record_of(records[0].publish_id))
    assert record.title == "第一条"

    detail = client.get(f"/api/publish/batch/{batch_id}").json()
    assert detail["batch_id"] == batch_id
    assert detail["status"] == "running"
    assert len(detail["items"]) == 2
    assert detail["items"][0]["filename"] == FILENAME
    assert detail["items"][0]["status"] == "pending"

    active = client.get("/api/publish/batch/active").json()
    assert [b["batch_id"] for b in active] == [batch_id]


# ==================== worker 串行 ====================


def test_worker_runs_pending_items_serially(client, isolated_env, monkeypatch):
    tmp_path = isolated_env

    async def seed():
        t1 = await _seed_task(tmp_path)
        t2 = await _seed_task(tmp_path)
        await _save_draft(client, t1, title="A")
        await _save_draft(client, t2, title="B")
        return t1, t2

    t1, t2 = asyncio.run(seed())
    res = client.post("/api/publish/batch", json={"task_ids": [t1, t2]})
    batch_id = res.json()["batch_id"]

    async def fetch_ids():
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(PublishRecord.publish_id)
                .where(PublishRecord.batch_id == batch_id)
                .order_by(PublishRecord.batch_seq.asc()))
            return [row for row in result.scalars().all()]

    p1, p2 = asyncio.run(fetch_ids())

    async def scenario():
        loop = asyncio.get_running_loop()
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()
        order = []
        active = 0
        max_active = 0

        async def fake_run(publish_id, source, copyright=None, auto_archive=False):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            order.append(publish_id)
            if publish_id == p1:
                first_started.set()
                await release_first.wait()
            else:
                second_started.set()
            await update_publish(publish_id, status="submitted", progress=100, bvid="BV1test")
            active -= 1

        monkeypatch.setattr(queue_worker, "run_publish", fake_run)
        task = asyncio.create_task(queue_worker.publish_queue_loop())
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert order == [p1], "第一条未结束时不能开始第二条"
        assert not second_started.is_set()
        assert max_active == 1

        release_first.set()
        await asyncio.wait_for(second_started.wait(), timeout=2)
        assert order == [p1, p2]
        assert max_active == 1

        for _ in range(100):
            batch = await _batch_of(batch_id)
            if batch.status == "done":
                break
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return await _batch_of(batch_id), await _record_of(p1), await _record_of(p2)

    batch, r1, r2 = asyncio.run(scenario())
    assert batch.status == "done"
    assert r1.status == "submitted"
    assert r2.status == "submitted"


# ==================== 幂等 ====================


def test_worker_cancels_item_already_submitted_without_running(client, isolated_env, monkeypatch):
    tmp_path = isolated_env

    async def seed():
        task_id = await _seed_task(tmp_path)
        await _save_draft(client, task_id, title="重复")
        async with AsyncSessionLocal() as session:
            session.add(PublishRecord(
                publish_id=str(uuid.uuid4()), task_id=task_id, crop_id=None,
                video_path="/fake/old.mp4", title="之前已投稿", status="submitted",
                progress=100, bvid="BV1old"))
            await session.commit()
        return task_id

    task_id = asyncio.run(seed())
    res = client.post("/api/publish/batch", json={"task_ids": [task_id]})
    batch_id = res.json()["batch_id"]

    async def fetch_pending():
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(PublishRecord).where(PublishRecord.batch_id == batch_id))
            return result.scalar_one()

    pending_id = asyncio.run(fetch_pending()).publish_id
    called = []

    async def fake_run(*args, **kwargs):
        called.append((args, kwargs))

    monkeypatch.setattr(queue_worker, "run_publish", fake_run)

    async def scenario():
        acted = await queue_worker._process_one()
        assert acted is True
        record = await _record_of(pending_id)
        batch = await _batch_of(batch_id)
        return record, batch

    record, batch = asyncio.run(scenario())
    assert called == [], "已投稿过的条目不许调用 run_publish"
    assert record.status == "cancelled"
    assert record.error_message == "已投稿过，跳过"
    assert batch.status == "running" and batch.stop_requested is False


# ==================== 停止 ====================


def test_stop_batch_cancels_remaining_pending(client, isolated_env, monkeypatch):
    tmp_path = isolated_env

    async def seed():
        t1 = await _seed_task(tmp_path)
        t2 = await _seed_task(tmp_path)
        await _save_draft(client, t1, title="A")
        await _save_draft(client, t2, title="B")
        return t1, t2

    t1, t2 = asyncio.run(seed())
    batch_id = client.post("/api/publish/batch",
                           json={"task_ids": [t1, t2]}).json()["batch_id"]

    res = client.post(f"/api/publish/batch/{batch_id}/stop")
    assert res.status_code == 200, res.text
    assert res.json()["stop_requested"] is True

    called = []

    async def fake_run(*args, **kwargs):
        called.append((args, kwargs))

    monkeypatch.setattr(queue_worker, "run_publish", fake_run)

    async def scenario():
        acted = await queue_worker._process_one()
        assert acted is True
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(PublishRecord).where(PublishRecord.batch_id == batch_id))
            records = list(result.scalars().all())
        batch = await _batch_of(batch_id)
        return records, batch

    records, batch = asyncio.run(scenario())
    assert called == []
    assert all(r.status == "cancelled" for r in records)
    assert batch.status == "stopped"
    assert batch.stop_requested is True


# ==================== 重启恢复 ====================


def test_recover_publish_queue_marks_interrupted_and_requeues_batches():
    async def scenario():
        await init_db()
        now = datetime.utcnow()
        async with AsyncSessionLocal() as session:
            session.add_all([
                PublishRecord(publish_id="p-up", task_id="t1", video_path="/x.mp4",
                              title="上传中", status="uploading", progress=30,
                              created_at=now, updated_at=now),
                PublishRecord(publish_id="p-sub", task_id="t2", video_path="/x.mp4",
                              title="提交中", status="submitting", progress=90,
                              created_at=now, updated_at=now),
                PublishRecord(publish_id="p-pend", task_id="t3", video_path="/x.mp4",
                              title="排队", status="pending", progress=0,
                              created_at=now, updated_at=now),
                PublishBatch(batch_id="b-run", status="running", total=1,
                             created_at=now, updated_at=now),
                PublishBatch(batch_id="b-queued", status="queued", total=1,
                             created_at=now, updated_at=now),
            ])
            await session.commit()

        await queue_worker.recover_publish_queue()

        r_up = await _record_of("p-up")
        r_sub = await _record_of("p-sub")
        r_pend = await _record_of("p-pend")
        b_run = await _batch_of("b-run")
        b_queued = await _batch_of("b-queued")
        return r_up, r_sub, r_pend, b_run, b_queued

    r_up, r_sub, r_pend, b_run, b_queued = asyncio.run(scenario())
    assert r_up.status == "failed"
    assert r_up.error_message == "服务重启中断"
    assert r_sub.status == "failed"
    assert r_sub.error_message == "服务重启中断"
    assert r_pend.status == "pending"
    assert b_run.status == "running"
    assert b_queued.status == "running"


# ==================== /active 含 pending ====================


def test_active_publish_list_includes_pending_with_zero_progress(client, isolated_env):
    tmp_path = isolated_env

    async def seed():
        task_id = await _seed_task(tmp_path)
        async with AsyncSessionLocal() as session:
            session.add_all([
                PublishRecord(publish_id="pid-pending", task_id=task_id, crop_id=None,
                              video_path="/fake.mp4", title="排队中", status="pending",
                              progress=55),
                PublishRecord(publish_id="pid-uploading", task_id=task_id, crop_id=None,
                              video_path="/fake.mp4", title="上传中", status="uploading",
                              progress=30),
                PublishRecord(publish_id="pid-done", task_id=task_id, crop_id=None,
                              video_path="/fake.mp4", title="已完成", status="submitted",
                              progress=100),
            ])
            await session.commit()
        return task_id

    asyncio.run(seed())
    res = client.get("/api/publish/active")
    assert res.status_code == 200, res.text
    items = {item["publish_id"]: item for item in res.json()}
    assert set(items) == {"pid-pending", "pid-uploading"}
    assert items["pid-pending"]["status"] == "pending"
    assert items["pid-pending"]["progress"] == 0
    assert items["pid-uploading"]["progress"] == 30


# ==================== 迁移幂等 ====================


def test_init_db_is_idempotent_for_publish_queue_columns():
    async def scenario():
        await init_db()
        await init_db()
        async with AsyncSessionLocal() as session:
            res = await session.execute(text("PRAGMA table_info(publishes)"))
            publish_columns = {row[1] for row in res.fetchall()}
            res = await session.execute(text("PRAGMA table_info(publish_batches)"))
            batch_columns = {row[1] for row in res.fetchall()}
        return publish_columns, batch_columns

    publish_columns, batch_columns = asyncio.run(scenario())
    assert {"batch_id", "batch_seq", "copyright", "source"} <= publish_columns
    assert {"batch_id", "status", "total", "stop_requested",
            "auto_archive_all", "created_at", "updated_at"} <= batch_columns
