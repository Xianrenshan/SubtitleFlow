from datetime import datetime
from enum import Enum

from pydantic import BaseModel
from sqlalchemy import Column, String, Integer, DateTime, Float, JSON, Boolean
from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()


class TaskStatus(str, Enum):
    UPLOADING = "uploading"
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # 休眠态：没在跑，可被派活（见 docs/product-contracts.md「状态机」）
    UPLOADED = "uploaded"
    ASR_DONE = "asr_done"
    TRANSLATED = "translated"


class TaskDB(Base):
    __tablename__ = "tasks"

    task_id = Column(String, primary_key=True)
    status = Column(String, default=TaskStatus.PENDING.value)
    progress = Column(Integer, default=0)
    current_step = Column(String, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    input_video_path = Column(String)
    output_video_path = Column(String, nullable=True)
    output_zh_srt = Column(String, nullable=True)
    output_en_srt = Column(String, nullable=True)
    output_meta = Column(String, nullable=True)
    error_message = Column(String, nullable=True)
    task_config = Column(JSON, nullable=True)
    step_progress = Column(Integer, nullable=True)
    step_elapsed_sec = Column(Float, nullable=True)
    eta_sec = Column(Float, nullable=True)
    step_started_at = Column(DateTime, nullable=True)
    original_filename = Column(String, nullable=True)
    file_size = Column(Integer, nullable=True)  # 🆕 文件大小（字节）
    batch_id = Column(String, nullable=True)  # 🆕 批次标识：同一次提交的任务共享，供刷新后还原完整批次
    phase = Column(String, default="full")  # 🆕 本次要跑的阶段：asr / translate / burn / full，缺省（含 NULL 历史行）即 full
    run_group_id = Column(String, nullable=True)  # 🆕 执行组号：入队时写，自动模式=batch_id，派活=新 uuid，供刷新还原整组
    cover_path = Column(String, nullable=True)  # 封面图绝对路径（用户素材，不参与流水线与状态机）
    archived_at = Column(DateTime, nullable=True)  # 归档标记（NULL = 未归档）；不是状态，与 9 态正交


class TaskResponse(BaseModel):
    task_id: str
    status: TaskStatus
    progress: int
    current_step: str
    error_message: str | None = None
    download_urls: dict | None = None
    step_progress: int | None = None
    step_elapsed_sec: float | None = None
    eta_sec: float | None = None
    step_started_at: datetime | None = None
    phase: str | None = None
    run_group_id: str | None = None
    output_video_path: str | None = None
    output_zh_srt: str | None = None
    output_en_srt: str | None = None
    output_meta: str | None = None
    cover_path: str | None = None

    class Config:
        from_attributes = True


# ==================== 裁剪记录模型 ====================

class CropRecord(Base):
    __tablename__ = "crops"
    crop_id = Column(String, primary_key=True)
    task_id = Column(String, nullable=False, index=True)
    segments = Column(JSON, nullable=False)  # [{"start":"00:01:00","end":"00:02:00"},...]
    status = Column(String, default="processing")
    output_path = Column(String, nullable=True)
    error_message = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


# ==================== 发布记录模型（B站投稿，契约 docs/bilibili-upload-plan.md 3.2） ====================

class PublishRecord(Base):
    """一次投稿尝试。与 TaskDB 完全解耦：发布失败只改这里，不动任务状态机。"""
    __tablename__ = "publishes"

    publish_id = Column(String, primary_key=True)
    task_id = Column(String, nullable=False, index=True)
    crop_id = Column(String, nullable=True)        # 空 = 原版视频
    video_path = Column(String, nullable=False)    # 提交时实际使用的文件绝对路径
    title = Column(String, nullable=False)
    summary = Column(String, nullable=True)
    tags = Column(String, nullable=True)           # 逗号分隔
    tid = Column(Integer, nullable=True)           # 分区
    cover_path = Column(String, nullable=True)
    timing = Column(DateTime, nullable=True)       # 空 = 立即发布
    season_id = Column(Integer, nullable=True)     # 合集
    status = Column(String, default="draft")       # draft/pending/uploading/submitting/submitted/published/failed/cancelled
    progress = Column(Integer, default=0)          # 0-100，上传/提交进度
    bvid = Column(String, nullable=True)
    aid = Column(Integer, nullable=True)
    cid = Column(Integer, nullable=True)
    error_message = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 发布批次（docs/publish-queue-plan.md 3.2 / 3.3）：单条发布为 NULL
    batch_id = Column(String, nullable=True)
    batch_seq = Column(Integer, nullable=True)
    # 草稿快照里 run_publish 需要的两个字段（submit 时直接传参，队列必须落库）
    copyright = Column(Integer, nullable=True)
    source = Column(String, nullable=True)


# ==================== 发布批次模型（docs/publish-queue-plan.md 3.1） ====================

class PublishBatch(Base):
    """一次批量发布：status = queued / running / stopped / done。"""
    __tablename__ = "publish_batches"

    batch_id = Column(String, primary_key=True)
    status = Column(String, default="queued")
    total = Column(Integer, default=0)
    stop_requested = Column(Boolean, default=False)
    auto_archive_all = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ==================== 发布草稿模型（批量发布/草稿持久化，契约 docs/publish-batch-plan.md 2.1） ====================

class PublishDraft(Base):
    """一个任务的发布草稿（一对一，task_id 主键）。

    字段可空用于表达「用户没填」：GET draft 合并时草稿只覆盖有值的键，
    未填字段继续由 `_publish.json` 兜底（见 publish-batch-plan 2.2）。
    """
    __tablename__ = "publish_drafts"

    task_id = Column(String, primary_key=True)
    title = Column(String, nullable=True)
    summary = Column(String, nullable=True)
    tags = Column(JSON, nullable=True)
    tid = Column(Integer, nullable=True)
    copyright = Column(Integer, nullable=True)
    source = Column(String, nullable=True)
    crop_id = Column(String, nullable=True)
    timing = Column(String, nullable=True)
    season_id = Column(Integer, nullable=True)
    auto_archive = Column(Boolean, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
