"""任务归档 / 恢复：目录搬移、冲突改名、resolve 优先级、列表过滤、已归档访问拦截。

契约见 docs/archive-plan.md 与 docs/product-contracts.md「归档」。
全部离线：OUTPUT_DIR / ARCHIVE_DIR 全部指向 tmp_path，绝不对真实 output/ 做任何移动或删除；
DB 用 conftest 注入的临时 sqlite。端点直接以 TestClient 调用（不联网、不读真实配置）。
"""
import asyncio
import shutil
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend import database
from backend.api import cover as cover_api
from backend.api import crop as crop_api
from backend.api import download as download_api
from backend.api import history as history_api
from backend.api import publish as publish_api
from backend.api.history import list_tasks
from backend.config import backend_config
from backend.database import (
    AsyncSessionLocal, cancel_task, create_task, get_task, init_db, update_task,
)
from backend.models import PublishRecord
from backend.pipeline.artifacts import artifact_paths, resolve_task_dir
from backend.utils.archive_service import ArchiveError, archive_task, unarchive_task


@pytest.fixture(autouse=True)
def dirs(tmp_path, monkeypatch):
    """活跃/归档根都指到 tmp_path；真实 output/ 完全不参与。"""
    out, arc = tmp_path / "output", tmp_path / "output_archive"
    monkeypatch.setattr(backend_config, "OUTPUT_DIR", out)
    monkeypatch.setattr(backend_config, "ARCHIVE_DIR", arc)
    asyncio.run(init_db())
    return out, arc


def _seed_task(tmp_path, status="success", batch_id=None) -> str:
    tid = uuid.uuid4().hex
    asyncio.run(create_task(tid, str(tmp_path / "uploads" / f"{tid}.mp4"),
                            original_filename="demo.mp4", status=status, batch_id=batch_id))
    return tid


def _seed_dir(root, tid, filename="demo.srt", content="x"):
    (root / tid).mkdir(parents=True, exist_ok=True)
    (root / tid / filename).write_text(content, encoding="utf-8")


# ==================== 归档 ====================
def test_archive_moves_dir_and_sets_marker(dirs, tmp_path):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)

    asyncio.run(archive_task(tid))

    assert not (out / tid).exists(), "归档后活跃目录必须消失"
    assert (arc / tid / "demo.srt").read_text(encoding="utf-8") == "x"
    assert asyncio.run(get_task(tid)).archived_at is not None


def test_archive_missing_source_only_marks(dirs, tmp_path):
    """产物已被手动清理：只写标记，不报错（容错，归档列表里仍可直接删除）。"""
    out, arc = dirs
    tid = _seed_task(tmp_path)

    asyncio.run(archive_task(tid))

    assert not (arc / tid).exists()
    assert asyncio.run(get_task(tid)).archived_at is not None


def test_archive_rejects_when_target_exists(dirs, tmp_path):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)
    _seed_dir(arc, tid)

    with pytest.raises(ArchiveError) as exc:
        asyncio.run(archive_task(tid))
    assert "残留" in str(exc.value)
    assert (out / tid).exists(), "目标已存在时不得动源目录"
    assert asyncio.run(get_task(tid)).archived_at is None


def test_archive_rejects_already_archived_task(dirs, tmp_path):
    out, _ = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)
    asyncio.run(archive_task(tid))

    with pytest.raises(ArchiveError) as exc:
        asyncio.run(archive_task(tid))
    assert "已归档" in str(exc.value)


@pytest.mark.parametrize("status", ["uploading", "pending", "processing"])
def test_archive_rejects_running_task(dirs, tmp_path, status):
    out, arc = dirs
    tid = _seed_task(tmp_path, status=status)
    _seed_dir(out, tid)

    try:
        with pytest.raises(ArchiveError) as exc:
            asyncio.run(archive_task(tid))
        assert "正在运行" in str(exc.value)
        assert (out / tid).exists() and not (arc / tid).exists()
        assert asyncio.run(get_task(tid)).archived_at is None
    finally:
        asyncio.run(cancel_task(tid))  # 别给共享临时库留 pending 残留


