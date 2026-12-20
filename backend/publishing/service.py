"""发布编排：上传 → 投稿，进度回写 PublishRecord。

硬约束（AGENTS.md / 方案第 4.4 节）：
- 发布失败**只改 PublishRecord**，绝不碰 TaskDB 的任何字段；
- B站 调用全是阻塞 IO，统一放进 `asyncio.to_thread`；
- 上传线程里的进度回调通过 `run_coroutine_threadsafe` 回到事件循环写库。
"""
import asyncio
import threading
from pathlib import Path

from sqlalchemy import select, update

from backend.config import config_manager
from backend.database import AsyncSessionLocal, get_task
from backend.models import PublishRecord
from backend.publishing import client
from backend.utils import archive_service

DEFAULT_CHUNK_MB = 8

# 取消标志：DELETE 接口置 status=cancelled 的同时打这个内存标记，
# 上传线程每片之间同步检查（不用每次查库）；DB 状态检查作为兜底。
_cancel_flags: set[str] = set()
_cancel_lock = threading.Lock()


def mark_cancelled(publish_id: str) -> None:
    with _cancel_lock:
        _cancel_flags.add(publish_id)


def clear_cancelled(publish_id: str) -> None:
    with _cancel_lock:
        _cancel_flags.discard(publish_id)


def is_cancelled(publish_id: str) -> bool:
    with _cancel_lock:
        return publish_id in _cancel_flags


class PublishError(Exception):
    """提交前就能判定的业务错误（凭证缺失、视频不存在等）。"""


def bili_settings() -> dict:
    """读 `bili` 段；缺段或类型不对退回空字典，不炸。"""
    section = config_manager.get_all().get("bili")
    return section if isinstance(section, dict) else {}


def bili_copyright() -> int:
    """版权声明：1=自制 / 2=转载。缺配置、类型不对或非法值一律按 2（转载）——与旧行为一致。"""
    try:
        value = int(bili_settings().get("copyright") or 2)
    except (TypeError, ValueError):
        return 2
    return value if value in (1, 2) else 2


def bili_credentials() -> tuple[str, str]:
    """取 Cookie。缺任一项立刻抛错——不允许先建记录再在后台失败。"""
    bili = bili_settings()
    sessdata = (bili.get("sessdata") or "").strip()
    bili_jct = (bili.get("bili_jct") or "").strip()
    if not sessdata or not bili_jct:
        raise PublishError("未配置 B站 Cookie（SESSDATA / bili_jct），请先到系统配置页填写")
    return sessdata, bili_jct


async def load_publish(publish_id: str) -> PublishRecord | None:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(PublishRecord).where(PublishRecord.publish_id == publish_id))
        return result.scalar_one_or_none()


async def update_publish(publish_id: str, **fields) -> None:
    if not fields:
        return
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(PublishRecord).where(PublishRecord.publish_id == publish_id).values(**fields))
        await session.commit()


async def _record_is_cancelled(publish_id: str) -> bool:
    """查发布记录当前是否已被置 cancelled（load_publish 在生产环境读 DB）。"""
    try:
        current = await load_publish(publish_id)
    except Exception:
        return False
    return getattr(current, "status", None) == "cancelled"


async def auto_archive_after_publish(publish_id: str, task_id: str) -> None:
    """投稿提交成功后自动归档：失败只写日志与 error_message，绝不推翻 submitted。

    调用点必须在封面/视频上传与投稿全部完成之后——归档会把 `output/<task_id>`
    整个搬走，提前调用会让后续读取产物失败。
    """
    try:
        task = await get_task(task_id)
        if task is None or task.archived_at is not None:
            return
        await archive_service.archive_task(task_id)
    except Exception as exc:  # 归档失败不推翻投稿：status 保持 submitted
        print(f"[publish] ⚠️ 自动归档失败 {publish_id[:8]}: {exc}")
        await update_publish(publish_id, error_message=f"投稿成功，但自动归档失败: {exc}")
    else:
        print(f"[publish] 已自动归档 task_id={task_id}")


