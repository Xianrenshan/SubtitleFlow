"""发布（B站投稿）接口。

P0：读文案文件、读发布记录。
P1：落地投稿（上传 → 投稿在后台跑）、进度查询、分区与 Cookie 自检。
P2：定时发布（+2 小时 ~ +15 天，北京时间）与合集下拉。
契约见 docs/bilibili-upload-plan.md 第 4.3 / 4.4 节。

三条硬约束：
- 永不把 `bili.sessdata` / `bili.bili_jct` 下发到前端（等同账号密码）；
- 发布失败只改 PublishRecord，绝不碰 TaskDB 的任何字段；
- 未配置 Cookie 时提交必须明确 401，不能 500，也不能假装成功。
"""
import asyncio
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from backend.config import config_manager
from backend.database import AsyncSessionLocal, get_crop, get_crops, get_task
from backend.models import PublishBatch, PublishDraft, PublishRecord, TaskDB
from backend.publishing import client
from backend.publishing.draft import (
    SUMMARY_MAX_CHARS,
    TITLE_MAX_CHARS,
    TITLE_MAX_COUNT,
    TITLE_MIN_COUNT,
    parse_publish_json,
    parse_positive_int,
    publish_json_path,
    validate_tags,
)
from backend.publishing.service import (
    PublishError,
    bili_copyright,
    bili_credentials,
    load_publish,
    mark_cancelled,
    run_publish,
    update_publish,
)
from backend.utils.archive_service import ARCHIVED_MESSAGE

router = APIRouter()

# 占位状态：上传中/投稿中也算，同一 (task_id, crop_id) 不许重复提交；
# failed 刻意不纳入——失败后要能直接重试。
_BLOCKING_STATUSES = ("uploading", "submitting", "submitted", "published")

# 定时发布窗口：B站 侧规则，前端只是提前拦，后端才是准绳。
MIN_TIMING_LEAD = timedelta(hours=2)
MAX_TIMING_LEAD = timedelta(days=15)


class PublishSubmitRequest(BaseModel):
    task_id: str
    crop_id: str | None = None
    title: str
    summary: str | None = None
    tags: str | None = None
    tid: int | None = None
    cover_path: str | None = None
    timing: datetime | None = None   # 定时发布；naive 按服务器本地时区（北京时间）解释
    season_id: int | None = None     # 合集；0 / 空 = 不进合集
    copyright: int | None = None     # 版权声明：1=自制 / 2=转载；空 = 用配置默认值
    auto_archive: bool = False       # 投稿提交成功后自动归档（失败不推翻投稿）
    force: bool = False


def _bili_section() -> dict:
    """读取 `bili` 段；缺段或写错不炸，退回模板默认值（config.example.json）。"""
    config = config_manager.get_all()
    bili = config.get("bili")
    return bili if isinstance(bili, dict) else {}


