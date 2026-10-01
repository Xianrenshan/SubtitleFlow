"""runner 按阶段提前收尾（stop_after）与阶段产物即时写库。

全部离线：四个 step 模块函数一律 monkeypatch，绝不加载 Whisper、不联网、不调 ffmpeg
（测试红线见 AGENTS.md / 方案第 0 节）。行为契约见 docs/product-contracts.md
「阶段派活」「产物下载与状态解耦」。
"""
import asyncio
import json
import threading
import uuid
from pathlib import Path

import pytest

from backend.cancellation import PipelineCancelled
from backend.database import create_task, get_task, init_db, update_task
from backend.pipeline import runner
from backend.pipeline import (
    step1_generate_prompt,
    step2_whisper,
    step3_analyze_and_translate,
    step4_burn_subtitles,
)


@pytest.fixture(autouse=True)
def _db():
    asyncio.run(init_db())


def new_id():
    return uuid.uuid4().hex


def _install_fake_steps(monkeypatch, calls, fake_whisper_result):
    """把四个 step 换成只记录调用的假实现。

    step2 返回假 Whisper 结果，让真实的 subtitle_reconstruction 引擎离线产出
    真实英字幕文件（跳步判定与写库断言都有据可依）；step3/4 落最小产物文件。
    """
    # 四个真实入口都是同步函数（runner 经 asyncio.to_thread 调用），假实现必须同为同步
    def fake_prompt(video_path, config):
        calls.append("step1")
        return "p"

    def fake_whisper(video_path, config, initial_prompt, output_dir, updater, progress):
        calls.append("step2")
        return fake_whisper_result([[("Hello", 0.0, 1.0), ("world", 1.0, 2.0)]])

    def fake_translate(en_txt_path, config, output_dir, updater, progress, _legacy=None, cancel_check=None):
        calls.append("step3")
        base = Path(en_txt_path).stem
        zh_srt = Path(output_dir) / f"{base}_zh.srt"
        zh_srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n\n", encoding="utf-8")
        meta = Path(output_dir) / f"{base}_meta.json"
        meta.write_text(json.dumps({"summary": "s"}), encoding="utf-8")
        return zh_srt, Path(output_dir) / f"{base}_zh.txt", meta

    def fake_burn(video_path, en_srt, zh_srt, output_dir, meta, config, updater, cancel_check=None):
        calls.append("step4")
        out = Path(output_dir) / f"{Path(en_srt).stem}_subtitled.mp4"
        out.write_bytes(b"v")
        return out

    monkeypatch.setattr(step1_generate_prompt, "generate_prompt", fake_prompt)
    monkeypatch.setattr(step2_whisper, "run_whisper", fake_whisper)
    monkeypatch.setattr(step3_analyze_and_translate, "run_analysis_and_translate", fake_translate)
    monkeypatch.setattr(step4_burn_subtitles, "burn_subtitles", fake_burn)


def _run(tmp_path, monkeypatch, fake_whisper_result, *, stop_after=None, pre_en=False):
    calls = []
    _install_fake_steps(monkeypatch, calls, fake_whisper_result)
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)

    tid = new_id()

    async def scenario():
        # status=processing：不污染共享临时库的队列断言，也让取消检查点放行
        await create_task(tid, str(tmp_path / f"{tid}.mp4"),
                          original_filename="demo vid.mp4", status="processing")
        if pre_en:
            out_dir = tmp_path / "output" / tid
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "demo vid.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHi\n\n", encoding="utf-8")

        async def cb(*a, **k):
            pass

        result = await runner.run_pipeline(
            tmp_path / f"{tid}.mp4", {"original_filename": "demo vid.mp4"}, cb,
            stop_after=stop_after)
        return result, await get_task(tid)

    result, row = asyncio.run(scenario())
    return calls, result, row


