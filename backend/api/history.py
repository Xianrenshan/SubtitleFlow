from fastapi import APIRouter, HTTPException, Query
from typing import List, Optional
import shutil
import uuid
from pathlib import Path

from pydantic import BaseModel

from backend.database import (
    get_all_tasks, delete_task_by_id, delete_tasks_by_ids, get_task,
    cancel_task, update_task,
)
from backend.config import backend_config
from backend.pipeline.artifacts import expected_artifacts
from backend.utils.archive_service import ArchiveError, archive_task, unarchive_task
from backend import cancellation

router = APIRouter()

# 活跃三态：可取消、不可派活（契约 docs/product-contracts.md「状态机」）
ACTIVE_STATUSES = ("uploading", "pending", "processing")

# 产物键 → DB 字段（派活清产物时同步置空；en_txt/words_json 无 DB 字段）
_ARTIFACT_DB_FIELD = {"en_srt": "output_en_srt", "zh_srt": "output_zh_srt", "meta": "output_meta"}

def _task_dirs(task_id: str) -> list[Path]:
    """任务目录的全部可能位置：活跃/归档 × 原名/恢复改名（契约「归档」）。"""
    dirs: list[Path] = []
    for root in (backend_config.OUTPUT_DIR, backend_config.ARCHIVE_DIR):
        dirs.append(root / task_id)
        dirs.extend(sorted(root.glob(f"{task_id}_restored_*")))
    return [d for d in dirs if d.exists()]

def _delete_task_files(task):
    """删除 uploads 中的源视频和任务产物目录（活跃区与归档区都删）"""
    # 删除上传文件
    input_path = Path(task.input_video_path) if task.input_video_path else None
    if input_path and input_path.exists():
        input_path.unlink(missing_ok=True)

    # 删除整个任务产物目录：归档任务也要能删（只进不出会让归档区无限膨胀）
    for output_dir in _task_dirs(task.task_id):
        shutil.rmtree(output_dir, ignore_errors=True)

    # 删除封面（用户素材存 uploads/covers/<task_id><ext>，不在 output 下）
    if task.cover_path:
        Path(task.cover_path).unlink(missing_ok=True)


async def _stop_task(task) -> None:
    """对运行中的任务触发停止（置状态 + 通知流水线事件），契约见
    docs/product-contracts.md：正在写文件的子进程随后自行止步。"""
    if task.status == "processing":
        await cancel_task(task.task_id)
        cancellation.request(task.task_id)

@router.get("/tasks")
async def list_tasks(
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None), # 🆕 新增搜索参数
    batch_id: Optional[str] = Query(None), # 🆕 按批次过滤，用于刷新后还原完整批次
    run_group_id: Optional[str] = Query(None), # 🆕 按执行组过滤，用于派活后/刷新还原整组
    archived: bool = Query(False), # 归档列表：默认只列未归档，archived=1 只列已归档
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000) # 🆕 放宽最大限制
):
    tasks, total = await get_all_tasks(status=status, page=page, page_size=page_size, search=search,
                                       batch_id=batch_id, run_group_id=run_group_id,
                                       archived=archived)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "tasks": [
            {
                "task_id": t.task_id,
                "status": t.status,
                "progress": t.progress,
                "current_step": t.current_step,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
                "error_message": t.error_message,
                "output_video_path": t.output_video_path,
                "output_zh_srt": t.output_zh_srt,
                "output_en_srt": t.output_en_srt,
                "output_meta": t.output_meta,
                "original_filename": t.original_filename,
                "file_size": t.file_size,
                "batch_id": t.batch_id,
                "phase": t.phase,
                "run_group_id": t.run_group_id,
                "cover_path": t.cover_path,
                "archived_at": t.archived_at.isoformat() if t.archived_at else None,
            }
            for t in tasks
        ]
    }

@router.delete("/tasks/{task_id}")
async def delete_single_task(task_id: str):
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    await _stop_task(task)
    _delete_task_files(task)
    await delete_task_by_id(task_id)
    return {"status": "ok"}

@router.post("/tasks/batch-delete")
async def batch_delete(task_ids: List[str]):
    for tid in task_ids:
        task = await get_task(tid)
        if task:
            await _stop_task(task)
            _delete_task_files(task)
    await delete_tasks_by_ids(task_ids)
    return {"deleted": len(task_ids)}

