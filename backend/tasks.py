import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from backend.database import update_task, get_task, get_oldest_pending
from backend.pipeline.runner import run_pipeline
from backend.config import backend_config, config_manager
from backend.cancellation import PipelineCancelled

# 全局锁，保证同一时间只有一个消费者在取任务
_consumer_lock = asyncio.Lock()
_consumer_running = True  # 可控制停止

async def start_pipeline(task_id: str, video_path: Path):
    # 从数据库拿回原始文件名
    task_db = await get_task(task_id)

    # 阶段派活：按任务行上的 phase 决定跑到哪与落在哪个终态。
    # phase 缺省（历史行 NULL）按 full 解释；burn 映射为"跑全程"，只影响终态文案归属。
    phase = (task_db.phase if task_db else None) or "full"
    stop_after = {"asr": "asr", "translate": "translate"}.get(phase)
    stage_run = phase in ("asr", "translate", "burn")
    # 阶段跑不动下游产物字段：旧文件仍在、仍可下载（契约「阶段派活·不清下游」）；
    # 完整流程照旧在开头清空，避免上一轮旧路径残留误导。
    artifact_reset = {} if stage_run else {
        "output_video_path": None,
        "output_zh_srt": None,
        "output_en_srt": None,
        "output_meta": None,
    }

    # 始终读取当前最新全局配置
    current_config = config_manager.get_all()
    if task_db and task_db.original_filename:
        current_config["original_filename"] = task_db.original_filename

    # Step 0: 格式转换（仅非 MP4 时执行）
    if video_path.suffix.lower() != ".mp4":
        await update_task(
            task_id,
            task_config=current_config,
            status="processing",
            progress=0,
            current_step="格式转换",
            error_message=None,
            step_progress=0,
            step_elapsed_sec=None,
            eta_sec=None,
            step_started_at=datetime.utcnow(),
            **artifact_reset,
        )

        original_video_path = video_path
        mp4_path = video_path.with_suffix(".mp4")

        success, error_msg, method = await _convert_to_mp4(
            original_video_path, mp4_path, current_config
        )

        if success:
            print(f"[tasks] ✅ 格式转换成功（方式: {method}）")
            await update_task(task_id, input_video_path=str(mp4_path))
            video_path = mp4_path
            try:
                if original_video_path.exists():
                    original_video_path.unlink()
                    print(f"[tasks] 已删除原始文件: {original_video_path.name}")
            except Exception as e:
                print(f"[tasks] 删除原始视频文件失败: {e}")
        else:
            await update_task(
                task_id, status="failed",
                error_message=f"视频格式转换失败: {error_msg}"
            )
            return
    else:
        await update_task(
            task_id,
            task_config=current_config,
            status="processing",
            progress=0,
            current_step="准备开始",
            error_message=None,
            step_progress=0,
            step_elapsed_sec=None,
            eta_sec=None,
            step_started_at=None,
            **artifact_reset,
        )

    async def progress_callback(step_name: str, step_progress: int, step_elapsed_sec: float = None, eta_sec: float = None, force: bool = False):
        update_data = {
            "step_progress": step_progress,
            "step_elapsed_sec": step_elapsed_sec,
        }
        if force or eta_sec is not None:
            update_data["eta_sec"] = eta_sec
        await update_task(
            task_id,
            expected_step=step_name,
            **update_data
        )

    try:
        outputs = await run_pipeline(Path(video_path), current_config, progress_callback, stop_after=stop_after)
        # 阶段终态映射：识别→asr_done、翻译→translated，其余（full/burn）→ success
        stage_terminal = {"asr": ("asr_done", "识别完成"), "translate": ("translated", "翻译完成")}
        final_status, final_step = stage_terminal.get(phase, ("success", "完成"))
        artifact_fields = {
            "output_video_path": outputs.get("output_video_path"),
            "output_zh_srt": outputs.get("output_zh_srt"),
            "output_en_srt": outputs.get("output_en_srt"),
            "output_meta": outputs.get("output_meta"),
        }
        if stage_run:
            # 阶段跑只写本次产出的字段：runner 提前收尾的返回值不含未跑阶段的产物，
            # 不能拿 None 去覆盖下游旧产物的库字段。
            artifact_fields = {k: v for k, v in artifact_fields.items() if v is not None}
        await update_task(
            task_id,
            status=final_status,
            progress=100,
            current_step=final_step,
            error_message=None,
            **artifact_fields,
        )
    except PipelineCancelled as e:
        # 取消请求已由 API 层置为 cancelled，这里只需干净止步：
        # 不覆盖状态，也不向上抛——否则会被消费者误当成失败连坐其他排队任务。
        print(f"[tasks] 🛑 任务 {task_id} 已停止: {e}")
    except Exception as e:
        import traceback
        traceback.print_exc()
        await update_task(task_id, status="failed", error_message=str(e))
        raise

