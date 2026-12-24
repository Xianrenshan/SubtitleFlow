"""发布队列后台 worker（docs/publish-queue-plan.md 第 4 / 5 节）。

全局单协程，天然串行：取最早 running 批次 → 取 batch_seq 最小的 pending 条目 →
幂等检查 → await run_publish 结束后才继续下一条。`run_publish` 内部已把状态写成
submitted / failed / cancelled；无论成功失败都继续下一条（失败隔离，不连坐）。
"""
import asyncio
from datetime import datetime

from sqlalchemy import select, update

from backend.database import AsyncSessionLocal
from backend.models import PublishBatch, PublishRecord
from backend.publishing.service import run_publish, update_publish

_worker_running = True


def stop_worker() -> None:
    """测试与优雅关闭用：让循环在下一轮退出。"""
    global _worker_running
    _worker_running = False


def reset_worker() -> None:
    global _worker_running
    _worker_running = True


async def recover_publish_queue() -> dict:
    """重启恢复（必须在本进程 worker 启动前执行）。

    - uploading / submitting 的发布记录是上次进程崩溃时正在跑的 → 标 failed（服务重启中断）
    - running 批次保留，worker 会继续消费剩余 pending
    - queued 批次改 running，交给 worker
    """
    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        interrupted = await session.execute(
            update(PublishRecord)
            .where(PublishRecord.status.in_(("uploading", "submitting")))
            .values(status="failed", error_message="服务重启中断", updated_at=now)
        )
        requeued = await session.execute(
            update(PublishBatch)
            .where(PublishBatch.status == "queued")
            .values(status="running", updated_at=now)
        )
        await session.commit()
    print(f"[publish-queue] 重启恢复: 中断发布 {interrupted.rowcount} 条，"
          f"queued→running 批次 {requeued.rowcount} 个")
    return {"interrupted": interrupted.rowcount, "requeued_batches": requeued.rowcount}


async def _touch_batch(batch_id: str) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(PublishBatch)
            .where(PublishBatch.batch_id == batch_id)
            .values(updated_at=datetime.utcnow())
        )
        await session.commit()


async def _has_submitted_duplicate(task_id: str, crop_id: str | None,
                                   exclude_publish_id: str) -> bool:
    """幂等：同 task_id + crop_id 是否已有 submitted/published（排除自己）。"""
    async with AsyncSessionLocal() as session:
        stmt = select(PublishRecord.publish_id).where(
            PublishRecord.task_id == task_id,
            PublishRecord.publish_id != exclude_publish_id,
            PublishRecord.status.in_(("submitted", "published")),
        )
        if crop_id:
            stmt = stmt.where(PublishRecord.crop_id == crop_id)
        else:
            stmt = stmt.where(PublishRecord.crop_id.is_(None))
        result = await session.execute(stmt.limit(1))
        return result.first() is not None


async def _process_one() -> bool:
    """处理一步；返回 True 表示本步有动作（可立即进入下一步），False 表示空闲。"""
    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishBatch)
            .where(PublishBatch.status == "running")
            .order_by(PublishBatch.created_at.asc())
            .limit(1)
        )
        batch = result.scalar_one_or_none()
        if batch is None:
            return False

        if batch.stop_requested:
            await session.execute(
                update(PublishRecord)
                .where(PublishRecord.batch_id == batch.batch_id,
                       PublishRecord.status == "pending")
                .values(status="cancelled", error_message="批次已停止", updated_at=now)
            )
            batch.status = "stopped"
            batch.updated_at = now
            await session.commit()
            print(f"[publish-queue] ⏹️ 批次已停止: {batch.batch_id[:8]}")
            return True

        item_result = await session.execute(
            select(PublishRecord)
            .where(PublishRecord.batch_id == batch.batch_id,
                   PublishRecord.status == "pending")
            .order_by(PublishRecord.batch_seq.asc(), PublishRecord.created_at.asc())
            .limit(1)
        )
        item = item_result.scalar_one_or_none()
        if item is None:
            batch.status = "done"
            batch.updated_at = now
            await session.commit()
            print(f"[publish-queue] ✅ 批次完成: {batch.batch_id[:8]}")
            return True

        batch_id = batch.batch_id
        auto_archive = bool(batch.auto_archive_all)
        publish_id = item.publish_id
        source = item.source or ""
        copyright = item.copyright
        task_id = item.task_id
        crop_id = item.crop_id

    dup = await _has_submitted_duplicate(task_id, crop_id, publish_id)
    if dup:
        await update_publish(publish_id, status="cancelled",
                             error_message="已投稿过，跳过")
        await _touch_batch(batch_id)
        print(f"[publish-queue] ⏭️ 已投稿过，跳过: {publish_id[:8]}")
        return True

    try:
        await run_publish(publish_id, source, copyright, auto_archive=auto_archive)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[publish-queue] ❌ 条目异常 {publish_id[:8]}: {exc!r}")
        await update_publish(publish_id, status="failed",
                             error_message=f"{type(exc).__name__}: {exc}")
    await _touch_batch(batch_id)
    return True


async def publish_queue_loop() -> None:
    """后台发布队列消费者：全局单协程，串行执行，空闲休眠 5 秒。"""
    global _worker_running
    print("[publish-queue] ▶️ worker 已启动")
    while _worker_running:
        try:
            acted = await _process_one()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[publish-queue] ⚠️ worker 循环异常: {exc!r}")
            acted = False
        if not acted:
            await asyncio.sleep(5)
