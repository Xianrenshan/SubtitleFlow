from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from contextlib import asynccontextmanager
import asyncio
import sys

from backend.api import router as api_router
from backend.database import init_db
from backend.config import backend_config
from backend.tasks import consumer_loop
from backend.publishing.queue_worker import publish_queue_loop, recover_publish_queue


def _ensure_utf8_console():
    """stdout/stderr 被重定向到文件或管道时，Windows 会退回 locale 编码（中文机 = cp936），
    而 print 里大量 emoji ⇒ UnicodeEncodeError 抛在 to_thread 的 worker 线程里，把任务打成 failed。
    已是 UTF-8 的流（交互式控制台）不动。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if (getattr(stream, "encoding", "") or "").lower() in ("utf-8", "utf8"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass  # 流被替换成不可重配置的对象（如测试捕获），保持原样


_ensure_utf8_console()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时：初始化数据库
    await init_db()
    backend_config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    backend_config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    # 发布队列重启恢复必须在 worker 启动之前：先把上次中断的记录标失败、queued 批次翻 running
    await recover_publish_queue()
    
    # 启动后台消费者 + 发布队列 worker
    consumer_task = asyncio.create_task(consumer_loop())
    app.state.consumer_task = consumer_task
    publish_queue_task = asyncio.create_task(publish_queue_loop())
    app.state.publish_queue_task = publish_queue_task
    
    yield
    
    # 关闭时：取消消费者与发布队列 worker
    consumer_task.cancel()
    publish_queue_task.cancel()
    for task in (consumer_task, publish_queue_task):
        try:
            await task
        except asyncio.CancelledError:
            pass

app = FastAPI(title="Video Subtitle Flow API", lifespan=lifespan)

# API 路由
app.include_router(api_router, prefix="/api")

# 静态前端
frontend_path = Path(__file__).parent.parent / "frontend"
if frontend_path.exists():
    app.mount("/", StaticFiles(directory=str(frontend_path), html=True), name="frontend")