@router.post("/tasks/cleanup")
async def cleanup_completed():
    """一键清除所有已完成和失败的记录及文件"""
    tasks, _ = await get_all_tasks(status="success,failed", page=1, page_size=10000)
    ids = [t.task_id for t in tasks]
    for t in tasks:
        _delete_task_files(t)
    await delete_tasks_by_ids(ids)
    return {"deleted": len(ids)}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task_endpoint(task_id: str):
    """停止任务：pending 立即变已取消；processing 在最近的检查点止步。
    记录保留为 cancelled，之后可重新制作。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    applied = await cancel_task(task_id)
    if not applied:
        raise HTTPException(400, f"任务当前状态为 {task.status}，无法停止")
    cancellation.request(task_id)
    return {"task_id": task_id, "status": "cancelled"}


# ==================== 归档 / 恢复（契约 docs/product-contracts.md「归档」） ====================
@router.post("/tasks/{task_id}/archive")
async def archive_task_endpoint(task_id: str):
    """归档：目录搬到 output_archive/<task_id>，历史列表默认不再返回。"""
    try:
        await archive_task(task_id)
    except ArchiveError as exc:
        raise HTTPException(exc.status_code, str(exc))
    return {"task_id": task_id, "archived": True}


@router.post("/tasks/{task_id}/unarchive")
async def unarchive_task_endpoint(task_id: str):
    """恢复：目录搬回 output/<task_id>；冲突时改名为 <task_id>_restored_N。"""
    try:
        artifact_dir = await unarchive_task(task_id)
    except ArchiveError as exc:
        raise HTTPException(exc.status_code, str(exc))
    return {"task_id": task_id, "artifact_dir": artifact_dir, "archived": False}


# ==================== 新增：重新制作 ====================
@router.post("/tasks/{task_id}/reprocess")
async def reprocess_task(task_id: str):
    """重新制作：清空中间文件后用最新配置从头完整重跑，走队列排队。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.status == "processing":
        raise HTTPException(400, "任务正在处理中，请先停止再重新制作")
    if not task.input_video_path or not Path(task.input_video_path).exists():
        raise HTTPException(404, "源视频文件已被清理，无法重新制作")

    # 必须清空中间文件：否则 runner 检测到已有输出会跳过识别/翻译，重做变成假的
    output_dir = backend_config.OUTPUT_DIR / task_id
    if output_dir.exists():
        shutil.rmtree(output_dir, ignore_errors=True)

    await update_task(
        task_id,
        status="pending",
        progress=0,
        current_step="排队等待重做",
        error_message=None,
        step_progress=None,
        step_elapsed_sec=None,
        eta_sec=None,
        step_started_at=None,
        output_video_path=None,
        output_zh_srt=None,
        output_en_srt=None,
        output_meta=None,
        phase="full",  # 重新制作 = 从头完整重跑：必须抹掉上次派活留下的阶段
        run_group_id=None,  # 归还到上传批次的还原语义（batch_id），不挂在旧执行组上
    )
    return {"task_id": task_id, "status": "pending"}


# ==================== 阶段派活 ====================
class DispatchRequest(BaseModel):
    task_ids: List[str]
    stage: str  # asr | translate | burn | full


# 各阶段的前置产物键（按文件存在性判断，与 runner 跳步判据同口径，见 artifacts.expected_artifacts）
_STAGE_PREREQUISITE = {"asr": None, "translate": "en_srt", "burn": "zh_srt", "full": None}
# 各阶段入队前要清掉的旧产物（不清则 runner 跳步判"已完成"，重跑变假跑）
_STAGE_CLEAR = {"asr": ("en_srt", "en_txt", "words_json"), "translate": ("zh_srt", "meta"),
                "burn": (), "full": ()}


@router.post("/tasks/dispatch")
async def dispatch_tasks(req: DispatchRequest):
    """阶段派活：只跑选中阶段，跑完即停，不自动续跑、不自动补前置。

    逐任务处理：活跃/缺前置的逐个拒绝，互不连坐；入队的任务共享一个 run_group_id。
    契约见 docs/product-contracts.md「阶段派活」。
    """
    if req.stage not in _STAGE_PREREQUISITE:
        raise HTTPException(400, f"未知阶段: {req.stage}，支持: asr / translate / burn / full")
    if not req.task_ids:
        raise HTTPException(400, "未选择任务")

    run_group_id = str(uuid.uuid4())
    dispatched: List[str] = []
    rejected: List[dict] = []

    for tid in req.task_ids:
        task = await get_task(tid)
        if not task:
            rejected.append({"task_id": tid, "filename": None, "reason": "not_found"})
            continue
        filename = task.original_filename or (
            Path(task.input_video_path).name if task.input_video_path else None)

        if task.status in ACTIVE_STATUSES:
            rejected.append({"task_id": tid, "filename": filename, "reason": "active"})
            continue

        arts = expected_artifacts(task)
        prerequisite = _STAGE_PREREQUISITE[req.stage]
        if req.stage in ("asr", "full"):
            # 识别/完整流程的前置是源视频本体
            if not task.input_video_path or not Path(task.input_video_path).exists():
                rejected.append({"task_id": tid, "filename": filename, "reason": "no_source"})
                continue
        elif prerequisite:
            if not arts["exists"][prerequisite]:
                reason = "no_transcript" if req.stage == "translate" else "no_translation"
                rejected.append({"task_id": tid, "filename": filename, "reason": reason})
                continue

        # 清本阶段旧产物（文件 + DB 字段），不清下游：先后顺序由用户自己保证
        clear_fields = {}
        for key in _STAGE_CLEAR[req.stage]:
            path = arts[key]
            try:
                path.unlink(missing_ok=True)
            except Exception as e:
                print(f"[dispatch] ⚠️ 清理旧产物失败 {path}: {e}")
            if key in _ARTIFACT_DB_FIELD:
                clear_fields[_ARTIFACT_DB_FIELD[key]] = None
        if clear_fields:
            await update_task(tid, **clear_fields)

        # 入队：created_at 不动（执行顺序 = 派活提交顺序），error_message 清空、progress 归零、计时清空
        await update_task(
            tid,
            status="pending",
            phase=req.stage,
            run_group_id=run_group_id,
            error_message=None,
            progress=0,
            current_step="排队等待处理",
            step_progress=None,
            step_elapsed_sec=None,
            eta_sec=None,
            step_started_at=None,
        )
        dispatched.append(tid)

    return {"run_group_id": run_group_id, "dispatched": dispatched, "rejected": rejected}