def _publish_to_dict(record: PublishRecord) -> dict:
    return {
        "publish_id": record.publish_id,
        "task_id": record.task_id,
        "crop_id": record.crop_id,
        "video_path": record.video_path,
        "title": record.title,
        "status": record.status,
        "progress": record.progress,
        "bvid": record.bvid,
        "aid": record.aid,
        "cid": record.cid,
        "timing": record.timing.isoformat() if record.timing else None,
        "season_id": record.season_id,
        "batch_id": record.batch_id,
        "batch_seq": record.batch_seq,
        "error_message": record.error_message,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def normalize_timing(timing: datetime) -> datetime:
    """统一成服务器本地时间（北京时间）的 naive datetime。

    naive 一律按本地时区解释，**不当作 UTC**：前端日期选择器给的是不带时区的本地时间，
    当 UTC 处理会整体偏 8 小时。aware 的先转到本机时区再抹掉 tzinfo。
    """
    if timing.tzinfo is not None:
        return timing.astimezone().replace(tzinfo=None)
    return timing


def validate_timing(timing: datetime) -> datetime:
    """校验定时窗口（+2h ~ +15 天），越界 400 并说明规则；返回归一化后的本地时间。"""
    local = normalize_timing(timing)
    now = datetime.now()   # 服务器本地时间（本机为北京时间）
    earliest, latest = now + MIN_TIMING_LEAD, now + MAX_TIMING_LEAD
    if local < earliest:
        raise HTTPException(
            400,
            f"定时发布时间必须晚于当前时间 2 小时（北京时间），最早可选 "
            f"{earliest:%Y-%m-%d %H:%M:%S}")
    if local > latest:
        raise HTTPException(
            400,
            f"定时发布时间不能超过当前时间 15 天（北京时间），最晚可选 "
            f"{latest:%Y-%m-%d %H:%M:%S}")
    return local


def _bili_http_error(exc: client.BiliAPIError) -> HTTPException:
    """B站 错误 → HTTP：-101 → 401，-111 → 400，其余原样透出 code 与 message。"""
    if exc.kind == client.KIND_COOKIE_EXPIRED:
        return HTTPException(401, "Cookie 已失效，请重新获取 SESSDATA")
    if exc.kind == client.KIND_CSRF_INVALID:
        return HTTPException(400, "csrf 校验失败，请重新获取 bili_jct")
    return HTTPException(502, f"B站返回错误 {exc.code}: {exc.message}")


async def _publishes_of_task(task_id: str) -> list[PublishRecord]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord)
            .where(PublishRecord.task_id == task_id)
            .order_by(PublishRecord.created_at.desc())
        )
        return list(result.scalars().all())


async def _find_blocking_publish(task_id: str, crop_id: str | None) -> PublishRecord | None:
    """幂等校验：同一 (task_id, crop_id) 已有已投稿记录时不许再发。"""
    async with AsyncSessionLocal() as session:
        stmt = select(PublishRecord).where(
            PublishRecord.task_id == task_id,
            PublishRecord.status.in_(_BLOCKING_STATUSES),
        )
        stmt = stmt.where(PublishRecord.crop_id.is_(None) if not crop_id
                          else PublishRecord.crop_id == crop_id)
        result = await session.execute(stmt.order_by(PublishRecord.created_at.desc()))
        return result.scalars().first()


# ==================== 发布草稿（docs/publish-batch-plan.md 2.1 / 3） ====================

_TIMING_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_DRAFT_COLUMN_FIELDS = (
    "title", "summary", "tags", "tid", "copyright", "source",
    "crop_id", "timing", "season_id", "auto_archive",
)


async def _get_saved_draft(task_id: str) -> PublishDraft | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishDraft).where(PublishDraft.task_id == task_id))
        return result.scalar_one_or_none()


