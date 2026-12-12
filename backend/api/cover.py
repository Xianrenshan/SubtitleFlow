"""封面补传：上传暂存 → 匹配预览 → 确认绑定。

契约见 docs/cover-upload-plan.md 第 4 节与 docs/product-contracts.md「封面」：
封面是**用户素材**，与任务状态机完全解耦，只写 tasks.cover_path，不碰流水线产物。
磁盘布局全部在 uploads/covers/ 下（不能进 output/<task_id>/，那里会被"重新制作"清掉）。
"""
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.config import backend_config
from backend.covers import COVER_EXTS, match_covers
from backend.database import get_all_tasks, get_task, update_task
from backend.pipeline.artifacts import safe_base_name

router = APIRouter()

# 单张封面上限：误传视频的护栏（无 Pillow，不校验图片二进制内容）
MAX_COVER_BYTES = 20 * 1024 * 1024
# staging 里的序号前缀（同批同名文件靠它去重），进 pending 时剥掉
_STAGING_PREFIX_RE = re.compile(r"^\d{2}_")


def _covers_root() -> Path:
    return backend_config.UPLOAD_DIR / "covers"


def _staging_dir(batch_id: str) -> Path:
    return _covers_root() / "staging" / batch_id


def _pending_dir() -> Path:
    return _covers_root() / "pending"


def _safe_member_name(name: str) -> str:
    """只接受普通文件名：拒绝路径分隔符与 ..，防路径穿越。"""
    if not name or name in (".", "..") or ".." in name or Path(name).name != name:
        raise HTTPException(400, f"非法文件名: {name}")
    return name


def _pending_name(stored_name: str) -> str:
    """staging 名 -> 池子里展示的名字（剥掉序号前缀，用户看到的就是原名）。"""
    return _STAGING_PREFIX_RE.sub("", stored_name)


