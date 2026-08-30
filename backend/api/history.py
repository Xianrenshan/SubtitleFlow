from fastapi import APIRouter, HTTPException, Query
from typing import List, Optional
import shutil
from pathlib import Path

from backend.database import (
    get_all_tasks, delete_task_by_id, delete_tasks_by_ids, get_task,
    cancel_task, update_task,
)
from backend.config import backend_config
from backend import cancellation

router = APIRouter()

def _delete_task_files(task):
    """删除 uploads 中的源视频和 output/任务ID 整个目录"""
    # 删除上传文件
    input_path = Path(task.input_video_path) if task.input_video_path else None
    if input_path and input_path.exists():
        input_path.unlink(missing_ok=True)

    # 删除整个 output 子目录
    output_dir = backend_config.OUTPUT_DIR / task.task_id
    if output_dir.exists():
        shutil.rmtree(output_dir, ignore_errors=True)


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
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000) # 🆕 放宽最大限制
):
    tasks, total = await get_all_tasks(status=status, page=page, page_size=page_size, search=search, batch_id=batch_id)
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
    )
    return {"task_id": task_id, "status": "pending"}
