"""心跳协程的生命周期契约。

钉住两件事（对应 docs/issue-backlog.md 的 P0-1）：
1. 按 runner.py 的用法（create_task 包一层 + 收尾 cancel）停止后，心跳必须真的不再回调；
2. 心跳回调抛异常既不能弄死心跳循环，也不能让异常冒到收尾的 await 上盖住真实失败原因。

历史形态：heartbeat_updater 内部再 create_task 一个循环后立刻 return，
被 cancel 的只是那个已完成的外层壳，内层循环跨任务永久累积。
"""
import asyncio

from backend.pipeline.heartbeat import heartbeat_updater


def test_heartbeat_stops_when_cancelled_like_runner_does():
    async def scenario():
        calls = {"n": 0}

        async def cb(step_name, progress, elapsed, eta):
            calls["n"] += 1

        # 与 runner.py 完全同构：create_task(heartbeat_updater(...)) 然后 cancel 得到的 task
        heartbeat_task = asyncio.create_task(
            heartbeat_updater("语音识别", cb, lambda: 42, interval=0.01)
        )
        await asyncio.sleep(0.06)
        assert calls["n"] > 0, "心跳一次都没跑，测试本身无效"

        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass

        count_at_cancel = calls["n"]
        await asyncio.sleep(0.08)
        leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return count_at_cancel, calls["n"], leftovers

    at_cancel, later, leftovers = asyncio.run(scenario())

    assert later == at_cancel, (
        f"cancel 后心跳仍在回调，多跑了 {later - at_cancel} 次 —— 协程泄漏回来了"
    )
    assert not leftovers, f"仍有未退出的后台任务: {leftovers}"


def test_progress_write_failure_keeps_heartbeat_alive_and_quiet():
    async def scenario():
        ticks = {"n": 0}

        async def flaky_cb(*_args):
            ticks["n"] += 1
            if ticks["n"] % 2 == 1:
                raise RuntimeError("database is locked")

        heartbeat_task = asyncio.create_task(
            heartbeat_updater("分析与翻译", flaky_cb, lambda: 7, interval=0.01)
        )
        await asyncio.sleep(0.05)
        first = ticks["n"]
        await asyncio.sleep(0.05)
        second = ticks["n"]

        escaped = None
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            escaped = e
        return first, second, escaped

    first, second, escaped = asyncio.run(scenario())

    assert second > first, "回调抛了一次异常就再没跑过 —— 心跳循环被进度写入拖死了"
    assert escaped is None, f"心跳异常冒到了收尾的 await 上，会盖住流水线真实失败原因: {escaped!r}"
