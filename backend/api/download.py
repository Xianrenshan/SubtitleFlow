import mimetypes
import re
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from backend.database import get_task, get_crop
from backend.utils.archive_service import ARCHIVED_MESSAGE

router = APIRouter()


# ========== 1. 先放裁剪下载，避免被 /download/{task_id}/{file_type} 吞掉 ==========
@router.get("/download/crop/{crop_id}")
async def download_crop(crop_id: str):
    from backend.database import get_crop
    crop = await get_crop(crop_id)
    if not crop or crop.status != "success" or not crop.output_path:
        raise HTTPException(404, "裁剪任务未完成或不存在")
    if not Path(crop.output_path).exists():
        raise HTTPException(404, "裁剪文件已被清理")

    # ========== 新增：关联查询原任务，获取原始文件名 ==========
    task = await get_task(crop.task_id)
    original = task.original_filename if task else None

    if original:
        stem = _sanitize_filename(original)
        download_filename = f"{stem}_subtitled_cut.mp4"
    else:
        # 兜底：无原始文件名时回退到编码名
        download_filename = f"crop_{crop_id}.mp4"
    # =======================================================

    return FileResponse(
        crop.output_path,
        filename=download_filename,
        media_type="video/mp4"
    )


# ========== 2. 再放常规任务下载 ==========
def _sanitize_filename(name: str, max_len: int = 60) -> str:
    """清理 Windows / 浏览器不允许的字符，截断长度"""
    # 去掉扩展名，只保留主干
    stem = Path(name).stem
    # 替换非法字符
    stem = re.sub(r'[\\/:*?"<>|]', '_', stem)
    if len(stem) > max_len:
        stem = stem[:max_len]
    return stem


@router.get("/download/{task_id}/{file_type}")
async def download_file(task_id: str, file_type: str):
    """产物下载与状态解耦（契约 docs/product-contracts.md「产物下载与状态解耦」）：
    不看 status，只按产物路径 + 文件存在性放行——休眠态（识别/翻译完成）同样可下载
    已完成阶段的产物，文件不存在一律 404。活跃态不显示下载按钮由前端负责
    （后端保持宽松是个人工具的刻意取舍，下载到半成品的风险由按钮隐藏规避）。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.archived_at is not None:
        raise HTTPException(409, ARCHIVED_MESSAGE)

    type_map = {
        "video": task.output_video_path,
        "zh_srt": task.output_zh_srt,
        "en_srt": task.output_en_srt,
        "meta": task.output_meta,
        "cover": task.cover_path,
    }
    file_path = type_map.get(file_type)
    if not file_path or not Path(file_path).exists():
        raise HTTPException(404, "文件不存在")
    
    # 基于原始文件名构造友好的下载名称
    original = task.original_filename or task_id
    stem = _sanitize_filename(original)

    if file_type == "video":
        download_filename = f"{stem}_subtitled.mp4"
    elif file_type == "zh_srt":
        download_filename = f"{stem}_zh.txt"
    elif file_type == "en_srt":
        download_filename = f"{stem}_en.txt"
    elif file_type == "meta":
        download_filename = f"{stem}_meta.json"
    elif file_type == "cover":
        download_filename = f"{stem}_cover{Path(file_path).suffix}"
    else:
        download_filename = Path(file_path).name

    if file_type in ("zh_srt", "en_srt"):
        media_type = "text/plain; charset=utf-8"
    elif file_type == "cover":
        media_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    else:
        media_type = None

    return FileResponse(
        file_path,
        filename=download_filename,
        media_type=media_type
    )