def _validate_draft_patch(body: dict) -> tuple[dict, list[str]]:
    """校验 PUT 草稿的部分字段，返回 (可写库字段, 错误列表)。

    规则与 `_publish.json` 一致；只校验/返回 body 里出现的键。
    `titles` 只做候选列表校验（表里只存选中的 title）。
    """
    cleaned: dict = {}
    errors: list[str] = []

    if "titles" in body and body["titles"] is not None:
        titles = body["titles"]
        if not isinstance(titles, list):
            errors.append(f"titles 必须是数组（{TITLE_MIN_COUNT}–{TITLE_MAX_COUNT} 条）")
        else:
            if not TITLE_MIN_COUNT <= len(titles) <= TITLE_MAX_COUNT:
                errors.append(
                    f"titles 需要 {TITLE_MIN_COUNT}–{TITLE_MAX_COUNT} 条，当前 {len(titles)} 条")
            for idx, title in enumerate(titles, 1):
                if not isinstance(title, str):
                    errors.append(f"titles 第 {idx} 条不是字符串")
                elif not title.strip():
                    errors.append(f"titles 第 {idx} 条为空")
                elif len(title.strip()) > TITLE_MAX_CHARS:
                    errors.append(
                        f"titles 第 {idx} 条超过 {TITLE_MAX_CHARS} 字（当前 {len(title.strip())}）")

    if "title" in body:
        value = body["title"]
        if value is None:
            cleaned["title"] = None
        elif not isinstance(value, str):
            errors.append("title 必须是字符串")
        elif not value.strip():
            errors.append("title 不能为空")
        elif len(value.strip()) > TITLE_MAX_CHARS:
            errors.append(f"title 超过 {TITLE_MAX_CHARS} 字（当前 {len(value.strip())}）")
        else:
            cleaned["title"] = value.strip()

    if "summary" in body:
        value = body["summary"]
        if value is None:
            cleaned["summary"] = None
        elif not isinstance(value, str):
            errors.append("summary 必须是字符串")
        elif not value.strip():
            errors.append("summary 不能为空")
        elif len(value.strip()) > SUMMARY_MAX_CHARS:
            errors.append(f"summary 超过 {SUMMARY_MAX_CHARS} 字（当前 {len(value.strip())}）")
        else:
            cleaned["summary"] = value

    if "tags" in body:
        value = body["tags"]
        if value is None:
            cleaned["tags"] = None
        else:
            tag_errors = validate_tags(value, label="tags", required=True)
            if tag_errors:
                errors.extend(tag_errors)
            else:
                cleaned["tags"] = [tag.strip() for tag in value]

    if "tid" in body:
        value = body["tid"]
        if value is None:
            cleaned["tid"] = None
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append("tid 必须是非负整数")
        else:
            cleaned["tid"] = value

    if "copyright" in body:
        value = body["copyright"]
        if value is None:
            cleaned["copyright"] = None
        elif isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2):
            errors.append("copyright 只接受 1（自制）或 2（转载）")
        else:
            cleaned["copyright"] = value

    if "source" in body:
        value = body["source"]
        if value is None:
            cleaned["source"] = None
        elif not isinstance(value, str):
            errors.append("source 必须是字符串")
        else:
            cleaned["source"] = value

    if "crop_id" in body:
        value = body["crop_id"]
        if value is None or value == "":
            cleaned["crop_id"] = None
        elif not isinstance(value, str):
            errors.append("crop_id 必须是字符串")
        else:
            cleaned["crop_id"] = value

    if "timing" in body:
        value = body["timing"]
        if value is None:
            cleaned["timing"] = None
        elif not isinstance(value, str) or not _TIMING_RE.match(value.strip()):
            errors.append("timing 必须是 YYYY-MM-DD HH:mm:ss")
        else:
            try:
                datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                errors.append("timing 必须是合法的 YYYY-MM-DD HH:mm:ss")
            else:
                cleaned["timing"] = value.strip()

    if "season_id" in body:
        value = body["season_id"]
        if value is None:
            cleaned["season_id"] = None
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append("season_id 必须是非负整数")
        else:
            cleaned["season_id"] = value

    if "auto_archive" in body:
        value = body["auto_archive"]
        if value is None:
            cleaned["auto_archive"] = None
        elif not isinstance(value, bool):
            errors.append("auto_archive 必须是布尔值")
        else:
            cleaned["auto_archive"] = value

    return cleaned, errors


def _saved_draft_values(saved: PublishDraft) -> dict:
    values = {}
    for field in _DRAFT_COLUMN_FIELDS:
        value = getattr(saved, field)
        if value is not None:
            values[field] = list(value) if field == "tags" else value
    return values


