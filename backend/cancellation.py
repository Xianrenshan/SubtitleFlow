"""任务取消机制。

流水线的大头（Whisper / 翻译 / ffmpeg）都跑在 asyncio.to_thread 的同步线程里，
协程取消杀不掉线程，所以用"事件登记 + 检查点轮询"的协作式取消：

- API 层：`database.cancel_task` 置状态，`request(task_id)` 置事件；
- 流水线层：步骤之间（runner，异步）查状态，线程内部（翻译批循环、
  ffmpeg 进度循环）用 `is_cancelled(task_id)` 无副作用轮询。

Whisper 转录本身没有检查点（不可安全打断），转写完成后在下一个检查点止步。
"""
import threading


class PipelineCancelled(Exception):
    """流水线被取消。从同步线程函数里抛出，由 tasks.start_pipeline 捕获。"""


_events: dict = {}
_lock = threading.Lock()


def register(task_id: str) -> threading.Event:
    ev = threading.Event()
    with _lock:
        _events[task_id] = ev
    return ev


def unregister(task_id: str) -> None:
    with _lock:
        _events.pop(task_id, None)


def request(task_id: str) -> bool:
    """置位取消事件。返回是否命中正在运行的流水线（未登记说明还没起跑或已结束）。"""
    with _lock:
        ev = _events.get(task_id)
    if ev is not None:
        ev.set()
        return True
    return False


def is_cancelled(task_id: str) -> bool:
    """线程安全的轮询入口，供同步线程内的循环检查。"""
    with _lock:
        ev = _events.get(task_id)
    return ev is not None and ev.is_set()
