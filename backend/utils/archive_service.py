"""任务归档 / 恢复：目录搬移 + `tasks.archived_at` 标记。

契约见 docs/archive-plan.md 第 6 节与 docs/product-contracts.md「归档」：
- 归档**不是状态**：`archived_at` 与 9 态正交，不碰 TaskStatus；
- 同盘 `rename` 是元数据操作（秒级）；跨盘 `Path.rename` 抛 OSError 时降级 `shutil.move`；
- 归档后目录在 `ARCHIVE_DIR/<task_id>`；恢复冲突改名 `<task_id>_restored_N`（task_id 不变，
  读取靠 `artifacts.resolve_task_dir` 的 glob 兜住，不加列、不改调用方签名）。
"""
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from backend.config import backend_config
from backend.database import AsyncSessionLocal, get_task, update_task
from backend.models import PublishRecord

# 运行中的任务不许归档（与 api/history.py 的活跃三态同口径）
ACTIVE_STATUSES = ("uploading", "pending", "processing")
# 正在投稿的发布记录：归档会把待上传的视频从脚下搬走，必须等它跑完
_PUBLISHING_STATUSES = ("uploading", "submitting")
# 恢复冲突时最多尝试的改名序号，防止异常残留导致无限查找
_MAX_RESTORE_INDEX = 1000

ARCHIVED_MESSAGE = "任务已归档，请先恢复"


class ArchiveError(Exception):
    """归档/恢复的业务错误；status_code 由接口层直接映射为 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def _move_dir(source: Path, target: Path) -> None:
    """同盘 rename；跨盘时 rename 抛 OSError，降级 shutil.move（复制 + 删除，耗时可能长）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        source.rename(target)
    except OSError as exc:
        print(f"[archive] ⚠️ rename 失败（可能跨盘），降级 shutil.move: {exc}")
        shutil.move(str(source), str(target))


async def _has_publishing_record(task_id: str) -> bool:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord.publish_id)
            .where(PublishRecord.task_id == task_id,
                   PublishRecord.status.in_(_PUBLISHING_STATUSES))
            .limit(1)
        )
        return result.first() is not None


async def archive_task(task_id: str) -> None:
    """归档：把 `OUTPUT_DIR/<task_id>` 搬到 `ARCHIVE_DIR/<task_id>`，再写 `archived_at`。

    源目录不存在（产物已被手动清理）时只写标记，不报错——归档列表里仍可直接删除。
    目标已存在视为异常（归档区有残留，需人工处理），不动任何文件。
    """
    task = await get_task(task_id)
    if task is None:
        raise ArchiveError("任务不存在", 404)
    if task.archived_at is not None:
        raise ArchiveError("任务已归档，不能重复归档")
    if task.status in ACTIVE_STATUSES:
        raise ArchiveError("任务正在运行，不能归档")
    if await _has_publishing_record(task_id):
        raise ArchiveError("任务正在发布，不能归档")

    source = backend_config.OUTPUT_DIR / task_id
    if source.exists():
        target = backend_config.ARCHIVE_DIR / task_id
        if target.exists():
            raise ArchiveError(f"归档目录已存在残留: {target}，请人工处理后再归档")
        _move_dir(source, target)
    else:
        print(f"[archive] ⚠️ 源目录不存在，只写归档标记: {source}")

    await update_task(task_id, archived_at=datetime.utcnow())


async def unarchive_task(task_id: str) -> str:
    """恢复：把 `ARCHIVE_DIR/<task_id>` 搬回活跃区，返回最终目录名。

    活跃区同名目录已存在时依次尝试 `<task_id>_restored_1`、`_2`……取第一个不冲突的。
    归档目录不存在（已被手动清理）时只清标记，容错。
    """
    task = await get_task(task_id)
    if task is None:
        raise ArchiveError("任务不存在", 404)
    if task.archived_at is None:
        raise ArchiveError("任务未归档，无需恢复")

    source = backend_config.ARCHIVE_DIR / task_id
    target = backend_config.OUTPUT_DIR / task_id
    if source.exists():
        if target.exists():
            for index in range(1, _MAX_RESTORE_INDEX + 1):
                candidate = backend_config.OUTPUT_DIR / f"{task_id}_restored_{index}"
                if not candidate.exists():
                    target = candidate
                    break
            else:
                raise ArchiveError(
                    f"恢复目标冲突过多（>{_MAX_RESTORE_INDEX}），请人工清理 {backend_config.OUTPUT_DIR}")
        _move_dir(source, target)
    else:
        print(f"[archive] ⚠️ 归档目录不存在，只清归档标记: {source}")

    await update_task(task_id, archived_at=None)
    return target.name