def _merge_draft(json_draft: dict | None, saved: PublishDraft | None) -> dict | None:
    """合并结果：草稿有值的键覆盖 json；草稿未填的字段由 json 兜底。

    tid / season_id 按「草稿（非 None）> json > 不带该键」处理：json 推荐的
    分区/合集要能传给前端，但用户已保存的选择优先；都没有时不带键，让前端
    回落到 bili.default_tid / default_season_id。
    """
    if saved is None and not isinstance(json_draft, dict):
        return None

    merged = dict(json_draft) if isinstance(json_draft, dict) else {}
    saved_values = _saved_draft_values(saved) if saved is not None else {}

    if saved is not None:
        if "title" not in saved_values:
            titles = merged.get("titles")
            if isinstance(titles, list) and titles and isinstance(titles[0], str):
                merged["title"] = titles[0]
        if "tags" not in saved_values:
            tags_suggest = merged.get("tags_suggest")
            if isinstance(tags_suggest, list):
                merged["tags"] = list(tags_suggest)

        merged.update(saved_values)
        if "tags" in saved_values:
            merged["tags_suggest"] = list(saved_values["tags"])

    for key in ("tid", "season_id"):
        if key in saved_values:
            merged[key] = saved_values[key]
            continue
        value = parse_positive_int(merged.get(key))
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


@router.put("/publish/draft/{task_id}")
async def save_publish_draft(task_id: str, body: dict = Body(...)):
    """保存草稿：body 为部分字段，只更新出现的键（未出现的保持原值）。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.archived_at is not None:
        raise HTTPException(409, ARCHIVED_MESSAGE)

    cleaned, errors = _validate_draft_patch(body if isinstance(body, dict) else {})
    if errors:
        raise HTTPException(422, "；".join(errors))

    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishDraft).where(PublishDraft.task_id == task_id))
        saved = result.scalar_one_or_none()
        if saved is None:
            saved = PublishDraft(task_id=task_id)
            session.add(saved)
        for field, value in cleaned.items():
            setattr(saved, field, value)
        saved.updated_at = datetime.utcnow()
        await session.commit()

    return {"task_id": task_id, "saved": True}


@router.get("/publish/draft/{task_id}")
async def get_publish_draft(task_id: str):
    """一次拿全弹窗所需数据：文案、校验错误、视频源、裁剪版、封面、发布记录。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")

    bili = _bili_section()
    bili_defaults = {
        "enabled": bool(bili.get("enabled", False)),
        "default_tid": int(bili.get("default_tid") or 0),
        "default_season_id": int(bili.get("default_season_id") or 0),
        "copyright": bili_copyright(),
    }
    if task.archived_at is not None:
        # 已归档：不读盘、不报错，返回结构化标记让前端置灰（方案 7.2）
        return {
            "task_id": task_id,
            "archived": True,
            "has_draft": False,
            "draft": None,
            "draft_source": "none",
            "errors": [],
            "video": {"original": task.output_video_path, "exists": False},
            "crops": [],
            "cover": task.cover_path,
            "publishes": [_publish_to_dict(r) for r in await _publishes_of_task(task_id)],
            "bili": bili_defaults,
        }

    source_name = task.original_filename or task.input_video_path or ""
    draft_path = publish_json_path(task_id, source_name)

    json_draft, errors = None, []
    if draft_path.is_file():
        try:
            json_draft, errors = parse_publish_json(draft_path.read_text(encoding="utf-8"))
        except OSError as exc:
            errors = [f"读取文案文件失败: {exc}"]

    saved = await _get_saved_draft(task_id)
    draft = _merge_draft(json_draft, saved)
    if saved is not None:
        draft_source = "saved"
    elif json_draft is not None:
        draft_source = "file"
    else:
        draft_source = "none"

    crops = [
        {
            "crop_id": crop.crop_id,
            "output_path": crop.output_path,
            "status": crop.status,
            "created_at": crop.created_at.isoformat() if crop.created_at else None,
        }
        for crop in await get_crops(task_id)
        if crop.status == "success" and crop.output_path
    ]

    original = task.output_video_path
    return {
        "task_id": task_id,
        "archived": False,
        "has_draft": draft is not None,
        "draft": draft,
        "draft_source": draft_source,
        "errors": errors,
        # 视频源：原版是否存在由前端展示，裁掉广告版在 crops 里
        "video": {"original": original,
                  "exists": bool(original) and Path(original).is_file()},
        "crops": crops,
        "cover": task.cover_path,
        "publishes": [_publish_to_dict(r) for r in await _publishes_of_task(task_id)],
        # 只给默认值，凭证永不下发
        "bili": bili_defaults,
    }


