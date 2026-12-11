"""Phonon（fermion CLI）适配器：只负责产出与 run_whisper 同形状的词级时间戳。

刻意不 import fermion：一律走 CLI 子进程，导入本模块的环境（含测试）无需安装该包。
下游断句 / 翻译 / 压制完全复用现有实现，这里只替换"词级时间戳生产者"。
取舍：不复用 deepfilternet 降噪（实验确认不影响 Phonon 的上游输入质量）；
fermion 不吐中间进度，按音频时长与实测速度估算百分比（封顶 90%，结束置 100）。
"""
import json
import os
import shutil
import subprocess
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from backend.pipeline.asr import (
    DEFAULT_HOTWORD_LIMIT,
    DEFAULT_PHONON_MODEL,
    DEFAULT_PHONON_THREADS,
)

# 国内直连 huggingface.co 经常超时，首次自动下载模型必失败
HF_ENDPOINT = "https://hf-mirror.com"

# fermion CLI 不提供中间进度；这个倍率来自 6 核 Zen2 实测（约 14 倍实时），
# 只用于让进度条连续推进，误差由 90% 封顶兜住
PHONON_RTF = 14.0
PROGRESS_CAP = 90


def estimate_percent(elapsed: float, duration: float, rtf: float = PHONON_RTF) -> int:
    """按「音频时长 / 估算速度」推进百分比，封顶 90%，避免卡在 99%。"""
    if duration <= 0 or rtf <= 0:
        return PROGRESS_CAP
    total = duration / rtf
    if total <= 0:
        return PROGRESS_CAP
    return max(0, min(PROGRESS_CAP, int(100 * elapsed / total)))


def _wav_duration(path: Path) -> float:
    """读 16k 单声道 wav 的时长；读不出来就返回 0（进度直接按封顶值走）。"""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (OSError, EOFError, wave.Error):
        return 0.0



def prompt_to_hotwords(prompt: str, limit: int = DEFAULT_HOTWORD_LIMIT) -> list[str]:
    """Step 1 产出的逗号分隔专名表 -> Phonon 热词表（上限 25，Phonon-2 系列硬限制）。"""
    seen, out = set(), []
    for part in (prompt or "").split(","):
        term = part.strip().strip('"').strip("'")
        if len(term) < 2 or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
        if len(out) >= limit:
            break
    return out


def phonon_payload_to_result(payload: dict):
    """把 fermion --json 的输出转成 reconstruct_and_save 认识的鸭子类型结果。

    断句引擎只读 segments[].words[] 的 word/start/end，而且会自己扁平化，
    所以把全部词塞进一个合成 segment 就够了，不需要沿用它的 segment 边界。
    返回 (result, truncated)。
    """
    words = []
    for item in payload.get("words") or []:
        text = (item.get("text") or "").strip()
        if not text or item.get("start") is None or item.get("end") is None:
            continue
        words.append(SimpleNamespace(
            word=text, start=float(item["start"]), end=float(item["end"])))
    segments = [SimpleNamespace(words=words)] if words else []
    return SimpleNamespace(segments=segments), bool(payload.get("truncated"))


def find_fermion() -> str:
    """定位 fermion 可执行文件：PATH 优先，其次当前解释器旁边的 Scripts/bin。"""
    exe = shutil.which("fermion")
    if exe:
        return exe
    base = Path(sys.executable).parent
    for candidate in (base / "Scripts" / "fermion.exe", base / "bin" / "fermion"):
        if candidate.exists():
            return str(candidate)
    raise RuntimeError(
        "未找到 fermion 命令：请先执行 pip install -r requirements.txt（fermion-research）")


def _extract_audio(video_path: Path, wav_path: Path, config: dict) -> None:
    """抽 16k 单声道 wav：Phonon 只吃 16k，whisper 那条路径的 48k 降噪分支不适用。"""
    ffmpeg = (config.get("ffmpeg") or {}).get("executable") or "ffmpeg"
    cmd = [
        ffmpeg, "-y", "-v", "error", "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg 抽取 16k 音轨失败（exit {proc.returncode}）:\n{proc.stderr.strip()[-800:]}")


