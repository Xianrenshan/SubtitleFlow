import asyncio
import json
import shutil
from pathlib import Path
from typing import Callable, Awaitable, Dict

from backend.config import PROJECT_ROOT
from backend.pipeline import step1_generate_prompt, step2_whisper, step3_analyze_and_translate, step4_burn_subtitles, subtitle_reconstruction
from backend.pipeline.artifacts import artifact_paths
from backend.database import update_task, get_task
from backend.pipeline.heartbeat import heartbeat_updater
from backend.cancellation import PipelineCancelled, is_cancelled, register, unregister

async def run_pipeline(video_path: Path, config: dict, progress_callback: Callable[[str, int, float, float], Awaitable[None]],
                       stop_after: str | None = None) -> Dict[str, str]:
    """按阶段跑流水线。stop_after="asr"/"translate" 时在对应阶段完成后提前收尾
    （返回 dict 附 stage_completed），None/"burn"/"full" 跑完全程。"""
    task_id = video_path.stem
    original_filename = config.get("original_filename", video_path.name)

    register(task_id)
    cancel_check = lambda: is_cancelled(task_id)

    async def _raise_if_cancelled(where: str):
        # 双检查：事件捕获运行中收到的停止请求；
        # DB 状态兜住"事件还没注册就已被取消/删除"的竞态窗口。
        if is_cancelled(task_id):
            raise PipelineCancelled(f"任务 {task_id} 已停止（检查点: {where}）")
        task_row = await get_task(task_id)
        if task_row is None or task_row.status == "cancelled":
            raise PipelineCancelled(f"任务 {task_id} 已停止（检查点: {where}）")

    try:
        output_dir = PROJECT_ROOT / "output" / task_id
        output_dir.mkdir(parents=True, exist_ok=True)

        features = config.get("features", {})
        loop = asyncio.get_running_loop()

        # 预计算所有中间文件路径（命名逻辑收口在 artifacts.py，与派活 API 共用）
        paths = artifact_paths(task_id, original_filename, PROJECT_ROOT)
        safe_base_name = paths["base"]
        config["safe_base_name"] = safe_base_name
        en_srt_path = paths["en_srt"]
        en_txt_path = paths["en_txt"]
        words_json_path = paths["words_json"]
        zh_srt_path = paths["zh_srt"]
        meta_path = paths["meta"]

        # 中间文件存在性检测
        skip_step1_2 = en_srt_path.exists() and en_srt_path.stat().st_size > 0
        skip_step3 = zh_srt_path.exists() and zh_srt_path.stat().st_size > 0

        async def safe_cancel(heartbeat_task):
            if heartbeat_task:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    # 心跳自身的异常绝不能从 finally 冒出去，
                    # 否则会盖掉流水线真正的失败原因。
                    print(f"[runner] ⚠️ 心跳协程异常退出: {type(e).__name__}: {e}")

        def make_sync_updater(step_name: str):
            import time
            started = time.time()
            def update(progress: int, eta_sec: float = None):
                elapsed = time.time() - started
                asyncio.run_coroutine_threadsafe(
                    progress_callback(step_name, progress, elapsed, eta_sec), loop
                )
            return update

        async def set_step_started(step_name: str):
            from datetime import datetime
            await update_task(task_id, current_step=step_name, step_started_at=datetime.utcnow())

        # ========== Step 1 & 2: 生成 ASR 提示词 + 语音识别 ==========
        await _raise_if_cancelled("识别步骤前")
        if skip_step1_2:
            print(f"[runner] 检测到已有英文字幕，跳过识别步骤")
            await set_step_started("生成ASR提示词")
            await progress_callback("生成ASR提示词", 100, 0, None, force=True)
            await set_step_started("语音识别")
            await progress_callback("语音识别", 100, 0, None, force=True)
            if not en_txt_path.exists() or en_txt_path.stat().st_size == 0:
                shutil.copy2(str(en_srt_path), str(en_txt_path))
        else:
            # Step 1
            initial_prompt = ""
            if features.get("enable_asr_prompt", True):
                await set_step_started("生成ASR提示词")
                await progress_callback("生成ASR提示词", 0, 0, None, force=True)
                initial_prompt = await asyncio.to_thread(
                    step1_generate_prompt.generate_prompt, video_path, config
                )
                await progress_callback("生成ASR提示词", 100, 0, None, force=True)
            else:
                print("[runner] Step1 已关闭，跳过 ASR 提示词生成")

            # Step 2
            await set_step_started("语音识别")
            await progress_callback("语音识别", 0, 0, None, force=True)
            whisper_progress = {"percent": 0}
            updater2 = make_sync_updater("语音识别")
            heartbeat_task2 = asyncio.create_task(
                heartbeat_updater("语音识别", progress_callback, lambda: whisper_progress["percent"])
            )
            try:
                # ✅ 接收纯净的 result 对象
                result = await asyncio.to_thread(
                    step2_whisper.run_whisper, video_path, config, initial_prompt, output_dir, updater2, whisper_progress
                )
                # ✅ 调用增量构建引擎进行字幕打包
                if result and result.segments:
                    # _words.json 刻意保留产出：当前无消费者，留给未来的重切分/卡拉OK类需求
                    en_srt_path, en_txt_path, _ = await asyncio.to_thread(
                        subtitle_reconstruction.reconstruct_and_save, result, output_dir, safe_base_name, config
                    )
                else:
                    en_srt_path.touch()
                    en_txt_path.touch()
                    words_json_path.touch()
            finally:
                await safe_cancel(heartbeat_task2)
            await progress_callback("语音识别", 100, 0, None, force=True)

        # ========== Step 3: 分析与翻译 ==========
        await _raise_if_cancelled("翻译步骤前")
        # 识别阶段产物即时写库：识别一完成英字幕就可查可下，中途失败不丢已完成阶段。
        # 注意必须放在取消检查点之后：转写期间被停止的任务要在这里止步（保持 cancelled），
        # 绝不能以 stage_completed 的名义被写成正产完成（停止即止损）。
        await update_task(task_id, output_en_srt=str(en_srt_path))
        if stop_after == "asr":
            await progress_callback("阶段完成", 100, 0, None, force=True)
            return {"output_en_srt": str(en_srt_path), "stage_completed": "asr"}

        if skip_step3:
            print(f"[runner] 检测到已有中文字幕，跳过翻译步骤")
            await set_step_started("分析与翻译")
            await progress_callback("分析与翻译", 100, 0, None, force=True)
            if not meta_path.exists():
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump({"summary": "", "titles": [], "ads_segments": []}, f, ensure_ascii=False, indent=2)
        else:
            await set_step_started("分析与翻译")
            await progress_callback("分析与翻译", 0, 0, None, force=True)
            updater3 = make_sync_updater("分析与翻译")
            translate_progress = {"percent": 0}
            heartbeat_task3 = asyncio.create_task(
                heartbeat_updater("分析与翻译", progress_callback, lambda: translate_progress["percent"])
            )
            try:
                zh_srt_path_result, zh_txt_path, meta_path_result = await asyncio.to_thread(
                    step3_analyze_and_translate.run_analysis_and_translate, en_txt_path, config, output_dir, updater3, translate_progress, None,
                    cancel_check
                )
                zh_srt_path = zh_srt_path_result
                meta_path = meta_path_result
            finally:
                await safe_cancel(heartbeat_task3)
            await progress_callback("分析与翻译", 100, 0, None, force=True)

        # ========== Step 4: 压制字幕 ==========
        await _raise_if_cancelled("压制步骤前")
        # 翻译阶段产物即时写库；若只派了翻译，到此收尾（同理必须在取消检查点之后）
        await update_task(task_id, output_zh_srt=str(zh_srt_path), output_meta=str(meta_path))
        if stop_after == "translate":
            await progress_callback("阶段完成", 100, 0, None, force=True)
            return {"output_en_srt": str(en_srt_path), "output_zh_srt": str(zh_srt_path),
                    "output_meta": str(meta_path), "stage_completed": "translate"}

        old_ass = output_dir / "temp_bilingual.ass"
        if old_ass.exists():
            try: old_ass.unlink()
            except Exception: pass

        old_video = output_dir / f"{safe_base_name}_subtitled.mp4"
        if old_video.exists():
            try: old_video.unlink()
            except Exception: pass

        await set_step_started("压制字幕")
        await progress_callback("压制字幕", 0, 0, None, force=True)
        updater4 = make_sync_updater("压制字幕")
        output_video = await asyncio.to_thread(
            step4_burn_subtitles.burn_subtitles, video_path, en_srt_path, zh_srt_path, output_dir, meta_path, config, updater4,
            cancel_check
        )
        await progress_callback("压制字幕", 100, 0, None, force=True)
        await progress_callback("全部完成", 100, 0, None, force=True)

        return {
            "output_video_path": str(output_video),
            "output_zh_srt": str(zh_srt_path),
            "output_en_srt": str(en_srt_path),
            "output_meta": str(meta_path),
            "stage_completed": None,
        }
    finally:
        unregister(task_id)
