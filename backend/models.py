from datetime import datetime
from enum import Enum

from pydantic import BaseModel
from sqlalchemy import Column, String, Integer, DateTime, Float, JSON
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
