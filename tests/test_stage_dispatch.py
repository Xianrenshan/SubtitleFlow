"""阶段派活：数据迁移、派活规则矩阵、仅上传模式、下载解耦。

行为契约见 docs/product-contracts.md「阶段派活」「仅上传」「产物下载与状态解耦」。
全部离线：不加载模型、不联网、不碰开发库（conftest 注入临时 sqlite）。
"""
import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend import database
from backend.database import create_task, get_task, get_all_tasks, init_db


def new_id():
    return uuid.uuid4().hex


@pytest.fixture(autouse=True)
def _db():
    asyncio.run(init_db())


async def _task_columns(conn):
    result = await conn.execute(text("PRAGMA table_info(tasks)"))
    return {row[1] for row in result}


# ========== 数据模型与迁移 ==========
def test_init_db_creates_phase_and_run_group_columns():
    async def scenario():
        async with database.engine.begin() as conn:
            return await _task_columns(conn)

    cols = asyncio.run(scenario())
    assert "phase" in cols and "run_group_id" in cols, "init_db 后新列应存在"


def test_init_db_migrates_legacy_table_missing_new_columns(tmp_path, monkeypatch):
    """旧库（有 batch_id、无 phase / run_group_id）跑 init_db 必须补列，且不动旧数据。"""

    async def scenario():
        legacy_engine = create_async_engine(
            "sqlite+aiosqlite:///" + (tmp_path / "legacy.db").as_posix()
        )
        async with legacy_engine.begin() as conn:
            await conn.execute(text("""
                CREATE TABLE tasks (
                    task_id VARCHAR PRIMARY KEY,
                    status VARCHAR,
                    progress INTEGER,
                    current_step VARCHAR,
                    created_at DATETIME,
                    updated_at DATETIME,
                    input_video_path VARCHAR,
                    output_video_path VARCHAR,
                    output_zh_srt VARCHAR,
                    output_en_srt VARCHAR,
                    output_meta VARCHAR,
                    error_message VARCHAR,
                    task_config JSON,
                    step_progress INTEGER,
                    step_elapsed_sec FLOAT,
                    eta_sec FLOAT,
                    step_started_at DATETIME,
                    original_filename VARCHAR,
                    file_size INTEGER,
                    batch_id VARCHAR
                )
            """))
            await conn.execute(text(
                "INSERT INTO tasks (task_id, status) VALUES ('legacy-row', 'success')"
            ))

        monkeypatch.setattr(database, "engine", legacy_engine)
        await init_db()

        async with legacy_engine.begin() as conn:
            cols = await _task_columns(conn)
            row = (await conn.execute(text(
                "SELECT task_id, phase, run_group_id FROM tasks WHERE task_id='legacy-row'"
            ))).fetchone()
        await legacy_engine.dispose()
        return cols, row

    cols, row = asyncio.run(scenario())
    assert "phase" in cols and "run_group_id" in cols, "ALTER 补列失败，旧库升级会断"
    assert row == ("legacy-row", None, None), "补列不该改写旧数据"


def test_new_task_defaults_phase_full_and_no_group():
    async def scenario():
        tid = new_id()
        # status 用非 pending：共享临时库，别给队列断言留残留行（同 test_task_lifecycle 的约定）
        await create_task(tid, "a.mp4", status="success")
        return await get_task(tid)

    row = asyncio.run(scenario())
    assert row.phase == "full", "新任务缺省 phase 应为 full（历史行 NULL 亦按 full 解释）"
    assert row.run_group_id is None


def test_get_all_tasks_filters_by_run_group_id():
    async def scenario():
        group = new_id()
        in_group, out_group = new_id(), new_id()
        await create_task(in_group, "a.mp4", status="success", batch_id="b1")
        await create_task(out_group, "b.mp4", status="success", batch_id="b2")
        from backend.database import update_task
        await update_task(in_group, run_group_id=group)

        tasks, total = await get_all_tasks(run_group_id=group)
        return [t.task_id for t in tasks], total

    ids, total = asyncio.run(scenario())
    assert total == 1 and ids and ids[0] is not None
