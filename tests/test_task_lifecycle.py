"""任务生命周期：取消登记表、流水线检查点、翻译批循环取消、数据库状态迁移。

行为契约见 docs/product-contracts.md。全部离线：
- 数据库走 conftest 注入的临时 sqlite，不碰开发库；
- 翻译取消用假传输层（手法同 test_translate_batch_routing.py）；
- runner 检查点测试用假 get_task + 临时 PROJECT_ROOT，不加载模型。
"""
import asyncio
import re
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import cancellation
from backend.cancellation import PipelineCancelled
from backend.database import (
    cancel_task, create_task, get_task, init_db, update_task, mark_upload_pending,
    register_batch_tasks, get_oldest_pending,
)
from backend.pipeline import runner, translate_online


@pytest.fixture(autouse=True)
def _db():
    asyncio.run(init_db())


def new_id():
    return uuid.uuid4().hex


# ========== 取消事件登记表 ==========
def test_registry_lifecycle():
    tid = new_id()
    assert not cancellation.is_cancelled(tid)
    assert cancellation.request(tid) is False, "未登记的任务不应命中"

    cancellation.register(tid)
    try:
        assert not cancellation.is_cancelled(tid)
        assert cancellation.request(tid) is True
        assert cancellation.is_cancelled(tid)
    finally:
        cancellation.unregister(tid)

    assert not cancellation.is_cancelled(tid), "反注册后不得再命中"


def test_registry_concurrent_requests():
    tid = new_id()
    cancellation.register(tid)
    try:
        threads = [threading.Thread(target=cancellation.request, args=(tid,)) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert cancellation.is_cancelled(tid)
    finally:
        cancellation.unregister(tid)


# ========== 进度写入的 expected_step 语义 ==========
def test_stale_progress_write_is_dropped_and_loud():
    """步骤匹配时照常写；步骤已前进则迟到的进度整条丢弃，并留下一行线索。

    丢掉"进度条不动"头号嫌疑的静默性：不匹配是有意为之（不能把进度写进别的步骤），
    但过去没有任何输出能指向这里。
    """
    async def scenario():
        tid = new_id()
        # status=processing：进度写入只发生在处理中，且不污染共享临时库上的队列断言
        await create_task(tid, "x.mp4", original_filename="x.mp4", status="processing")
        await update_task(tid, current_step="语音识别", step_progress=10)

        # 仍在同一步骤：进度应落库
        await update_task(tid, expected_step="语音识别", step_progress=50)
        matched = await get_task(tid)

        # 步骤已前进：迟到的进度必须被丢弃
        await update_task(tid, expected_step="分析与翻译", step_progress=99)
        return matched.step_progress, (await get_task(tid)).step_progress

    matched_progress, final_progress = asyncio.run(scenario())
    assert matched_progress == 50, "expected_step 命中时进度没写进去，测试本身失效"
    assert final_progress == 50, "expected_step 不匹配却仍把进度写进去了，会污染其他步骤"


def test_stale_progress_write_prints_hint(capsys):
    async def scenario():
        tid = new_id()
        # status=processing：进度写入只发生在处理中，且不污染共享临时库上的队列断言
        await create_task(tid, "x.mp4", original_filename="x.mp4", status="processing")
        await update_task(tid, current_step="语音识别", step_progress=10)
        await update_task(tid, expected_step="分析与翻译", step_progress=99)

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "进度更新丢弃" in out, "空更新静默无声，排错时不会有任何线索指向 expected_step"


# ========== runner 检查点 ==========
def test_runner_stops_when_task_cancelled_in_db(tmp_path, monkeypatch):
    """DB 状态为 cancelled（含行已被删除）时，流水线必须在第一个检查点止步。"""
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)

    async def fake_get_task(task_id):
        return None  # 行不存在（删除场景）或已取消，两种都必须止步

    monkeypatch.setattr(runner, "get_task", fake_get_task)

    async def callback(*args, **kwargs):
        pass

    async def scenario():
        with pytest.raises(PipelineCancelled):
            await runner.run_pipeline(tmp_path / f"{new_id()}.mp4", {}, callback)

    asyncio.run(scenario())