# ---------- 格式转换辅助函数（不变） ----------
async def _convert_to_mp4(input_path: Path, output_path: Path, config: dict) -> tuple:
    ffmpeg_cfg = config.get("ffmpeg", {})
    ffmpeg_path = ffmpeg_cfg.get("executable", "ffmpeg")
    
    if not ffmpeg_path:
        return False, "FFmpeg 可执行文件路径未配置", "none"
    if ffmpeg_path != "ffmpeg" and not Path(ffmpeg_path).exists():
        return False, f"FFmpeg 可执行文件不存在: {ffmpeg_path}", "none"

    # 尝试流复制
    copy_cmd = [
        ffmpeg_path, "-y",
        "-i", str(input_path),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_path)
    ]
    copy_success, copy_error = await _run_ffmpeg_cmd(copy_cmd, "流复制")
    if copy_success:
        if output_path.exists() and output_path.stat().st_size > 0:
            return True, "", "流复制(极速)"
        else:
            if output_path.exists():
                output_path.unlink(missing_ok=True)

    if output_path.exists():
        try:
            output_path.unlink()
        except:
            pass

    # 回退到快速重编码
    transcode_cmd = [
        ffmpeg_path, "-y",
        "-i", str(input_path),
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(output_path)
    ]
    transcode_success, transcode_error = await _run_ffmpeg_cmd(transcode_cmd, "快速重编码")
    if transcode_success:
        if output_path.exists() and output_path.stat().st_size > 0:
            return True, "", "快速重编码"
        else:
            return False, "重编码成功但输出文件异常", "快速重编码"
    else:
        return False, transcode_error, "快速重编码"

async def _run_ffmpeg_cmd(cmd: list, method_name: str) -> tuple:
    print(f"[tasks] 执行 {method_name}: {' '.join(cmd[:6])}...")
    def _run_sync():
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=3600,
                encoding='utf-8',
                errors='replace',
            )
            if result.returncode == 0:
                return True, ""
            else:
                error_detail = result.stderr or result.stdout or "无错误输出"
                if len(error_detail) > 1000:
                    error_detail = "..." + error_detail[-1000:]
                return False, error_detail
        except FileNotFoundError:
            return False, f"FFmpeg 可执行文件未找到: {cmd[0]}"
        except subprocess.TimeoutExpired:
            return False, f"FFmpeg {method_name} 超时（超过1小时）"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"
    try:
        success, error_msg = await asyncio.to_thread(_run_sync)
        if not success:
            print(f"[tasks] ❌ {method_name} 失败: {error_msg[:300]}")
        return success, error_msg
    except Exception as e:
        error_msg = f"{method_name} 线程异常: {type(e).__name__}: {e}"
        print(f"[tasks] ❌ {error_msg}")
        return False, error_msg

# ---------- 新增消费者协程 ----------
async def consumer_loop():
    """后台消费者：循环取 pending 任务并执行，遇错误终止后续 pending"""
    global _consumer_running
    while _consumer_running:
        async with _consumer_lock:
            task = await get_oldest_pending()
            if task is None:
                # 没有 pending 任务，休眠
                await asyncio.sleep(5)
                continue

            task_id = task.task_id
            video_path = Path(task.input_video_path)
            if not video_path.exists():
                # 源文件丢失，直接标记失败
                await update_task(task_id, status="failed", error_message="源视频文件丢失")
                continue

            print(f"[consumer] 开始处理任务 {task_id}")
            # 更新状态为 processing（消费者专用）
            await update_task(task_id, status="processing", progress=0, current_step="排队等待处理")

            try:
                # 执行流水线（内部会更新最终状态）
                await start_pipeline(task_id, video_path)
                # 执行成功，继续循环
            except Exception as e:
                # 失败隔离：start_pipeline 已把本任务标为 failed，
                # 排队中的其他任务照常处理（契约见 docs/product-contracts.md）
                print(f"[consumer] ❌ 任务 {task_id} 失败，继续处理下一个排队任务: {e}")

        # 每次处理完一个任务，短暂休眠避免空转
        await asyncio.sleep(1)