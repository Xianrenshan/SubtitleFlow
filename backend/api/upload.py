import uuid
import json
import shutil
import re
from pathlib import Path

from fastapi import APIRouter, UploadFile, File, HTTPException, Query
from pydantic import BaseModel
import pysubs2

from backend.config import backend_config, PROJECT_ROOT
from backend.database import create_task, get_task, register_batch_tasks, mark_upload_pending

router = APIRouter()

# 支持的视频格式白名单
ALLOWED_EXTENSIONS = {".mp4", ".webm", ".mkv", ".avi", ".mov", ".flv", ".ts"}

# 分片大小阈值：>= 5MB 使用分片上传
CHUNK_THRESHOLD = 5 * 1024 * 1024

# =============================================================================
# 辅助函数：文件式上传会话管理（不依赖数据库）
# =============================================================================
def _get_chunks_dir() -> Path:
    chunks_dir = backend_config.UPLOAD_DIR / ".chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    return chunks_dir

def _get_session_dir(upload_id: str) -> Path:
    return _get_chunks_dir() / upload_id

def _read_meta(upload_id: str) -> dict | None:
    meta_path = _get_session_dir(upload_id) / "meta.json"
    if not meta_path.exists():
        return None
    with open(meta_path, "r", encoding="utf-8") as f:
        return json.load(f)

def _write_meta(upload_id: str, meta: dict):
    meta_path = _get_session_dir(upload_id) / "meta.json"
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

def _get_uploaded_chunk_indices(upload_id: str) -> list[int]:
    session_dir = _get_session_dir(upload_id)
    if not session_dir.exists():
        return []
    indices = []
    for f in session_dir.iterdir():
        if f.is_file() and f.name.startswith("chunk_"):
            try:
                idx = int(f.name.replace("chunk_", ""))
                indices.append(idx)
            except ValueError:
                pass
    return sorted(indices)

# 字幕相关辅助（保留但本次不再使用，可保留）
def _generate_safe_base_name(filename: str) -> str:
    stem = Path(filename).stem
    safe_stem = re.sub(r'[\\/:*?"<>|]', '_', stem)
    max_len = 50
    if len(safe_stem) > max_len:
        safe_stem = safe_stem[:max_len]
    return safe_stem

def _save_and_validate_subtitle(task_id: str, original_filename: str, subtitle_file: UploadFile) -> bool:
    safe_base_name = _generate_safe_base_name(original_filename)
    output_dir = PROJECT_ROOT / "output" / task_id
    output_dir.mkdir(parents=True, exist_ok=True)
    final_srt_path = output_dir / f"{safe_base_name}.srt"
    temp_path = output_dir / f"temp_{uuid.uuid4().hex}.srt"
    with open(temp_path, "wb") as f:
        shutil.copyfileobj(subtitle_file.file, f)
    try:
        pysubs2.load(str(temp_path), encoding="utf-8")
        shutil.move(str(temp_path), str(final_srt_path))
        print(f"[upload] ✅ 字幕校验通过，已落盘: {final_srt_path}")
        return True
    except Exception as e:
        print(f"[upload] ⚠️ 字幕校验失败，已丢弃，将降级为 Whisper: {e}")
        if temp_path.exists():
            temp_path.unlink()
        return False

# 上传模式：auto=上传完成即入队跑全流程；upload_only=仅上传，落 uploaded 休眠等派活
UPLOAD_MODES = ("auto", "upload_only")


def _mode_target(mode: str) -> tuple[str, str]:
    """由上传模式得翻转入队的目标状态与步骤文案（契约 docs/product-contracts.md「仅上传」）。"""
    if mode == "upload_only":
        return "uploaded", "已上传，等待派活"
    return "pending", "排队等待处理"


def _check_mode(mode: str) -> None:
    if mode not in UPLOAD_MODES:
        raise HTTPException(400, f"未知上传模式: {mode}，支持: {', '.join(UPLOAD_MODES)}")


# =============================================================================
# 提交即建记录：点「开始处理」时按选择顺序登记整批任务（uploading），定序用
# =============================================================================
class RegisterBatchItem(BaseModel):
    filename: str
    file_size: int = 0


class RegisterBatchRequest(BaseModel):
    items: list[RegisterBatchItem]
    mode: str = "auto"  # 仅上传模式由前端在此声明；上传完成翻转时各上传通道会再各自携带