def test_runner_unregister_on_cancel(tmp_path, monkeypatch):
    """无论以何种方式退出，取消事件必须被反注册，不能泄漏。"""
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)

    async def fake_get_task(task_id):
        return SimpleNamespace(status="cancelled")

    monkeypatch.setattr(runner, "get_task", fake_get_task)

    async def callback(*args, **kwargs):
        pass

    async def scenario():
        tid = new_id()
        with pytest.raises(PipelineCancelled):
            await runner.run_pipeline(tmp_path / f"{tid}.mp4", {}, callback)
        assert not cancellation.is_cancelled(tid), "流水线退出后事件登记必须清理"

    asyncio.run(scenario())


# ========== 翻译批循环取消 ==========
def _batch_items(prompt):
    """从 prompt 里还原本批次的 [(序号, 原文)]。"""
    body = prompt.split("待翻译文本：\n", 1)[1]
    items = []
    for line in body.strip().split("\n"):
        m = re.match(r"\[(\d+)\]\s*(.*)", line.strip())
        if m:
            items.append((int(m.group(1)), m.group(2)))
    return items


def test_translate_batch_stops_before_next_batch(online_config, monkeypatch):
    """cancel_check 命中后：当前已发出的批次跑完，但绝不再发起下一批。"""
    calls = []

    def fake_send(**kwargs):
        items = _batch_items(kwargs["prompt"])
        calls.append([i for i, _ in items])
        return "\n".join(f"[{i}] 译{t}" for i, t in items)

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    online_config["online_api"]["max_lines"] = 2  # 6 行 → 3 批
    entries = [{"index": i + 1, "start": "0", "end": "1", "text": f"l{i + 1}"} for i in range(6)]

    state = {"checks": 0}

    def cancel_check():
        state["checks"] += 1
        return state["checks"] > 1  # 第一批放行，第二批起取消

    with pytest.raises(PipelineCancelled):
        translate_online.batch_translate_online(entries, online_config, cancel_check=cancel_check)

    assert calls == [[1, 2]], f"取消后不得再发起 API 调用，实际调用: {calls}"


def test_translate_batch_runs_normally_without_cancel_check(online_config, monkeypatch):
    """不传 cancel_check 时行为不变（默认路径回归）。"""
    def fake_send(**kwargs):
        items = _batch_items(kwargs["prompt"])
        return "\n".join(f"[{i}] 译{t}" for i, t in items)

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    entries = [{"index": i + 1, "start": "0", "end": "1", "text": f"l{i + 1}"} for i in range(3)]
    out = translate_online.batch_translate_online(entries, online_config)

    assert [e["text"] for e in out] == ["译l1", "译l2", "译l3"]


# ========== 数据库状态迁移 ==========
def test_cancel_task_transitions_and_rejects_terminal():
    async def scenario():
        tid = new_id()
        await create_task(tid, "video.mp4")

        assert await cancel_task(tid) is True
        assert (await get_task(tid)).status == "cancelled"
        assert (await get_task(tid)).current_step == "已取消"

        assert await cancel_task(tid) is False, "终态任务不得被再次取消"

    asyncio.run(scenario())


def test_cancel_task_leaves_success_untouched():
    async def scenario():
        tid = new_id()
        await create_task(tid, "video.mp4")
        await update_task(tid, status="success")

        assert await cancel_task(tid) is False
        assert (await get_task(tid)).status == "success"

    asyncio.run(scenario())


# ========== start_pipeline 不得把取消覆盖成失败 ==========
def test_start_pipeline_keeps_cancelled_status(monkeypatch):
    """真实时序：流水线跑着 → 停止接口置 cancelled → 检查点抛异常。
    start_pipeline 必须保持 cancelled，而不是把状态覆盖成 failed。"""
    from backend import tasks

    tid = new_id()

    async def scenario():
        await create_task(tid, str(Path("uploads") / f"{tid}.mp4"))

        async def fake_run_pipeline(video_path, config, callback, stop_after=None):
            # 模拟停止接口：先落库，再被检查点打断
            await update_task(tid, status="cancelled", current_step="已取消")
            raise PipelineCancelled("测试取消")

        monkeypatch.setattr(tasks, "run_pipeline", fake_run_pipeline)
        await tasks.start_pipeline(tid, Path(f"{tid}.mp4"))

        task_row = await get_task(tid)
        assert task_row.status == "cancelled", "取消不得被覆盖成 failed"
        assert task_row.current_step == "已取消"

    asyncio.run(scenario())