def test_archive_rejects_task_being_published(dirs, tmp_path):
    out, _ = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)

    async def seed_record():
        async with AsyncSessionLocal() as session:
            session.add(PublishRecord(
                publish_id=str(uuid.uuid4()), task_id=tid, crop_id=None,
                video_path=str(out / tid / "demo.srt"), title="正在投稿",
                status="uploading", progress=30))
            await session.commit()

    asyncio.run(seed_record())

    with pytest.raises(ArchiveError) as exc:
        asyncio.run(archive_task(tid))
    assert "正在发布" in str(exc.value)
    assert (out / tid).exists()


def test_archive_unknown_task_404(dirs):
    with pytest.raises(ArchiveError) as exc:
        asyncio.run(archive_task(uuid.uuid4().hex))
    assert exc.value.status_code == 404


# ==================== 恢复 ====================
def test_unarchive_moves_back(dirs, tmp_path):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)
    asyncio.run(archive_task(tid))

    final_name = asyncio.run(unarchive_task(tid))

    assert final_name == tid
    assert (out / tid / "demo.srt").exists() and not (arc / tid).exists()
    assert asyncio.run(get_task(tid)).archived_at is None


def test_unarchive_conflict_creates_restored_dirs(dirs, tmp_path):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid, content="old")
    asyncio.run(archive_task(tid))

    # 冲突 1：活跃区已有同名目录
    _seed_dir(out, tid, content="new")
    assert asyncio.run(unarchive_task(tid)) == f"{tid}_restored_1"
    assert (out / tid / "demo.srt").read_text(encoding="utf-8") == "new"
    assert (out / f"{tid}_restored_1" / "demo.srt").read_text(encoding="utf-8") == "old"

    # 冲突 2：再归档再恢复，_restored_1 也在，应落到 _restored_2
    asyncio.run(archive_task(tid))
    _seed_dir(out, tid, content="newer")
    assert asyncio.run(unarchive_task(tid)) == f"{tid}_restored_2"
    assert (out / f"{tid}_restored_2" / "demo.srt").read_text(encoding="utf-8") == "new"
    assert (out / tid / "demo.srt").read_text(encoding="utf-8") == "newer"
    assert asyncio.run(get_task(tid)).archived_at is None


def test_unarchive_rejects_task_not_archived(dirs, tmp_path):
    tid = _seed_task(tmp_path)

    with pytest.raises(ArchiveError) as exc:
        asyncio.run(unarchive_task(tid))
    assert "未归档" in str(exc.value)


# ==================== 路径解析 ====================
def test_resolve_task_dir_priority(dirs):
    out, arc = dirs
    tid = uuid.uuid4().hex

    _seed_dir(out, tid)
    _seed_dir(arc, tid)
    assert resolve_task_dir(tid) == out / tid, "活跃目录必须优先于归档目录"

    shutil.rmtree(out / tid)
    assert resolve_task_dir(tid) == arc / tid, "活跃目录不在时要兜底命中归档目录"

    shutil.rmtree(arc / tid)
    (out / f"{tid}_restored_1").mkdir(parents=True)
    assert resolve_task_dir(tid) == out / f"{tid}_restored_1", "_restored_* 必须能命中"

    shutil.rmtree(out / f"{tid}_restored_1")
    assert resolve_task_dir(tid) == out / tid, "都不存在时返回活跃路径，交给调用方报错"


def test_artifact_paths_follows_resolve_into_archive(dirs):
    out, arc = dirs
    tid = uuid.uuid4().hex
    _seed_dir(arc, tid)

    paths = artifact_paths(tid, "demo.mp4")

    assert paths["output_dir"] == arc / tid
    assert paths["zh_srt"] == arc / tid / "demo_zh.srt"