def _ext_or_400(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext not in COVER_EXTS:
        raise HTTPException(400, f"不支持的封面格式: {name}，支持: {', '.join(sorted(COVER_EXTS))}")
    return ext


async def _all_task_dicts() -> list[dict]:
    tasks, _ = await get_all_tasks(status=None, page=1, page_size=1000)
    return [
        {"task_id": t.task_id, "original_filename": t.original_filename, "created_at": t.created_at}
        for t in tasks
    ]


# ==================== 上传暂存 + 匹配预览 ====================
@router.post("/covers/upload")
async def upload_covers(files: list[UploadFile] = File(...)):
    """落盘到 staging，只算候选不写库；确认绑定后才落 pending 或任务封面。"""
    if not files:
        raise HTTPException(400, "未选择文件")

    # 先整批校验，再整批落盘：任一文件不合格则整批不落盘
    payload = []
    for f in files:
        display_name = Path(f.filename or "cover").name
        _ext_or_400(display_name)
        data = await f.read()
        if not data:
            raise HTTPException(400, f"文件为空: {display_name}")
        if len(data) > MAX_COVER_BYTES:
            raise HTTPException(413, f"封面超过 20MB: {display_name}")
        payload.append((display_name, data))

    batch_id = str(uuid.uuid4())
    staging = _staging_dir(batch_id)
    staging.mkdir(parents=True, exist_ok=True)

    stored = []
    for index, (display_name, data) in enumerate(payload):
        ext = Path(display_name).suffix.lower()
        stored_name = f"{index:02d}_{safe_base_name(display_name)}{ext}"
        (staging / stored_name).write_bytes(data)
        stored.append({"stored_name": stored_name, "display_name": display_name})

    result = match_covers([s["display_name"] for s in stored], await _all_task_dicts())

    # 匹配结果按 cover_name 回指到 staging 文件名（同批可能出现同名封面，按出现顺序取）
    queues: dict[str, list[str]] = {}
    for s in stored:
        queues.setdefault(s["display_name"], []).append(s["stored_name"])

    def pop_stored(display_name: str) -> str:
        return queues[display_name].pop(0)

    return {
        "batch_id": batch_id,
        "items": [
            {
                "stored_name": pop_stored(m["cover_name"]),
                "display_name": m["cover_name"],
                "task_id": m["task_id"],
                "task_filename": m["task_filename"],
                "method": m["method"],
                "score": m["score"],
                "note": m["note"],
            }
            for m in result["matches"]
        ],
        "unmatched": [
            {"stored_name": pop_stored(u["cover_name"]), "display_name": u["cover_name"]}
            for u in result["unmatched"]
        ],
    }


# ==================== 确认绑定 ====================
class CoverBinding(BaseModel):
    stored_name: str
    task_id: str


class CoverConfirmRequest(BaseModel):
    batch_id: str
    bindings: list[CoverBinding] = []
    unmatched_action: str = "keep"  # keep=进未匹配池，discard=丢弃


@router.post("/covers/confirm")
async def confirm_covers(req: CoverConfirmRequest):
    if req.unmatched_action not in ("keep", "discard"):
        raise HTTPException(400, f"未知处理方式: {req.unmatched_action}，支持: keep / discard")
    staging = _staging_dir(_safe_member_name(req.batch_id))
    if not staging.is_dir():
        raise HTTPException(404, "上传批次不存在或已确认过")

    bound, failed, kept, discarded = [], [], [], []

    for binding in req.bindings:
        # 路径穿越校验放在循环外语义上更严：一个非法名整批拒绝（封面上传是用户手动操作）
        stored_name = _safe_member_name(binding.stored_name)
        source = staging / stored_name
        if not source.is_file():
            failed.append({"stored_name": stored_name, "reason": "暂存文件不存在"})
            continue
        task = await get_task(binding.task_id)
        if not task:
            failed.append({"stored_name": stored_name, "reason": "任务不存在"})
            continue
        target = _covers_root() / f"{binding.task_id}{Path(stored_name).suffix.lower()}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)  # 重复补封面即覆盖，不累积
        if task.cover_path and Path(task.cover_path) != target:
            Path(task.cover_path).unlink(missing_ok=True)  # 换了扩展名的旧封面一并清掉
        shutil.move(str(source), str(target))
        await update_task(binding.task_id, cover_path=str(target))
        bound.append({"task_id": binding.task_id, "cover_path": str(target)})

    # 剩下的（未勾选 + 未匹配）按 unmatched_action 处理
    for leftover in sorted(p for p in staging.iterdir() if p.is_file()):
        if req.unmatched_action == "discard":
            leftover.unlink(missing_ok=True)
            discarded.append(_pending_name(leftover.name))
            continue
        pending = _pending_dir()
        pending.mkdir(parents=True, exist_ok=True)
        name = _pending_name(leftover.name)
        target = pending / name
        target.unlink(missing_ok=True)  # 同名直接覆盖
        shutil.move(str(leftover), str(target))
        kept.append(name)

    shutil.rmtree(staging, ignore_errors=True)
    return {"bound": bound, "failed": failed, "kept": kept, "discarded": discarded}


# ==================== 未匹配封面池 ====================
@router.get("/covers/pending")
async def list_pending_covers():
    pending = _pending_dir()
    if not pending.is_dir():
        return {"covers": []}
    files = [p for p in pending.iterdir() if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return {
        "covers": [
            {
                "name": p.name,
                "size": p.stat().st_size,
                "uploaded_at": datetime.fromtimestamp(
                    p.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
            for p in files
        ]
    }


class PendingBindRequest(BaseModel):
    name: str
    task_id: str


@router.post("/covers/pending/bind")
async def bind_pending_cover(req: PendingBindRequest):
    name = _safe_member_name(req.name)
    source = _pending_dir() / name
    if not source.is_file():
        raise HTTPException(404, "封面不存在")
    task = await get_task(req.task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    target = _covers_root() / f"{req.task_id}{Path(name).suffix.lower()}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    if task.cover_path and Path(task.cover_path) != target:
        Path(task.cover_path).unlink(missing_ok=True)  # 换了扩展名的旧封面一并清掉
    shutil.move(str(source), str(target))
    await update_task(req.task_id, cover_path=str(target))
    return {"task_id": req.task_id, "cover_path": str(target)}


@router.delete("/covers/pending/{name}")
async def delete_pending_cover(name: str):
    path = _pending_dir() / _safe_member_name(name)
    if not path.is_file():
        raise HTTPException(404, "封面不存在")
    path.unlink(missing_ok=True)
    return {"deleted": True}


@router.get("/covers/pending/{name}/preview")
async def preview_pending_cover(name: str):
    path = _pending_dir() / _safe_member_name(name)
    if not path.is_file():
        raise HTTPException(404, "封面不存在")
    return FileResponse(path)  # 内联展示：不带 filename


@router.get("/covers/pending/{name}/download")
async def download_pending_cover(name: str):
    path = _pending_dir() / _safe_member_name(name)
    if not path.is_file():
        raise HTTPException(404, "封面不存在")
    return FileResponse(path, filename=name)


# ==================== 任务封面预览 ====================
@router.get("/cover/{task_id}/preview")
async def preview_task_cover(task_id: str):
    task = await get_task(task_id)
    if not task or not task.cover_path or not Path(task.cover_path).is_file():
        raise HTTPException(404, "封面不存在")
    return FileResponse(task.cover_path)  # 内联展示：不带 filename