@router.get("/publish/by-task/{task_id}")
async def list_publishes_by_task(task_id: str):
    """该任务的全部发布记录（卡片上展示「已发布 BVxxxx」用）。"""
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return {
        "task_id": task_id,
        "publishes": [_publish_to_dict(r) for r in await _publishes_of_task(task_id)],
    }


@router.get("/publish/active")
async def list_active_publishes():
    """进行中的发布记录（pending / uploading / submitting），供处理中心合并显示与取消。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord)
            .where(PublishRecord.status.in_(("pending", "uploading", "submitting")))
            .order_by(PublishRecord.created_at.desc())
        )
        records = list(result.scalars().all())

    task_ids = {record.task_id for record in records}
    tasks: dict[str, TaskDB] = {}
    if task_ids:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(TaskDB).where(TaskDB.task_id.in_(task_ids)))
            tasks = {task.task_id: task for task in result.scalars().all()}

    items = []
    for record in records:
        task = tasks.get(record.task_id)
        items.append({
            "publish_id": record.publish_id,
            "task_id": record.task_id,
            "task_title": task.original_filename if task else None,
            "title": record.title,
            "progress": 0 if record.status == "pending" else record.progress,
            "status": record.status,
            "bvid": record.bvid,
            "batch_id": record.batch_id,
        })
    return items


# ==================== 发布批次队列（docs/publish-queue-plan.md 第 6 节） ====================

class PublishBatchRequest(BaseModel):
    task_ids: list[str]
    auto_archive_all: bool = False


async def _prepare_batch_item(task_id: str) -> tuple[dict | None, str | None]:
    """读任务 + 合并草稿，组装一条 pending 发布记录的草稿快照。

    返回 (快照, 跳过原因)：任一不满足条件都返回 (None, reason)，不建记录。
    """
    task = await get_task(task_id)
    if task is None:
        return None, "任务不存在"
    if task.status != "success":
        return None, f"任务状态不是成功（{task.status}）"
    if task.archived_at is not None:
        return None, ARCHIVED_MESSAGE

    source_name = task.original_filename or task.input_video_path or ""
    draft_path = publish_json_path(task_id, source_name)
    json_draft, _errors = None, []
    if draft_path.is_file():
        try:
            json_draft, _errors = parse_publish_json(draft_path.read_text(encoding="utf-8"))
        except OSError:
            json_draft = None
    saved = await _get_saved_draft(task_id)
    draft = _merge_draft(json_draft, saved) or {}

    title = draft.get("title")
    if not isinstance(title, str) or not title.strip():
        titles = draft.get("titles")
        if isinstance(titles, list) and titles and isinstance(titles[0], str):
            title = titles[0]
    title = title.strip() if isinstance(title, str) else ""
    if not title:
        return None, "标题为空"

    crop_id = draft.get("crop_id") or None
    if crop_id:
        crop = await get_crop(crop_id)
        if not crop or crop.task_id != task_id:
            return None, "裁剪版本不存在"
        if crop.status != "success" or not crop.output_path:
            return None, "裁剪版本尚未完成"
        video_path = crop.output_path
    else:
        video_path = task.output_video_path
    if not video_path or not Path(video_path).is_file():
        return None, "无成品视频"

    bili = _bili_section()
    tags_raw = draft.get("tags")
    if not isinstance(tags_raw, list):
        tags_raw = draft.get("tags_suggest") if isinstance(draft.get("tags_suggest"), list) else []
    tags = ",".join(str(tag).strip() for tag in tags_raw
                    if isinstance(tag, str) and tag.strip())

    tid = parse_positive_int(draft.get("tid")) or parse_positive_int(bili.get("default_tid"))
    if "season_id" in draft:
        season_id = parse_positive_int(draft.get("season_id"))
    else:
        season_id = parse_positive_int(bili.get("default_season_id"))

    copyright_value = draft.get("copyright")
    if copyright_value not in (1, 2):
        copyright_value = bili_copyright()

    source = draft.get("source")
    source = source.strip() if isinstance(source, str) else ""
    if not source:
        source = client.youtube_source_url(source_name) or ""
    if copyright_value == 2 and not source:
        return None, "文件名里找不到 11 位视频 ID，无法生成转载来源"

    timing = None
    raw_timing = draft.get("timing")
    if isinstance(raw_timing, str) and raw_timing.strip():
        try:
            parsed = datetime.strptime(raw_timing.strip(), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None, "timing 必须是合法的 YYYY-MM-DD HH:mm:ss"
        try:
            timing = validate_timing(parsed)
        except HTTPException as exc:
            return None, str(exc.detail)

    summary = draft.get("summary")
    return {
        "task_id": task_id,
        "crop_id": crop_id,
        "video_path": str(Path(video_path).resolve()),
        "title": title,
        "summary": summary if isinstance(summary, str) else None,
        "tags": tags,
        "tid": tid,
        "cover_path": task.cover_path,
        "timing": timing,
        "season_id": season_id,
        "copyright": copyright_value,
        "source": source,
    }, None


def _batch_to_dict(batch: PublishBatch) -> dict:
    return {
        "batch_id": batch.batch_id,
        "status": batch.status,
        "total": batch.total,
        "stop_requested": bool(batch.stop_requested),
        "auto_archive_all": bool(batch.auto_archive_all),
        "created_at": batch.created_at.isoformat() if batch.created_at else None,
        "updated_at": batch.updated_at.isoformat() if batch.updated_at else None,
    }


async def _batch_items_map(batch_ids: list[str]) -> dict[str, list[dict]]:
    if not batch_ids:
        return {}
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord)
            .where(PublishRecord.batch_id.in_(batch_ids))
            .order_by(PublishRecord.batch_seq.asc())
        )
        records = list(result.scalars().all())
        task_ids = {record.task_id for record in records}
        tasks: dict[str, TaskDB] = {}
        if task_ids:
            task_res = await session.execute(
                select(TaskDB).where(TaskDB.task_id.in_(task_ids)))
            tasks = {task.task_id: task for task in task_res.scalars().all()}

    grouped: dict[str, list[dict]] = {bid: [] for bid in batch_ids}
    for record in records:
        task = tasks.get(record.task_id)
        grouped.setdefault(record.batch_id, []).append({
            "publish_id": record.publish_id,
            "task_id": record.task_id,
            "batch_seq": record.batch_seq,
            "filename": task.original_filename if task else None,
            "title": record.title,
            "crop_id": record.crop_id,
            "status": record.status,
            "progress": 0 if record.status == "pending" else record.progress,
            "bvid": record.bvid,
            "error_message": record.error_message,
        })
    return grouped


@router.post("/publish/batch")
async def create_publish_batch(req: PublishBatchRequest):
    """批量发布入队：逐条读草稿建 pending 快照，合规的进队列，不合规的进 skipped。"""
    batch_id = str(uuid.uuid4())
    queued_items: list[dict] = []
    skipped: list[dict] = []
    for task_id in req.task_ids:
        payload, reason = await _prepare_batch_item(task_id)
        if payload is None:
            task = await get_task(task_id)
            skipped.append({
                "task_id": task_id,
                "filename": task.original_filename if task else None,
                "reason": reason or "不满足发布条件",
            })
            continue
        queued_items.append(payload)

    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        batch = PublishBatch(
            batch_id=batch_id,
            status="running" if queued_items else "done",
            total=len(queued_items),
            stop_requested=False,
            auto_archive_all=bool(req.auto_archive_all),
            created_at=now,
            updated_at=now,
        )
        session.add(batch)
        for seq, item in enumerate(queued_items, 1):
            session.add(PublishRecord(
                publish_id=str(uuid.uuid4()),
                task_id=item["task_id"],
                crop_id=item["crop_id"],
                video_path=item["video_path"],
                title=item["title"],
                summary=item["summary"],
                tags=item["tags"],
                tid=item["tid"],
                cover_path=item["cover_path"],
                timing=item["timing"],
                season_id=item["season_id"],
                status="pending",
                progress=0,
                batch_id=batch_id,
                batch_seq=seq,
                copyright=item["copyright"],
                source=item["source"],
            ))
        await session.commit()

    return {
        "batch_id": batch_id,
        "queued": len(queued_items),
        "total": len(req.task_ids),
        "skipped": skipped,
    }


@router.get("/publish/batch/active")
async def list_active_publish_batches():
    """当前 running / queued 的批次（含明细）。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishBatch)
            .where(PublishBatch.status.in_(("running", "queued")))
            .order_by(PublishBatch.created_at.asc())
        )
        batches = list(result.scalars().all())
    items_map = await _batch_items_map([batch.batch_id for batch in batches])
    return [
        {**_batch_to_dict(batch), "items": items_map.get(batch.batch_id, [])}
        for batch in batches
    ]


