"""发布接口的回归：分区/合集接口必须带 Cookie、上传中不许重复投稿、定时窗口校验。

全部离线：配置用内存替身（不读写开发配置），DB 用 conftest 注入的临时 sqlite，
`fetch_partitions` / `list_seasons` / 投稿相关调用全部 monkeypatch 挡住，不发起任何真实网络请求。
"""
import asyncio
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import publish as publish_api
from backend.database import AsyncSessionLocal, create_task, init_db, update_task
from backend.models import PublishRecord
from backend.publishing import service as publish_service


class _StubConfigManager:
    """只实现 get_all()，把真实 config.json 挡在测试之外。"""

    def __init__(self, bili: dict):
        self._bili = bili

    def get_all(self) -> dict:
        return {"bili": dict(self._bili)}


@pytest.fixture
def make_client(monkeypatch):
    def _make(bili: dict) -> TestClient:
        stub = _StubConfigManager(bili)
        # 接口层与编排层各持一个 config_manager 引用，两处都要换掉
        monkeypatch.setattr(publish_api, "config_manager", stub)
        monkeypatch.setattr(publish_service, "config_manager", stub)
        app = FastAPI()
        app.include_router(publish_api.router, prefix="/api")
        return TestClient(app)

    return _make


@pytest.fixture(autouse=True)
def no_bili_network(monkeypatch):
    """本模块一律不发起真实网络请求：B站 客户端各个出口全部换成断言。"""
    def forbid(*args, **kwargs):
        raise AssertionError("测试不允许发起真实网络请求")

    for name in ("check_login", "fetch_partitions", "upload_cover", "preupload",
                 "upload_chunks", "submit_archive", "list_seasons", "add_to_season"):
        monkeypatch.setattr(publish_api.client, name, forbid)


@pytest.fixture
def seeded_task(tmp_path):
    """一个 success 任务：有原版视频文件、文件名里带 11 位视频 ID。"""
    async def seed() -> str:
        await init_db()
        task_id = str(uuid.uuid4())
        video = tmp_path / "demo.mp4"
        video.write_bytes(b"\x00" * 64)
        await create_task(task_id, str(video),
                          original_filename="Demo Video [dQw4w9WgXcQ].mp4", status="success")
        await update_task(task_id, output_video_path=str(video))
        return task_id

    return asyncio.run(seed())


def test_partitions_without_cookie_returns_401(make_client, monkeypatch):
    """返修 1：无 Cookie 的分区请求必须 401，而不是拿裸 session 去换一个 -101。"""
    def forbidden(*args, **kwargs):
        raise AssertionError("未配置 Cookie 时不许发起任何网络请求")

    monkeypatch.setattr(publish_api.client, "fetch_partitions", forbidden)
    client = make_client({"enabled": False, "sessdata": "", "bili_jct": ""})

    res = client.get("/api/bili/partitions")
    assert res.status_code == 401, res.text
    assert "Cookie" in res.json()["detail"]


def test_submit_rejects_duplicate_while_uploading(make_client, tmp_path):
    """返修 2：已有 uploading 记录时同一 (task_id, crop_id) 必须 409，且不再建新记录。"""
    async def seed() -> str:
        await init_db()
        task_id = str(uuid.uuid4())
        video = tmp_path / "demo.mp4"
        video.write_bytes(b"\x00" * 64)
        await create_task(task_id, str(video),
                          original_filename="Demo Video [dQw4w9WgXcQ].mp4", status="success")
        await update_task(task_id, output_video_path=str(video))
        async with AsyncSessionLocal() as session:
            session.add(PublishRecord(
                publish_id=str(uuid.uuid4()), task_id=task_id, crop_id=None,
                video_path=str(video), title="上一次还没传完",
                status="uploading", progress=30))
            await session.commit()
        return task_id

    task_id = asyncio.run(seed())
    # 凭证用替身：校验顺序上凭证先过，才能走到幂等分支；这里不联网
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})

    res = client.post("/api/publish/submit", json={
        "task_id": task_id,
        "crop_id": None,
        "title": "重复投稿",
        "summary": "简介",
        "tags": "标签",
        "tid": 21,
    })
    assert res.status_code == 409, res.text
    assert "force" in res.json()["detail"]

    async def count_records() -> int:
        from sqlalchemy import func, select
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(func.count()).select_from(PublishRecord)
                .where(PublishRecord.task_id == task_id))
            return result.scalar()

    assert asyncio.run(count_records()) == 1, "409 之后不许再落一条新发布记录"


