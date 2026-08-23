import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from backend.database import update_task, get_task, get_oldest_pending, get_all_pending_except, bulk_fail_pending
from backend.pipeline.runner import run_pipeline
from backend.config import backend_config, config_manager

# 全局锁，保证同一时间只有一个消费者在取任务
_consumer_lock = asyncio.Lock()
_consumer_running = True  # 可控制停止

async def start_pipeline(task_id: str, video_path: Path):
    # 从数据库拿回原始文件名
    task_db = await get_task(task_id)
    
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
            output_video_path=None,
            output_zh_srt=None,
            output_en_srt=None,
            output_meta=None,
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
            output_video_path=None,
            output_zh_srt=None,
            output_en_srt=None,
            output_meta=None,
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
        outputs = await run_pipeline(Path(video_path), current_config, progress_callback)
        update_data = {
            "status": "success",
            "progress": 100,
            "current_step": "完成",
            "output_video_path": outputs.get("output_video_path"),
            "output_zh_srt": outputs.get("output_zh_srt"),
            "output_en_srt": outputs.get("output_en_srt"),
            "output_meta": outputs.get("output_meta"),
            "error_message": None
        }
        await update_task(task_id, **update_data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        await update_task(task_id, status="failed", error_message=str(e))
        # 重新抛出异常，让消费者捕获并处理批量终止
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
                # 当前任务失败，已经由 start_pipeline 内部更新为 failed
                # 现在需要终止所有剩余的 pending 任务
                error_msg = f"批量处理因任务 {task_id} 失败而终止: {str(e)}"
                print(f"[consumer] ❌ 任务 {task_id} 失败，终止后续 pending")

                # 获取所有其他 pending 任务
                pending_list = await get_all_pending_except(task_id)
                if pending_list:
                    pending_ids = [t.task_id for t in pending_list]
                    await bulk_fail_pending(pending_ids, error_msg)
                    print(f"[consumer] 已终止 {len(pending_ids)} 个排队任务")
                # 继续循环（此时已无 pending，会进入休眠）
            # 如果 start_pipeline 内部出现未捕获异常，但我们已经捕获并处理，继续循环

        # 每次处理完一个任务，短暂休眠避免空转
        await asyncio.sleep(1)