# ========== 提交即定序（批量队列） ==========
def test_register_batch_creates_uploading_with_batch_id():
    async def scenario():
        batch = uuid.uuid4().hex
        ids = await register_batch_tasks(batch, [
            {"task_id": new_id(), "filename": "a.mp4"},
            {"task_id": new_id(), "filename": "b.mp4"},
        ])
        for tid in ids:
            row = await get_task(tid)
            assert row.status == "uploading", "登记的任务应为上传中"
            assert row.batch_id == batch, "同批任务应共享 batch_id"

    asyncio.run(scenario())


def test_uploading_tasks_are_not_consumed():
    async def scenario():
        batch = uuid.uuid4().hex
        await register_batch_tasks(batch, [{"task_id": new_id(), "filename": "a.mp4"}])
        assert await get_oldest_pending() is None, "uploading 任务不得被消费者取走"

    asyncio.run(scenario())


def test_consumer_picks_tasks_in_submission_order():
    async def scenario():
        batch = uuid.uuid4().hex
        ids = await register_batch_tasks(batch, [
            {"task_id": new_id(), "filename": "a.mp4"},
            {"task_id": new_id(), "filename": "b.mp4"},
            {"task_id": new_id(), "filename": "c.mp4"},
        ])
        # 模拟全部上传完成 → 翻转 pending
        for tid in ids:
            await update_task(tid, status="pending")

        picked = []
        for _ in range(3):
            t = await get_oldest_pending()
            assert t is not None
            picked.append(t.task_id)
            await update_task(t.task_id, status="processing")

        assert picked == ids, "消费者必须按提交（选择）顺序取任务，而非上传完成顺序"

    asyncio.run(scenario())


def test_cancel_uploading_task():
    async def scenario():
        batch = uuid.uuid4().hex
        ids = await register_batch_tasks(batch, [{"task_id": new_id(), "filename": "a.mp4"}])
        assert await cancel_task(ids[0]) is True, "uploading 任务应可被停止"
        assert (await get_task(ids[0])).status == "cancelled"

    asyncio.run(scenario())


# ========== 停止即止损：上传后续不得复活已停止的任务 ==========
def test_mark_upload_pending_flips_uploading_to_pending():
    async def scenario():
        tid = new_id()
        await register_batch_tasks(uuid.uuid4().hex, [{"task_id": tid, "filename": "a.mp4"}])
        flipped = await mark_upload_pending(tid, "uploads/a.mp4", 123)
        return flipped, await get_task(tid)

    flipped, row = asyncio.run(scenario())
    assert flipped is True, "仍在 uploading 的记录没能翻转成 pending"
    assert row.status == "pending" and row.input_video_path == "uploads/a.mp4" and row.file_size == 123


def test_cancelled_task_is_not_resurrected_by_late_upload():
    """用户点过停止后，迟到的「上传完成」绝不能把它重新入队。

    契约：docs/product-contracts.md「停止 / uploading」。
    """
    async def scenario():
        tid = new_id()
        await register_batch_tasks(uuid.uuid4().hex, [{"task_id": tid, "filename": "a.mp4"}])
        assert await cancel_task(tid) is True

        flipped = await mark_upload_pending(tid, "uploads/a.mp4", 123)
        row = await get_task(tid)
        queued = await get_oldest_pending()
        return flipped, row, queued

    flipped, row, queued = asyncio.run(scenario())
    assert flipped is False, "已停止的任务被迟到的上传完成重新入队了"
    assert row.status == "cancelled" and row.current_step == "已取消", "停止状态被上传后续改写"
    assert queued is None or queued.task_id != row.task_id, "cancelled 记录仍会被消费者取走"