@router.get("/publish/batch/{batch_id}")
async def get_publish_batch(batch_id: str):
    """批次信息 + 明细。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishBatch).where(PublishBatch.batch_id == batch_id))
        batch = result.scalar_one_or_none()
    if batch is None:
        raise HTTPException(404, "发布批次不存在")
    items_map = await _batch_items_map([batch.batch_id])
    return {**_batch_to_dict(batch), "items": items_map.get(batch.batch_id, [])}


@router.post("/publish/batch/{batch_id}/stop")
async def stop_publish_batch(batch_id: str):
    """请求停止批次：worker 在条目之间检查，当前条不打断。"""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishBatch).where(PublishBatch.batch_id == batch_id))
        batch = result.scalar_one_or_none()
        if batch is None:
            raise HTTPException(404, "发布批次不存在")
        batch.stop_requested = True
        batch.updated_at = datetime.utcnow()
        await session.commit()
    return {"batch_id": batch_id, "stop_requested": True}


@router.post("/publish/submit")
async def submit_publish(req: PublishSubmitRequest):
    """建发布记录 + 起后台任务，立即返回 publish_id；B站 调用全在后台线程。"""
    task = await get_task(req.task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.archived_at is not None:
        raise HTTPException(409, ARCHIVED_MESSAGE)

    crop_id = req.crop_id or None   # 空串等同于原版，避免同一个视频被算成两个占位

    # 1. 视频源存在性：裁剪版必须是该任务下已完成的产物
    video_path = task.output_video_path
    if crop_id:
        crop = await get_crop(crop_id)
        if not crop or crop.task_id != req.task_id:
            raise HTTPException(404, "裁剪版本不存在")
        if crop.status != "success" or not crop.output_path:
            raise HTTPException(400, "该裁剪版本尚未完成，不能投稿")
        video_path = crop.output_path
    if not video_path or not Path(video_path).is_file():
        raise HTTPException(404, f"视频文件不存在，请先重新压制: {video_path or '未生成'}")

    # 2. 标题与转载来源（copyright=2 才需要 source；版权声明由用户选，代码不替他决定）
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(400, "标题不能为空")
    copyright_value = req.copyright if req.copyright in (1, 2) else bili_copyright()
    source_url = ""
    if copyright_value == 2:
        source_url = client.youtube_source_url(
            task.original_filename or task.input_video_path or "")
        if not source_url:
            raise HTTPException(
                400, "文件名里找不到 11 位视频 ID，无法生成转载来源（B站 转载投稿必须填源地址）")

    # 3. 定时发布：越界 400（前端也会拦，但这里才是准绳）
    timing = validate_timing(req.timing) if req.timing is not None else None

    # 4. Cookie：缺配置 → 401（不是 500，也不假装提交成功）
    try:
        bili_credentials()
    except PublishError as exc:
        raise HTTPException(401, str(exc))

    # 5. 幂等：同一视频不允许重复投稿，除非显式 force
    if not req.force:
        blocking = await _find_blocking_publish(req.task_id, crop_id)
        if blocking:
            raise HTTPException(
                409,
                f"该视频已投稿过（{blocking.status}，BV {blocking.bvid or '—'}），"
                f"确需重发请带 force=true",
            )

    publish_id = str(uuid.uuid4())
    async with AsyncSessionLocal() as session:
        session.add(PublishRecord(
            publish_id=publish_id,
            task_id=req.task_id,
            crop_id=crop_id,
            video_path=str(Path(video_path).resolve()),
            title=title,
            summary=req.summary,
            tags=req.tags,
            tid=req.tid,
            cover_path=req.cover_path,
            timing=timing,
            season_id=req.season_id or None,
            status="uploading",
            progress=0,
        ))
        await session.commit()

    asyncio.create_task(run_publish(publish_id, source_url, copyright_value,
                                    auto_archive=req.auto_archive))
    return {"publish_id": publish_id, "status": "uploading"}


@router.get("/publish/{publish_id}")
async def get_publish(publish_id: str):
    """弹窗轮询用：状态、进度、BV 号、失败原因。"""
    record = await load_publish(publish_id)
    if not record:
        raise HTTPException(404, "发布记录不存在")
    return _publish_to_dict(record)


@router.delete("/publish/{publish_id}")
async def cancel_publish(publish_id: str):
    """取消投稿：仅未提交前有效；已提交必须去 B 站删除。"""
    record = await load_publish(publish_id)
    if not record:
        raise HTTPException(404, "发布记录不存在")
    if record.status in ("submitted", "published"):
        raise HTTPException(409, "已提交，请去 B 站删除")
    if record.status == "cancelled":
        return {"publish_id": publish_id, "status": "cancelled"}
    if record.status not in ("uploading", "submitting"):
        raise HTTPException(409, f"当前状态不可取消: {record.status}")

    await update_publish(publish_id, status="cancelled")
    mark_cancelled(publish_id)
    return {"publish_id": publish_id, "status": "cancelled"}


@router.get("/bili/partitions")
async def list_bili_partitions(force: bool = False):
    """投稿分区树（进程内缓存 6 小时，force=true 强制刷新）。

    分区接口不认匿名会话：未配置 Cookie 直接 401，配置了就带凭证请求。
    """
    try:
        sessdata, bili_jct = bili_credentials()
    except PublishError as exc:
        raise HTTPException(401, str(exc))
    sess = client.make_session(sessdata, bili_jct)
    try:
        partitions = await asyncio.to_thread(client.fetch_partitions, sess, use_cache=not force)
    except client.BiliAPIError as exc:
        raise _bili_http_error(exc)
    return {"partitions": partitions}


@router.get("/bili/seasons")
async def list_bili_seasons():
    """合集列表（弹窗「合集」下拉）：未配置 Cookie 直接 401，配置了就带凭证请求。"""
    try:
        sessdata, bili_jct = bili_credentials()
    except PublishError as exc:
        raise HTTPException(401, str(exc))
    sess = client.make_session(sessdata, bili_jct)
    try:
        seasons = await asyncio.to_thread(client.list_seasons, sess)
    except client.BiliAPIError as exc:
        raise _bili_http_error(exc)
    return seasons


@router.post("/bili/check")
async def check_bili_login():
    """Cookie 自检：未配置 → 401，失效（-101）→ 401，csrf（-111）→ 400。"""
    try:
        sessdata, bili_jct = bili_credentials()
    except PublishError as exc:
        raise HTTPException(401, str(exc))
    sess = client.make_session(sessdata, bili_jct)
    try:
        await asyncio.to_thread(client.check_login, sess)
    except client.BiliAPIError as exc:
        raise _bili_http_error(exc)
    return {"ok": True, "message": "Cookie 有效"}