def _parse_payload(stdout: str) -> dict:
    """解析 fermion 的 JSON stdout；日志混进 stdout 时取首个 { 到最后一个 }。"""
    raw = (stdout or "").strip()
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            raw = raw[start:end + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"fermion 输出不是合法 JSON: {e}\n{(stdout or '')[-800:]}") from e


def run_phonon(video_path: Path, config: dict, prompt_text: str = "",
               output_dir: Path | None = None, progress_callback=None,
               progress_dict=None):
    """返回与 run_whisper 同形状的结果：result.segments[i].words[j].word/.start/.end"""
    video_path = Path(video_path)
    if output_dir is None:
        output_dir = video_path.parent / "output"
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    asr_cfg = config.get("asr") or {}
    model = asr_cfg.get("phonon_model") or DEFAULT_PHONON_MODEL
    threads = int(asr_cfg.get("phonon_threads") or DEFAULT_PHONON_THREADS)
    hotword_limit = int(asr_cfg.get("hotword_limit") or DEFAULT_HOTWORD_LIMIT)
    base = config.get("safe_base_name") or video_path.stem
    wav_path = output_dir / f"temp_{base}_phonon16k.wav"

    if progress_dict is not None:
        progress_dict["percent"] = 0
    if progress_callback:
        progress_callback(2, None)  # 先报"已开始"，之后按耗时估算推进

    try:
        fermion = find_fermion()
        _extract_audio(video_path, wav_path, config)

        hotwords = prompt_to_hotwords(prompt_text, hotword_limit) if prompt_text else []
        cmd = [fermion, "transcribe", model, str(wav_path), "--json"]
        if hotwords:
            cmd += ["--hotwords", ",".join(hotwords)]
        if threads > 0:
            cmd += ["--threads", str(threads)]

        env = dict(os.environ)
        # 显式设了 HF_ENDPOINT 就尊重用户的选择
        env.setdefault("HF_ENDPOINT", HF_ENDPOINT)

        thread_desc = threads if threads > 0 else "自动"
        print(f"[run_phonon] 跑 {model}（热词 {len(hotwords)} 个，线程 {thread_desc}）...")
        # fermion 不吐中间进度：放到后台线程跑，主线程按音频时长估算百分比，
        # 否则前端在整段转写期间一直停在"已开始"。
        duration = _wav_duration(wav_path)
        estimated_total = duration / PHONON_RTF if duration > 0 else 0.0
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                subprocess.run, cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env)
            while not future.done():
                elapsed = time.monotonic() - started
                percent = estimate_percent(elapsed, duration)
                eta = max(0.0, estimated_total - elapsed) if estimated_total else None
                if progress_dict is not None:
                    progress_dict["percent"] = percent
                if progress_callback:
                    progress_callback(percent, eta)
                time.sleep(1)
            proc = future.result()
        if proc.returncode != 0:
            raise RuntimeError(
                f"{model} 转写失败（exit {proc.returncode}）:\n{proc.stderr.strip()[-800:]}")

        payload = _parse_payload(proc.stdout)
    finally:
        # 16k 临时音轨只服务于本次转写，异常路径也必须清掉
        wav_path.unlink(missing_ok=True)

    result, truncated = phonon_payload_to_result(payload)
    if truncated:
        print("[run_phonon] ⚠️ fermion 报告 truncated=true：窗口 token 预算用尽，"
              "转写可能缺内容，请抽查该段字幕")
    if not result.segments:
        print("[run_phonon] ⚠️ 未探测到有效词级时间戳。")

    if progress_dict is not None:
        progress_dict["percent"] = 100
    if progress_callback:
        progress_callback(100, None)

    word_count = len(result.segments[0].words) if result.segments else 0
    print(f"[run_phonon] ✅ 词级时间戳提取完成（{word_count} 词），交由增量构建引擎处理。")
    return result