# ========== stop_after：只跑选中阶段，跑完即停 ==========
def test_stop_after_asr_skips_step3_step4_and_persists_en_srt(tmp_path, monkeypatch, fake_whisper_result):
    calls, result, row = _run(tmp_path, monkeypatch, fake_whisper_result, stop_after="asr")

    assert calls == ["step1", "step2"], "stop_after=asr 不得触发翻译或压制"
    assert result["stage_completed"] == "asr"
    assert result["output_en_srt"], "阶段收尾返回值应带英字幕路径"
    assert row.output_en_srt and Path(row.output_en_srt).exists(), "识别完成即写库，且文件真实存在"
    assert row.output_zh_srt is None and row.output_meta is None, "识别阶段不应写翻译产物字段"


def test_stop_after_translate_skips_step4(tmp_path, monkeypatch, fake_whisper_result):
    calls, result, row = _run(tmp_path, monkeypatch, fake_whisper_result, stop_after="translate")

    assert calls == ["step1", "step2", "step3"], "stop_after=translate 不得触发压制"
    assert result["stage_completed"] == "translate"
    assert row.output_en_srt and row.output_zh_srt and row.output_meta, "翻译完成即写库（含英字幕路径）"
    assert Path(row.output_zh_srt).exists() and Path(row.output_meta).exists()


def test_full_run_returns_all_outputs_and_no_stage_completed(tmp_path, monkeypatch, fake_whisper_result):
    calls, result, row = _run(tmp_path, monkeypatch, fake_whisper_result)

    assert calls == ["step1", "step2", "step3", "step4"], "无 stop_after 应跑完全程（旧行为回归）"
    assert result["stage_completed"] is None
    assert result["output_video_path"] and Path(result["output_video_path"]).exists()
    # 阶段产物即时写库在整条流水线上同样生效：en 在 Step2 后、zh/meta 在 Step3 后
    assert row.output_en_srt and row.output_zh_srt and row.output_meta


def test_skip_paths_also_persist_artifacts_immediately(tmp_path, monkeypatch, fake_whisper_result):
    """预置英字幕（跳过识别）派翻译：跳步路径同样要即时写库，不能只覆盖真跑路径。"""
    calls, result, row = _run(tmp_path, monkeypatch, fake_whisper_result,
                              stop_after="translate", pre_en=True)

    assert calls == ["step3"], "已有英字幕时应跳过识别（沿用已有字幕）"
    assert result["stage_completed"] == "translate"
    assert row.output_en_srt and Path(row.output_en_srt).exists()
    assert row.output_zh_srt and row.output_meta


# ========== 停止即止损在新路径下不破 ==========
def test_cancel_during_asr_does_not_report_stage_done(tmp_path, monkeypatch, fake_whisper_result):
    """Whisper 不可打断：转写期间被停止 → 转写跑完后必须在检查点止步，
    绝不能以 stage_completed=asr 的名义把 cancelled 任务写成正产完成。"""
    calls = []
    _install_fake_steps(monkeypatch, calls, fake_whisper_result)
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)

    tid = new_id()
    entered = threading.Event()   # 假转写已开始（模拟用户此刻点停止）
    release = threading.Event()   # 停止已落库，放行假转写"跑完"

    def fake_whisper_blocking(*args, **kwargs):
        calls.append("step2")
        entered.set()
        assert release.wait(timeout=10), "测试主协程未在限时内放行假转写"
        return fake_whisper_result([[("Hello", 0.0, 1.0)]])

    monkeypatch.setattr(step2_whisper, "run_whisper", fake_whisper_blocking)

    async def scenario():
        await create_task(tid, str(tmp_path / f"{tid}.mp4"),
                          original_filename="demo.mp4", status="processing")

        async def cb(*a, **k):
            pass

        pipeline = asyncio.create_task(
            runner.run_pipeline(tmp_path / f"{tid}.mp4",
                                {"original_filename": "demo.mp4"}, cb, stop_after="asr"))
        await asyncio.to_thread(entered.wait, 10)
        # 用户点停止：与 stop-after 接口同款写库动作
        await update_task(tid, status="cancelled", current_step="已取消")
        release.set()
        with pytest.raises(PipelineCancelled):
            await pipeline
        return await get_task(tid)

    row = asyncio.run(scenario())
    assert calls == ["step1", "step2"], "转写不可打断，但跑完必须止步"
    assert row.status == "cancelled" and row.current_step == "已取消", "取消状态不得被阶段完成覆盖"


