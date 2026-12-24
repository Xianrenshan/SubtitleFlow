import contextlib
import os
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy import select, update, delete, func, text
from backend.models import Base, TaskDB, CropRecord, TaskStatus
from backend.config import backend_config

DATABASE_URL = os.getenv("SUBTITLEFLOW_DATABASE_URL", "sqlite+aiosqlite:///./tasks.db")
engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # 迁移：为已有数据库补列（新库由 create_all 建好，ALTER 会失败并被忽略）
        for col_sql in (
            "ALTER TABLE tasks ADD COLUMN file_size INTEGER",
            "ALTER TABLE tasks ADD COLUMN batch_id VARCHAR",
            "ALTER TABLE tasks ADD COLUMN phase VARCHAR",
            "ALTER TABLE tasks ADD COLUMN run_group_id VARCHAR",
            "ALTER TABLE tasks ADD COLUMN cover_path VARCHAR",
        ):
            try:
                await conn.execute(text(col_sql))
            except Exception:
                pass  # 列已存在，忽略
        # archived_at：用 PRAGMA 显式判断列，重复启动/新库都不会重复 ALTER（幂等迁移）
        result = await conn.execute(text("PRAGMA table_info(tasks)"))
        columns = {row[1] for row in result.fetchall()}
        if "archived_at" not in columns:
            await conn.execute(text("ALTER TABLE tasks ADD COLUMN archived_at DATETIME"))
        # publishes 队列列迁移（同上：缺列才 ALTER，重复执行幂等）
        result = await conn.execute(text("PRAGMA table_info(publishes)"))
        publish_columns = {row[1] for row in result.fetchall()}
        for column, column_sql in (
            ("batch_id", "ALTER TABLE publishes ADD COLUMN batch_id VARCHAR"),
            ("batch_seq", "ALTER TABLE publishes ADD COLUMN batch_seq INTEGER"),
            ("copyright", "ALTER TABLE publishes ADD COLUMN copyright INTEGER"),
            ("source", "ALTER TABLE publishes ADD COLUMN source VARCHAR"),
        ):
            if column not in publish_columns:
                await conn.execute(text(column_sql))

async def get_task(task_id: str) -> TaskDB | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(TaskDB).where(TaskDB.task_id == task_id))
        return result.scalar_one_or_none()

async def create_task(task_id: str, input_path: str, original_filename: str = None, file_size: int = None,
                      status: str = "pending", batch_id: str = None, created_at=None) -> None:
    async with AsyncSessionLocal() as session:
        task = TaskDB(task_id=task_id, input_video_path=input_path, original_filename=original_filename,
                      file_size=file_size, status=status, batch_id=batch_id)
        if created_at is not None:
            task.created_at = created_at
        session.add(task)
        await session.commit()

async def register_batch_tasks(batch_id: str, items: list[dict]) -> list[str]:
    """提交即定序：按选择顺序建 `uploading` 记录，`created_at` 严格递增。

    消费者按 `created_at` 升序取 `pending`，因此这里的顺序就是将来的执行顺序。
    items 每项形如 {"task_id":..., "filename":..., "file_size":...}。
    """
    from datetime import datetime, timedelta
    base = datetime.utcnow()
    created_ids = []
    async with AsyncSessionLocal() as session:
        for i, item in enumerate(items):
            task = TaskDB(
                task_id=item["task_id"],
                original_filename=item.get("filename"),
                file_size=item.get("file_size"),
                status=TaskStatus.UPLOADING.value,
                batch_id=batch_id,
                current_step="上传中",
                # 毫秒级递增，保证同批内 created_at 严格有序（显示精度不受影响）
                created_at=base + timedelta(microseconds=i * 1000),
            )
            session.add(task)
            created_ids.append(task.task_id)
        await session.commit()
    return created_ids

async def mark_upload_pending(task_id: str, input_video_path: str, file_size: int,
                              target_status: str = "pending",
                              current_step: str = "排队等待处理") -> bool:
    """把 `uploading` 翻转入队，**仅当记录此刻仍处于 uploading**。

    target_status 由上传模式决定：自动模式 → pending；仅上传 → uploaded（休眠等派活）。
    返回 False 表示记录已被停止或删除：调用方必须丢弃已合并的上传产物，
    绝不能把它重新入队（否则用户点过的"停止"会被迟到的上传完成悄悄撤销）。
    契约见 docs/product-contracts.md「停止 / uploading」「仅上传」。
    """
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            update(TaskDB)
            .where(TaskDB.task_id == task_id, TaskDB.status == TaskStatus.UPLOADING.value)
            .values(input_video_path=input_video_path, file_size=file_size,
                    status=target_status, current_step=current_step)
        )
        await session.commit()
        return result.rowcount > 0