@router.post("/upload/register-batch")
async def register_batch(req: RegisterBatchRequest):
    if not req.items:
        raise HTTPException(400, "批次为空")
    _check_mode(req.mode)
    for it in req.items:
        ext = Path(it.filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(400, f"不支持的视频格式: {ext}，支持: {', '.join(ALLOWED_EXTENSIONS)}")

    batch_id = str(uuid.uuid4())
    items = [
        {"task_id": str(uuid.uuid4()), "filename": it.filename, "file_size": it.file_size}
        for it in req.items
    ]
    await register_batch_tasks(batch_id, items)
    return {
        "batch_id": batch_id,
        "tasks": [{"task_id": t["task_id"], "filename": t["filename"]} for t in items],
    }


# =============================================================================
# 简单上传（保留兼容）
# =============================================================================
@router.post("/upload")
async def upload_video(file: UploadFile = File(...), subtitle: UploadFile = File(None),
                       task_id: str = Query(None), mode: str = Query("auto")):
    filename = file.filename or "unknown_video"
    ext = Path(filename).suffix.lower()

    if not ext or ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"不支持的视频格式: {ext}，支持: {', '.join(ALLOWED_EXTENSIONS)}")
    _check_mode(mode)

    # 若前端已登记该任务（提交即建记录），复用它；否则兼容旧行为新建
    existing = None
    if task_id:
        existing = await get_task(task_id)
        if not existing:
            raise HTTPException(404, "任务不存在，无法关联上传")
    else:
        task_id = str(uuid.uuid4())

    upload_dir = backend_config.UPLOAD_DIR
    upload_dir.mkdir(parents=True, exist_ok=True)

    video_path = upload_dir / f"{task_id}{ext}"

    with open(video_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_size = video_path.stat().st_size
    if existing:
        # 带状态守卫的翻转：记录已被停止/删除时绝不重新入队（契约：停止即止损）
        target_status, target_step = _mode_target(mode)
        if not await mark_upload_pending(task_id, str(video_path), file_size,
                                         target_status=target_status, current_step=target_step):
            video_path.unlink(missing_ok=True)
            print(f"[upload] 🛑 任务 {task_id[:8]} 已不在 uploading 状态，丢弃上传文件")
            return {"task_id": task_id, "status": "discarded", "discarded": True}
    else:
        await create_task(task_id, str(video_path), original_filename=file.filename, file_size=file_size)

    # 🆕 如果携带了字幕，先落盘校验（保留逻辑）
    if subtitle:
        _save_and_validate_subtitle(task_id, file.filename, subtitle)

    return {"task_id": task_id}

# =============================================================================
# 分片上传：初始化
# =============================================================================
class UploadInitRequest(BaseModel):
    filename: str
    file_size: int
    total_chunks: int
    task_id: str | None = None  # 已登记的记录；提供则 complete 时复用并翻转入队
    mode: str = "auto"  # 写入 meta，complete 时读取以决定翻转目标状态

@router.post("/upload/init")
async def init_upload(req: UploadInitRequest):
    ext = Path(req.filename).suffix.lower()
    if not ext or ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, f"不支持的视频格式: {ext}，支持: {', '.join(ALLOWED_EXTENSIONS)}")
    _check_mode(req.mode)

    upload_id = str(uuid.uuid4())
    session_dir = _get_session_dir(upload_id)
    session_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "upload_id": upload_id,
        "filename": req.filename,
        "file_size": req.file_size,
        "total_chunks": req.total_chunks,
        "ext": ext,
        "status": "uploading",
        "task_id": req.task_id,
        "mode": req.mode,
        "created_at": __import__("datetime").datetime.utcnow().isoformat(),
    }
    _write_meta(upload_id, meta)

    return {
        "upload_id": upload_id,
        "total_chunks": req.total_chunks,
        "chunk_size": CHUNK_THRESHOLD,
    }