# ========== 任务层：phase → stop_after → 终态映射 ==========
def _start_pipeline_with_phase(monkeypatch, phase_value, outputs, *, pre_artifacts=True):
    """跑一遍 start_pipeline（run_pipeline 打假），返回 (fake 收到的 stop_after, 任务行)。"""
    from backend import tasks

    tid = new_id()

    async def scenario():
        await create_task(tid, f"uploads/{tid}.mp4", original_filename="demo.mp4",
                          status="processing")
        # 预置"下游旧产物"字段 + phase：用于断言阶段跑不清下游、stop_after 映射正确
        await update_task(tid, phase=phase_value,
                          output_zh_srt="output/old/demo_zh.srt",
                          output_video_path="output/old/demo_subtitled.mp4")
        seen = {}

        async def fake_run_pipeline(video_path, config, callback, stop_after=None):
            seen["stop_after"] = stop_after
            return outputs

        monkeypatch.setattr(tasks, "run_pipeline", fake_run_pipeline)
        await tasks.start_pipeline(tid, Path(f"uploads/{tid}.mp4"))
        return seen, await get_task(tid)

    seen, row = asyncio.run(scenario())
    return seen["stop_after"], row


def test_start_pipeline_phase_asr_lands_asr_done(monkeypatch):
    stop_after, row = _start_pipeline_with_phase(
        monkeypatch, "asr", {"output_en_srt": "output/new/demo.srt", "stage_completed": "asr"})

    assert stop_after == "asr", "phase=asr 应映射为 stop_after=asr"
    assert row.status == "asr_done" and row.current_step == "识别完成"
    assert row.progress == 100
    assert row.output_en_srt == "output/new/demo.srt"
    assert row.output_zh_srt == "output/old/demo_zh.srt", "识别跑不得清翻译产物（不清下游）"
    assert row.output_video_path == "output/old/demo_subtitled.mp4", "识别跑不得清成品视频字段"


def test_start_pipeline_phase_translate_lands_translated(monkeypatch):
    stop_after, row = _start_pipeline_with_phase(
        monkeypatch, "translate",
        {"output_en_srt": "output/new/demo.srt", "output_zh_srt": "output/new/demo_zh.srt",
         "output_meta": "output/new/demo_meta.json", "stage_completed": "translate"})

    assert stop_after == "translate"
    assert row.status == "translated" and row.current_step == "翻译完成"
    assert row.output_zh_srt == "output/new/demo_zh.srt"
    assert row.output_video_path == "output/old/demo_subtitled.mp4", "翻译跑不得清成品视频字段"


def test_start_pipeline_phase_full_and_legacy_null_land_success(monkeypatch):
    for phase_value in ("full", None):
        stop_after, row = _start_pipeline_with_phase(
            monkeypatch, phase_value,
            {"output_video_path": "output/new/v.mp4", "output_zh_srt": "output/new/zh.srt",
             "output_en_srt": "output/new/en.srt", "output_meta": "output/new/meta.json",
             "stage_completed": None})

        assert stop_after is None, f"phase={phase_value} 应跑全程"
        assert row.status == "success" and row.current_step == "完成"
        assert row.output_video_path == "output/new/v.mp4"


def test_start_pipeline_phase_burn_lands_success(monkeypatch):
    stop_after, row = _start_pipeline_with_phase(
        monkeypatch, "burn",
        {"output_video_path": "output/new/v.mp4", "output_zh_srt": "output/new/zh.srt",
         "output_en_srt": "output/new/en.srt", "output_meta": "output/new/meta.json",
         "stage_completed": None})

    assert stop_after is None, "phase=burn 跑全程（压制本就是最后一段）"
    assert row.status == "success" and row.current_step == "完成"