async def run_publish(publish_id: str, source_url: str, copyright: int | None = None,
                      auto_archive: bool = False) -> None:
    """后台任务：封面 → 预上传 → 分片上传 → 投稿，全程回写进度。

    `source_url` 在提交时由任务原始文件名推导（转载必须带来源）；
    `copyright` 是本次投稿选择的版权声明（1=自制 / 2=转载），None 时退回配置默认值。
    `auto_archive` 为真时投稿提交成功后自动归档（归档失败不推翻投稿）。
    除自动归档需要查一次 `archived_at` 外不读 TaskDB，避免与任务状态机产生耦合。
    """
    record = await load_publish(publish_id)
    if record is None:
        print(f"[publish] ⚠️ 发布记录不存在，放弃: {publish_id}")
        return
    if getattr(record, "status", None) == "cancelled" or is_cancelled(publish_id):
        print(f"[publish] ⏹️ 已取消，跳过投稿: {publish_id[:8]}")
        clear_cancelled(publish_id)
        return

    loop = asyncio.get_running_loop()
    last_written = {"pct": -1}

    def cancelled_from_thread() -> bool:
        """上传线程里的取消检查：先看内存标记，再兜底查一次记录状态。"""
        if is_cancelled(publish_id):
            return True
        try:
            future = asyncio.run_coroutine_threadsafe(
                _record_is_cancelled(publish_id), loop)
            return bool(future.result(timeout=5))
        except Exception:
            return False

    def report(sent: int, total: int) -> None:
        """上传线程里的进度回调：只在百分比变化 ≥2 时写库，别把库当计数器刷。"""
        if cancelled_from_thread():
            raise client.UploadCancelled("上传已取消")
        pct = int(sent * 85 / total) if total else 0
        pct = max(0, min(89, pct))
        if pct - last_written["pct"] < 2:
            return
        last_written["pct"] = pct
        asyncio.run_coroutine_threadsafe(update_publish(publish_id, progress=pct), loop)

    try:
        sessdata, bili_jct = bili_credentials()
        video = Path(record.video_path)
        if not video.is_file():
            raise PublishError(f"视频文件不存在: {record.video_path}")

        chunk_mb = int(bili_settings().get("chunk_size_mb") or DEFAULT_CHUNK_MB)
        chunk_bytes = max(chunk_mb, 1) * 1024 * 1024

        sess = client.make_session(sessdata, bili_jct)
        await update_publish(publish_id, status="uploading", progress=0, error_message=None)
        print(f"[publish] ▶️ 开始投稿 {publish_id[:8]}: {video.name}")

        # 先自检 Cookie：-101 在这一步就暴露，不用等传完 1GB 文件
        await asyncio.to_thread(client.check_login, sess)

        cover_url = ""
        if record.cover_path and Path(record.cover_path).is_file():
            cover_url = await asyncio.to_thread(client.upload_cover, sess, record.cover_path)
        else:
            print(f"[publish] ⚠️ 无封面，按无封面投稿: {record.cover_path}")

        pre = await asyncio.to_thread(client.preupload, sess, str(video))
        await asyncio.to_thread(client.upload_chunks, sess, pre, str(video),
                                chunk_size=chunk_bytes, on_progress=report,
                                should_cancel=cancelled_from_thread)
        # 分片全部完成后、进入投稿阶段前再确认一次：已取消就不投稿。
        if is_cancelled(publish_id) or await _record_is_cancelled(publish_id):
            raise client.UploadCancelled("上传已取消")

        await update_publish(publish_id, status="submitting", progress=90)
        # 从这里开始 submit_archive 已发出：投稿阶段不可取消，忽略取消标志。
        season_id = record.season_id or None
        copyright_value = copyright if copyright in (1, 2) else bili_copyright()
        payload = client.build_archive_payload(
            title=record.title,
            desc=record.summary or "",
            tid=record.tid or 0,
            tag=record.tags or "",
            filename=client.archive_filename(pre["upos_uri"]),
            cid=pre["biz_id"],
            cover=cover_url,
            source=source_url,
            timing=record.timing,
            season_id=season_id,
            copyright=copyright_value,
        )
        try:
            result = await asyncio.to_thread(client.submit_archive, sess, payload)
        except client.BiliAPIError as exc:
            # 额外保险：带 season_id 被拒时去掉该字段重投一次，不让合集字段把整条稿子判死。
            if not season_id or exc.kind != client.KIND_OTHER or "season_id" not in payload:
                raise
            print(f"[publish] ⚠️ 带 season_id 投稿被拒（code={exc.code}），去掉字段重投 {publish_id[:8]}")
            payload.pop("season_id", None)
            result = await asyncio.to_thread(client.submit_archive, sess, payload)
        submitted_cid = result.get("cid") or pre["biz_id"]
        await update_publish(publish_id, status="submitted", progress=100,
                             bvid=result.get("bvid"), aid=result.get("aid"),
                             cid=submitted_cid)
        print(f"[publish] ✅ 投稿成功 {publish_id[:8]}: BV={result.get('bvid')}")

        # 投稿成功后无条件补一次合集：定时路径走 add 接口时 season_id 会被 B站 静默忽略，
        # 只靠「被拒才兜底」永远走不到这里。失败只写 error_message，绝不推翻投稿结果。
        if season_id:
            try:
                await asyncio.to_thread(client.add_to_season, sess, result.get("aid"),
                                        submitted_cid, season_id, record.title)
                print(f"[publish] 合集 season_id={season_id} 追加结果: 成功 ({publish_id[:8]})")
            except Exception as exc:  # 合集失败不推翻投稿：status 保持 submitted
                message = exc.user_message() if isinstance(exc, client.BiliAPIError) else str(exc)
                print(f"[publish] 合集 season_id={season_id} 追加结果: 失败 {message} ({publish_id[:8]})")
                await update_publish(publish_id,
                                     error_message=f"投稿成功，但加入合集失败: {message}")

        # 自动归档放在最后：此时封面、视频、投稿与合集补录都已完成，产物不再被读取。
        if auto_archive:
            await auto_archive_after_publish(publish_id, record.task_id)
    except client.UploadCancelled:
        print(f"[publish] ⏹️ 上传已取消 {publish_id[:8]}")
        await update_publish(publish_id, status="cancelled")
    except client.BiliAPIError as exc:
        print(f"[publish] ❌ B站错误 {publish_id[:8]}: code={exc.code} message={exc.message}")
        await update_publish(publish_id, status="failed", error_message=exc.user_message())
    except PublishError as exc:
        await update_publish(publish_id, status="failed", error_message=str(exc))
    except Exception as exc:  # 网络中断等意外：写进 error_message，不静默
        print(f"[publish] ❌ 发布失败 {publish_id[:8]}: {exc!r}")
        await update_publish(publish_id, status="failed",
                             error_message=f"{type(exc).__name__}: {exc}")
    finally:
        clear_cancelled(publish_id)
