import asyncio
import time
from typing import Callable, Awaitable


async def heartbeat_updater(
    step_name: str,
    progress_callback: Callable[[str, int, float, float], Awaitable[None]],
    get_progress: Callable[[], int],
    get_eta: Callable[[], float] = None,
    interval: float = 1.0
):
    """
    周期性地调用 progress_callback，确保已用时间和 ETA 持续更新。
    ETA 仅在进度百分比变化时重新计算，其余时刻保持不变，避免波动。

    本协程自身就是那个长驻循环：调用方 create_task(heartbeat_updater(...)) 之后
    cancel 得到的 task，才能真正停掉它。不要在内部再包一层 create_task——
    那样被 cancel 的只是立刻完成的壳，循环会一直跑下去。
    """
    started_at = time.time()
    last_progress = -1
    cached_eta = None

    while True:
        elapsed = time.time() - started_at
        progress = get_progress()
        if progress != last_progress:
            # 进度变化，重新计算 ETA
            last_progress = progress
            if get_eta:
                cached_eta = get_eta()
            else:
                if progress > 0 and elapsed > 0:
                    total_estimated = (elapsed / progress) * 100
                    cached_eta = max(0, total_estimated - elapsed)
                else:
                    cached_eta = None
        # 每次心跳都发送当前已用时间和缓存的 ETA
        try:
            await progress_callback(step_name, progress, elapsed, cached_eta)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 写进度属于尽力而为：数据库抖动绝不能掀翻正在跑的流水线，
            # 更不能让异常从调用方的 finally 里冒出来盖住真实失败原因。
            print(f"[heartbeat] ⚠️ 进度写入失败，本次心跳丢弃: {type(e).__name__}: {e}")
        await asyncio.sleep(interval)