@router.post("/upload/chunk")
async def upload_chunk(
    upload_id: str = Query(...),
    chunk_index: int = Query(...),
    chunk: UploadFile = File(...)
):
    meta = _read_meta(upload_id)
    if not meta:
        raise HTTPException(404, "上传会话不存在")
    if meta["status"] != "uploading":
        raise HTTPException(400, "上传会话已关闭")
    if chunk_index < 0 or chunk_index >= meta["total_chunks"]:
        raise HTTPException(400, f"分片索引越界: {chunk_index} (总数: {meta['total_chunks']})")

    # 停止即止损：记录已被停止/删除时不再接收剩余分片（契约见 docs/product-contracts.md）
    registered_task_id = meta.get("task_id")
    if registered_task_id:
        task = await get_task(registered_task_id)
        if task and task.status != "uploading":
            raise HTTPException(409, f"任务已停止（当前状态 {task.status}），不再接收分片")

    session_dir = _get_session_dir(upload_id)
    chunk_path = session_dir / f"chunk_{chunk_index}"
    with open(chunk_path, "wb") as f:
        shutil.copyfileobj(chunk.file, f)

    uploaded_indices = _get_uploaded_chunk_indices(upload_id)
    return {
        "upload_id": upload_id,
        "chunk_index": chunk_index,
        "uploaded_chunks": uploaded_indices,
        "total_chunks": meta["total_chunks"],
    }

@router.post("/upload/complete")
async def complete_upload(upload_id: str = Query(...), has_subtitle: bool = Query(False)):
    meta = _read_meta(upload_id)
    if not meta:
        raise HTTPException(404, "上传会话不存在")
    if meta["status"] != "uploading":
        raise HTTPException(400, f"上传会话状态为 {meta['status']}，无法完成")

    uploaded_indices = _get_uploaded_chunk_indices(upload_id)
    total = meta["total_chunks"]
    expected = set(range(total))
    actual = set(uploaded_indices)
    missing = expected - actual
    if missing:
        raise HTTPException(400, f"尚有分片未上传: {sorted(missing)} ({len(actual)}/{total})")

    session_dir = _get_session_dir(upload_id)
    # 若提交时已登记该任务，则复用并翻转状态；否则兼容旧行为，用 upload_id 作任务号
    registered_task_id = meta.get("task_id")
    task_id = registered_task_id or upload_id
    ext = meta["ext"]
    video_path = backend_config.UPLOAD_DIR / f"{task_id}{ext}"

    with open(video_path, "wb") as out_f:
        for i in range(total):
            chunk_path = session_dir / f"chunk_{i}"
            if not chunk_path.exists():
                raise HTTPException(400, f"分片 {i} 文件不存在")
            with open(chunk_path, "rb") as in_f:
                shutil.copyfileobj(in_f, out_f)

    shutil.rmtree(session_dir, ignore_errors=True)

    file_size = video_path.stat().st_size
    if registered_task_id:
        # 带状态守卫的翻转：记录已被停止/删除时绝不重新入队（契约：停止即止损）。
        # 翻转目标由上传模式决定（契约 docs/product-contracts.md「仅上传」）。
        target_status, target_step = _mode_target(meta.get("mode", "auto"))
        if not await mark_upload_pending(task_id, str(video_path), file_size,
                                         target_status=target_status, current_step=target_step):
            video_path.unlink(missing_ok=True)
            print(f"[upload] 🛑 任务 {task_id[:8]} 已不在 uploading 状态，"
                  f"丢弃已合并视频，不重新入队")
            return {"task_id": task_id, "status": "discarded", "discarded": True}
        echo_status = "ready_for_subtitle" if has_subtitle else target_status
    else:
        await create_task(task_id, str(video_path), original_filename=meta["filename"], file_size=file_size)
        echo_status = "ready_for_subtitle" if has_subtitle else "pending"

    return {"task_id": task_id, "status": echo_status}

@router.post("/upload/subtitle")
async def upload_subtitle(task_id: str = Query(...), subtitle: UploadFile = File(...)):
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")

    # 保存并校验字幕
    _save_and_validate_subtitle(task_id, task.original_filename, subtitle)

    return {"task_id": task_id, "status": "ok"}

@router.get("/upload/status/{upload_id}")
async def upload_status(upload_id: str):
    meta = _read_meta(upload_id)
    if not meta:
        raise HTTPException(404, "上传会话不存在")

    uploaded_indices = _get_uploaded_chunk_indices(upload_id)
    return {
        "upload_id": upload_id,
        "filename": meta["filename"],
        "file_size": meta["file_size"],
        "total_chunks": meta["total_chunks"],
        "uploaded_chunks": uploaded_indices,
        "status": meta["status"],
        "task_id": meta.get("task_id"),
    }