# ==================== P2：定时窗口 ====================

def _submit_body(task_id: str, timing: str | None = None) -> dict:
    body = {
        "task_id": task_id,
        "crop_id": None,
        "title": "定时投稿",
        "summary": "简介",
        "tags": "标签",
        "tid": 21,
    }
    if timing is not None:
        body["timing"] = timing
    return body


def test_submit_rejects_timing_earlier_than_two_hours(make_client, seeded_task):
    """+1 小时 → 400，且说明「2 小时」规则；校验在网络请求之前完成。"""
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})
    timing = (datetime.now() + timedelta(hours=1)).isoformat()

    res = client.post("/api/publish/submit", json=_submit_body(seeded_task, timing))
    assert res.status_code == 400, res.text
    assert "2 小时" in res.json()["detail"]


def test_submit_rejects_timing_later_than_fifteen_days(make_client, seeded_task):
    """+16 天 → 400，且说明「15 天」规则。"""
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})
    timing = (datetime.now() + timedelta(days=16)).isoformat()

    res = client.post("/api/publish/submit", json=_submit_body(seeded_task, timing))
    assert res.status_code == 400, res.text
    assert "15 天" in res.json()["detail"]


# ==================== P2：合集 ====================

def test_seasons_without_cookie_returns_401(make_client):
    client = make_client({"enabled": False, "sessdata": "", "bili_jct": ""})

    res = client.get("/api/bili/seasons")
    assert res.status_code == 401, res.text
    assert "Cookie" in res.json()["detail"]


def test_seasons_with_cookie_returns_list(make_client, monkeypatch):
    expected = [{"season_id": 2468, "title": "体育商业", "video_count": 12}]
    monkeypatch.setattr(publish_api.client, "list_seasons", lambda sess: list(expected))
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})

    res = client.get("/api/bili/seasons")
    assert res.status_code == 200, res.text
    assert res.json() == expected


# ==================== P2：响应补字段 ====================

def test_publish_record_exposes_timing_season_and_video_path(make_client, seeded_task):
    timing = datetime(2026, 12, 19, 19, 0, 0)

    async def seed_record() -> None:
        async with AsyncSessionLocal() as session:
            session.add(PublishRecord(
                publish_id=str(uuid.uuid4()), task_id=seeded_task, crop_id=None,
                video_path="/fake/demo.mp4", title="定时投稿", timing=timing,
                season_id=2468, status="submitted", progress=100, bvid="BV1xx411c7mD"))
            await session.commit()

    asyncio.run(seed_record())
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})

    res = client.get(f"/api/publish/by-task/{seeded_task}")
    assert res.status_code == 200, res.text
    record = res.json()["publishes"][0]
    assert record["timing"] == timing.isoformat()
    assert record["season_id"] == 2468
    assert record["video_path"] == "/fake/demo.mp4"


# ==================== A2：自动归档字段贯通 ====================

def test_submit_passes_auto_archive_to_run_publish(make_client, seeded_task, monkeypatch):
    """POST /publish/submit 的 auto_archive 必须原样传给后台 run_publish。"""
    seen = []

    async def noop():
        return None

    def fake_run(*args, **kwargs):
        seen.append(kwargs)
        return noop()

    monkeypatch.setattr(publish_api, "run_publish", fake_run)
    client = make_client({"sessdata": "fake-sessdata", "bili_jct": "fake-jct"})

    res = client.post("/api/publish/submit",
                      json={**_submit_body(seeded_task), "auto_archive": True})

    assert res.status_code == 200, res.text
    assert seen, "submit 必须起后台 run_publish"
    assert seen[0]["auto_archive"] is True