# ==================== 列表过滤 ====================
def test_list_tasks_excludes_archived_by_default(dirs, tmp_path):
    out, _ = dirs
    batch = uuid.uuid4().hex
    active = _seed_task(tmp_path, batch_id=batch)
    archived = _seed_task(tmp_path, batch_id=batch)
    _seed_dir(out, archived)
    asyncio.run(archive_task(archived))

    # 直接调用端点函数时 FastAPI 的 Query 默认值是对象（真值），必须显式给参数
    default = asyncio.run(list_tasks(status=None, search=None, batch_id=batch, run_group_id=None,
                                     archived=False, page=1, page_size=50))
    only_archived = asyncio.run(list_tasks(status=None, search=None, batch_id=batch,
                                           run_group_id=None, archived=True, page=1, page_size=50))

    assert [t["task_id"] for t in default["tasks"]] == [active]
    assert default["total"] == 1
    assert [t["task_id"] for t in only_archived["tasks"]] == [archived]
    assert only_archived["tasks"][0]["archived_at"] is not None


def test_list_tasks_query_param_archived(dirs, tmp_path):
    """走 HTTP 层确认 archived=1 的解析（前端只传这个参数）。"""
    out, _ = dirs
    batch = uuid.uuid4().hex
    active = _seed_task(tmp_path, batch_id=batch)
    archived = _seed_task(tmp_path, batch_id=batch)
    _seed_dir(out, archived)
    asyncio.run(archive_task(archived))

    app = FastAPI()
    app.include_router(history_api.router, prefix="/api")
    client = TestClient(app)

    default_ids = [t["task_id"] for t in
                   client.get("/api/tasks", params={"batch_id": batch}).json()["tasks"]]
    archived_ids = [t["task_id"] for t in
                    client.get("/api/tasks", params={"batch_id": batch, "archived": 1}).json()["tasks"]]

    assert default_ids == [active]
    assert archived_ids == [archived]


# ==================== 已归档访问拦截 ====================
@pytest.fixture
def client():
    app = FastAPI()
    for module in (history_api, download_api, crop_api, cover_api, publish_api):
        app.include_router(module.router, prefix="/api")
    return TestClient(app)


def test_archived_task_operations_return_409(dirs, tmp_path, client):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid, filename="sub.mp4", content="v")
    asyncio.run(update_task(tid, output_video_path=str(out / tid / "sub.mp4")))
    asyncio.run(archive_task(tid))
    # 产物已随目录搬走：DB 路径仍指向旧的活跃路径，拦截必须发生在"文件不存在"之前
    assert not (out / tid).exists()

    res = client.get(f"/api/download/{tid}/video")
    assert res.status_code == 409 and "已归档" in res.json()["detail"]

    res = client.post(f"/api/tasks/{tid}/crop",
                      json={"segments": [{"start": "0", "end": "1"}], "mode": "keep"})
    assert res.status_code == 409 and "已归档" in res.json()["detail"]

    res = client.post("/api/publish/submit", json={"task_id": tid, "title": "标题"})
    assert res.status_code == 409 and "已归档" in res.json()["detail"]

    res = client.get(f"/api/cover/{tid}/preview")
    assert res.status_code == 409 and "已归档" in res.json()["detail"]

    # 发布弹窗不报错：返回结构化标记，前端据此置灰
    res = client.get(f"/api/publish/draft/{tid}")
    assert res.status_code == 200
    assert res.json()["archived"] is True
    assert res.json()["has_draft"] is False


def test_delete_archived_task_removes_archive_dir(dirs, tmp_path, client):
    out, arc = dirs
    tid = _seed_task(tmp_path)
    _seed_dir(out, tid)
    asyncio.run(archive_task(tid))

    res = client.delete(f"/api/tasks/{tid}")

    assert res.status_code == 200
    assert not (arc / tid).exists(), "归档任务删除必须把归档目录一起清掉"
    assert asyncio.run(get_task(tid)) is None


# ==================== 旧库迁移幂等 ====================
def test_init_db_adds_archived_at_idempotently(dirs):
    """重复启动 init_db 不该重复 ALTER；PRAGMA 判定后跳过。"""

    async def scenario():
        await init_db()
        await init_db()
        async with database.engine.begin() as conn:
            result = await conn.execute(text("PRAGMA table_info(tasks)"))
            return [row[1] for row in result]

    columns = asyncio.run(scenario())
    assert columns.count("archived_at") == 1