async def update_task(task_id: str, expected_step: str = None, **kwargs) -> None:
    async with AsyncSessionLocal() as session:
        stmt = update(TaskDB).where(TaskDB.task_id == task_id)
        if expected_step is not None:
            stmt = stmt.where(TaskDB.current_step == expected_step)
        stmt = stmt.values(**kwargs)
        result = await session.execute(stmt)
        await session.commit()
        if expected_step is not None and result.rowcount == 0:
            # 步骤已变，这次进度写入被丢弃：不打印的话"进度条不动"将毫无线索
            print(f"[db] ⚠️ 进度更新丢弃: task={task_id[:8]} 期望步骤='{expected_step}' "
                  f"已不是当前步骤 (keys={list(kwargs)})")

async def delete_old_tasks(hours: int) -> int:
    from datetime import datetime, timedelta
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            delete(TaskDB).where(TaskDB.created_at < cutoff, TaskDB.status.in_(["success", "failed"]))
        )
        await session.commit()
        return result.rowcount

# ========== 历史查询 & 删除 ==========
async def cancel_task(task_id: str) -> bool:
    """把排队中/处理中的任务置为已取消；终态任务不受影响。返回是否生效。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            update(TaskDB)
            .where(TaskDB.task_id == task_id, TaskDB.status.in_(["uploading", "pending", "processing"]))
            .values(status="cancelled", current_step="已取消")
        )
        await session.commit()
        return result.rowcount > 0


async def get_all_tasks(status: str = None, page: int = 1, page_size: int = 20, search: str = None,
                        batch_id: str = None, run_group_id: str = None, archived: bool = False):
    """历史列表查询。archived=False（默认）只列未归档；True 只列已归档（契约「归档」）。"""
    async with AsyncSessionLocal() as session:
        stmt = select(TaskDB).order_by(TaskDB.created_at.desc())

        if archived:
            stmt = stmt.where(TaskDB.archived_at.isnot(None))
        else:
            stmt = stmt.where(TaskDB.archived_at.is_(None))

        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            if statuses:
                stmt = stmt.where(TaskDB.status.in_(statuses))

        if search:
            stmt = stmt.where(TaskDB.original_filename.like(f"%{search}%"))

        if batch_id:
            stmt = stmt.where(TaskDB.batch_id == batch_id)

        if run_group_id:
            stmt = stmt.where(TaskDB.run_group_id == run_group_id)

        count_stmt = select(func.count()).select_from(TaskDB)
        if stmt.whereclause is not None:
            count_stmt = count_stmt.where(stmt.whereclause)
            
        total_res = await session.execute(count_stmt)
        total = total_res.scalar()

        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
        result = await session.execute(stmt)
        tasks = result.scalars().all()
        
        return tasks, total

async def delete_task_by_id(task_id: str):
    async with AsyncSessionLocal() as session:
        await session.execute(delete(TaskDB).where(TaskDB.task_id == task_id))
        await session.commit()

async def delete_tasks_by_ids(task_ids: list):
    async with AsyncSessionLocal() as session:
        await session.execute(delete(TaskDB).where(TaskDB.task_id.in_(task_ids)))
        await session.commit()

# ==================== 裁剪记录数据库操作 ====================
async def get_crops(task_id: str):
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(CropRecord)
            .where(CropRecord.task_id == task_id)
            .order_by(CropRecord.created_at.desc())
        )
        return result.scalars().all()

async def get_crop(crop_id: str) -> CropRecord | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(CropRecord).where(CropRecord.crop_id == crop_id))
        return result.scalar_one_or_none()

async def create_crop(crop_id: str, task_id: str, segments: list) -> None:
    async with AsyncSessionLocal() as session:
        crop = CropRecord(crop_id=crop_id, task_id=task_id, segments=segments, status="processing")
        session.add(crop)
        await session.commit()

async def update_crop(crop_id: str, **kwargs) -> None:
    async with AsyncSessionLocal() as session:
        stmt = update(CropRecord).where(CropRecord.crop_id == crop_id).values(**kwargs)
        await session.execute(stmt)
        await session.commit()

async def delete_crop(crop_id: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(CropRecord).where(CropRecord.crop_id == crop_id))
        await session.commit()

# ==================== 新增队列专用函数 ====================
async def get_oldest_pending() -> TaskDB | None:
    """按 created_at 升序取第一个 pending 任务"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(TaskDB)
            .where(TaskDB.status == "pending")
            .order_by(TaskDB.created_at.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()