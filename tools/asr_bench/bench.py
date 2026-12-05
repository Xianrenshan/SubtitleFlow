"""ASR A/B 影子实验台：同一份视频，跑 whisper 与 Phonon，过同一条断句引擎，产出对照字幕与报告。

设计原则（见 docs 之外的约定）：
- 只在 tools/asr_bench/out/<task_id>/ 下写文件，绝不碰 output/ 与数据库；
- 两边都走 backend.pipeline.subtitle_reconstruction，比的是"最终字幕"而不是原始转写；
- 不加载模型也能 `--list` / 只跑判定逻辑，测试只覆盖 metrics.py 的纯函数。

用法（在项目根目录执行）：
    python -m tools.asr_bench.bench --list
    python -m tools.asr_bench.bench --task 04526213
    python -m tools.asr_bench.bench --task 04526213 --models phonon-2.5-en,phonon-2
    python -m tools.asr_bench.bench --task 04526213 --only phonon --no-prompt

前置：pip install -r tools/asr_bench/requirements-bench.txt
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.config import PROJECT_ROOT, config_manager
from backend.pipeline import subtitle_reconstruction
from backend.pipeline.artifacts import artifact_paths
from tools.asr_bench import metrics

OUT_ROOT = Path(__file__).resolve().parent / "out"
DEFAULT_MODELS = "phonon-2.5-en,phonon-2"


def _slug(name: str) -> str:
    return re.sub(r"[^0-9a-zA-Z]+", "_", name).strip("_")


def _connect_db() -> sqlite3.Connection:
    db_path = PROJECT_ROOT / "tasks.db"
    if not db_path.exists():
        raise SystemExit(f"找不到任务库: {db_path}")
    return sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)


def _find_task(task_arg: str) -> dict:
    """按完整 task_id 或前缀查任务。"""
    with _connect_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "select task_id, original_filename, input_video_path, status "
            "from tasks where task_id = ?", (task_arg,)
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "select task_id, original_filename, input_video_path, status "
                "from tasks where task_id like ? limit 5", (f"{task_arg}%",)
            ).fetchall()
    if not rows:
        raise SystemExit(f"没找到任务: {task_arg}")
    if len(rows) > 1:
        listing = "\n".join(f"  {r['task_id']}  {r['status']:<10} {r['original_filename']}" for r in rows)
        raise SystemExit(f"前缀命中多个任务，请写长一点：\n{listing}")
    return dict(rows[0])


def _list_tasks() -> None:
    with _connect_db() as conn:
        rows = conn.execute(
            "select task_id, original_filename, status from tasks "
            "where input_video_path is not null order by created_at"
        ).fetchall()
    for task_id, name, status in rows:
        print(f"{task_id}  {status:<10} {name}")
    print(f"\n共 {len(rows)} 条。用 --task <id 或前缀> 选中一条。")


def _resolve_video(task: dict) -> Path:
    raw = task.get("input_video_path")
    candidates = []
    if raw:
        p = Path(raw)
        candidates.append(p if p.is_absolute() else PROJECT_ROOT / p)
    candidates.append(PROJECT_ROOT / "uploads" / f"{task['task_id']}.mp4")
    for path in candidates:
        if path and path.exists():
            return path
    raise SystemExit(f"源视频不存在，试过: {[str(p) for p in candidates]}")


def _probe_duration(ffprobe: str, video: Path) -> float:
    cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration",
           "-of", "default=nw=1:nk=1", str(video)]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise SystemExit(f"ffprobe 失败: {out.stderr.strip()[:300]}")
    return float(out.stdout.strip())


def _ensure_wav(ffmpeg: str, video: Path, wav: Path, force: bool) -> None:
    if wav.exists() and not force:
        print(f"[bench] 复用已有音轨: {wav}")
        return
    print(f"[bench] 抽取 16k 单声道音轨 -> {wav.name}")
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(video), "-vn",
           "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", str(wav)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg 抽轨失败: {proc.stderr.strip()[:500]}")


def _build_prompt(task: dict, config: dict, out_dir: Path, use_llm: bool) -> str:
    """ASR 提示词：默认复用 Step 1 的 LLM 生成并缓存，保证两边拿到同一份词表。"""
    cache = out_dir / "prompt.txt"
    if cache.exists():
        return cache.read_text(encoding="utf-8").strip()
    if not use_llm:
        return ""
    from backend.pipeline.step1_generate_prompt import generate_prompt
    cfg = dict(config)
    cfg["original_filename"] = task.get("original_filename") or task["task_id"]
    print("[bench] 调用 Step 1 生成 ASR 提示词（一次，之后复用缓存）...")
    prompt = generate_prompt(_resolve_video(task), cfg)
    cache.write_text(prompt, encoding="utf-8")
    return prompt


def _render_srt(result, out_dir: Path, base: str, config: dict) -> Path:
    srt_path, _, _ = subtitle_reconstruction.reconstruct_and_save(result, out_dir, base, config)
    return srt_path


def _run_whisper(video: Path, config: dict, prompt: str, out_dir: Path, base: str) -> dict:
    from backend.pipeline import step2_whisper

    print("[bench] 跑 A 路径 faster-whisper（含模型加载）...")
    started = time.perf_counter()
    result = step2_whisper.run_whisper(video, config, prompt, out_dir)
    wall = time.perf_counter() - started
    srt_path = _render_srt(result, out_dir, base, config)
    return {"label": "A · faster-whisper", "wall": wall, "srt": srt_path,
            "asr_reported": None, "truncated": 0}


def _find_fermion() -> str | None:
    exe = shutil.which("fermion")
    if exe:
        return exe
    # pip 装在当前解释器旁边，但 Scripts 目录未必进了 PATH
    base = Path(sys.executable).parent
    for candidate in (base / "Scripts" / "fermion.exe", base / "bin" / "fermion"):
        if candidate.exists():
            return str(candidate)
    return None


def _run_phonon(model: str, wav: Path, config: dict, prompt: str, out_dir: Path, base: str,
                threads: int | None, hotword_limit: int) -> dict:
    fermion = _find_fermion()
    if not fermion:
        raise SystemExit("未找到 fermion 命令：先 pip install -r tools/asr_bench/requirements-bench.txt")

    hotwords = metrics.prompt_to_hotwords(prompt, hotword_limit) if prompt else []
    cmd = [fermion, "transcribe", model, str(wav), "--json"]
    if hotwords:
        cmd += ["--hotwords", ",".join(hotwords)]
    if threads:
        cmd += ["--threads", str(threads)]

    print(f"[bench] 跑 B 路径 {model}（热词 {len(hotwords)} 个）...")
    started = time.perf_counter()
    env = dict(os.environ)
    # 国内直连 huggingface.co 经常超时，默认走镜像；显式设了 HF_ENDPOINT 就尊重用户的
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)
    wall = time.perf_counter() - started
    if proc.returncode != 0:
        raise SystemExit(f"{model} 转写失败（exit {proc.returncode}）:\n{proc.stderr.strip()[:800]}")

    raw = proc.stdout.strip()
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        raw = raw[start:end + 1] if start != -1 and end > start else raw
    payload = json.loads(raw)
    (out_dir / f"phonon_{_slug(model)}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    result, truncated = metrics.phonon_payload_to_result(payload)
    srt_path = _render_srt(result, out_dir, base, config)
    return {"label": f"B · {model}", "wall": wall, "srt": srt_path,
            "asr_reported": payload.get("wall_seconds"),
            "truncated": 1 if truncated else 0,
            "words": len(payload.get("words") or [])}


def _fmt_seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _write_report(out_dir: Path, task: dict, video: Path, duration: float, prompt: str,
                  runs: list[dict], existing: dict | None, config: dict, wav_name: str) -> Path:
    sr_cfg = config.get("subtitle_reconstruction", {})
    max_chars = sr_cfg.get("max_clause_chars", 84)
    max_duration = sr_cfg.get("max_duration_sec", 7.0)

    lines = [
        "# ASR A/B 影子实验报告",
        "",
        f"- 任务: `{task['task_id']}`",
        f"- 视频: {video.name}",
        f"- 时长: {duration / 60:.1f} 分钟 ({duration:.1f} 秒)",
        f"- 热词/提示词: {prompt[:160] or '（未使用）'}",
        f"- 断句阈值: {max_chars} 字符 / {max_duration} 秒",
        "",
        "## 速度",
        "",
        "| 引擎 | ASR 墙钟 (秒) | RTF (音频秒/墙钟秒) | 相对 whisper | 模型自报 wall (秒) |",
        "|---|---|---|---|---|",
    ]
    whisper_wall = next((r["wall"] for r in runs if r["label"].startswith("A")), None)
    for run in runs:
        rtf = duration / run["wall"] if run["wall"] else 0
        speedup = f"{whisper_wall / run['wall']:.2f}x" if whisper_wall else "-"
        lines.append(
            f"| {run['label']} | {_fmt_seconds(run['wall'])} | {rtf:.1f}x | {speedup} | "
            f"{_fmt_seconds(run['asr_reported'])} |")

    lines += [
        "",
        "## 字幕形态",
        "",
        "| 指标 | " + " | ".join([r["label"] for r in runs] + (["现网产物"] if existing else [])) + " |",
        "|---" * (len(runs) + (2 if existing else 1)) + "|",
    ]

    def _cell(value, fmt):
        if value is None:
            return "-"
        return fmt.format(value) if isinstance(value, (int, float)) else str(value)

    def _row(name, key, fmt="{:.2f}"):
        cells = [_cell(run["stats"].get(key), fmt) for run in runs]
        if existing:
            cells.append(_cell(existing.get(key), fmt))
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    _row("条目数", "count", "{}")
    _row("平均字符", "mean_chars")
    _row("最长字符", "max_chars", "{}")
    _row(f"超 {max_chars} 字符条数", "over_max_chars", "{}")
    _row("最长时长 (秒)", "max_duration")
    _row(f"超 {max_duration} 秒条数", "over_max_duration", "{}")
    _row("相邻 <0.3s 间隔占比", "tight_gap_ratio", "{:.3f}")
    _row("时间轴重叠条数", "overlaps", "{}")
    _row("首条起点", "first_start", "{}")
    _row("末条终点", "last_end", "{}")
    _row("覆盖比例 (末/时长)", "coverage", "{:.3f}")

    truncated = [r for r in runs if r.get("truncated")]
    lines += ["", "## 丢字风险", ""]
    if truncated:
        for run in truncated:
            lines.append(f"- {run['label']}: `truncated=true`，有窗口 token 预算用尽，转写可能缺内容。")
    else:
        lines.append("- 无 `truncated=true`。")

    whisper_run = next((r for r in runs if r["label"].startswith("A")), None)
    phonon_runs = [r for r in runs if r["label"].startswith("B")]
    if whisper_run and phonon_runs:
        lines += ["", "## 词级差异（人眼优先看这些）", ""]
        for run in phonon_runs:
            diff = run["diff"]
            lines += [
                f"### {run['label']} vs whisper",
                "",
                f"- whisper {diff['left_tokens']} 词 / phonon {diff['right_tokens']} 词，"
                f"词级一致率 {diff['agreement']:.1%}，差异词 {diff['diff_words']} 个",
                f"- 连续差异段 {diff['block_count']} 处（单字差异已忽略），下列按差异词数排序",
                "",
                "| 时间 | whisper 上下文 | phonon 上下文 |",
                "|---|---|---|",
            ]
            for block in diff["blocks"][:20]:
                left = block["left"].replace("\n", " ")[:100]
                right = block["right"].replace("\n", " ")[:100]
                lines.append(f"| {block['time']} | {left} | {right} |")
            lines.append("")

    lines += [
        "## 判定清单",
        "",
        "- [ ] 19 分钟片长上 ASR 墙钟至少快 1.5x",
        "- [ ] 条目数差异 ≤10%，且无超出字符/时长硬约束的条目",
        "- [ ] 抽读 20 条：专名/数字错误不多于 whisper，语法破碎不明显更多",
        "- [ ] 无 truncated，首尾时间轴未漂移",
        "",
        f"音轨: `{wav_name}`；各引擎原始产物见同目录 `phonon_*.json` 与 `*.srt`。",
    ]

    report_path = out_dir / "report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def _load_existing_runs(out_dir: Path, base: str, args) -> list[dict]:
    """--recompare 用：从已落盘的 srt / phonon json 还原 runs，不跑模型。"""
    runs = []
    whisper_srt = Path(args.whisper_srt) if args.whisper_srt else out_dir / f"{base}_whisper.srt"
    if whisper_srt.exists():
        runs.append({"label": "A · faster-whisper（首轮复用）", "wall": args.whisper_wall,
                     "srt": whisper_srt, "asr_reported": None, "truncated": 0})
    for payload_path in sorted(out_dir.glob("phonon_*.json")):
        slug = payload_path.stem[len("phonon_"):]
        srt = out_dir / f"{base}_{slug}.srt"
        if not srt.exists():
            continue
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        model_name = (payload.get("model") or slug).split("/")[-1]
        runs.append({"label": f"B · {model_name}", "wall": payload.get("wall_seconds") or 0.0,
                     "srt": srt, "asr_reported": payload.get("wall_seconds"),
                     "truncated": 1 if payload.get("truncated") else 0})
    return runs


def main() -> None:
    parser = argparse.ArgumentParser(description="ASR A/B 影子实验（whisper vs Phonon）")
    parser.add_argument("--task", help="任务 id 或前缀")
    parser.add_argument("--list", action="store_true", help="列出可实验的任务")
    parser.add_argument("--only", choices=["all", "whisper", "phonon"], default="all")
    parser.add_argument("--models", default=DEFAULT_MODELS, help="逗号分隔的 Phonon 模型名")
    parser.add_argument("--threads", type=int, default=None, help="Phonon CPU 线程数（默认让它自己选）")
    parser.add_argument("--hotword-limit", type=int, default=25)
    parser.add_argument("--no-prompt", action="store_true", help="不调用 Step 1，两边都不用提示词")
    parser.add_argument("--force", action="store_true", help="强制重新抽取音轨")
    parser.add_argument("--whisper-srt", help="复用首轮 whisper 的 srt，跳过重跑（省 5 分钟）")
    parser.add_argument("--whisper-wall", type=float, default=0.0,
                        help="配合 --whisper-srt：首轮 whisper 的实测墙钟（秒）")
    parser.add_argument("--recompare", action="store_true",
                        help="不跑模型，只读已有 srt/json 重建报告（改了对比逻辑时用）")
    args = parser.parse_args()

    if args.list or not args.task:
        _list_tasks()
        return

    task = _find_task(args.task)
    video = _resolve_video(task)
    out_dir = OUT_ROOT / task["task_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    args.wav = out_dir / "audio_16k.wav"

    config = config_manager.get_all()
    config["original_filename"] = task.get("original_filename") or task["task_id"]
    ffmpeg = config.get("ffmpeg", {}).get("executable") or "ffmpeg"
    ffprobe = config.get("ffmpeg", {}).get("ffprobe") or "ffprobe"

    print(f"[bench] 任务 {task['task_id']} | {task.get('original_filename')}")
    duration = _probe_duration(ffprobe, video)
    base = f"{task['task_id'][:8]}_{_slug(task.get('original_filename') or 'clip')[:24]}"
    runs = []

    if args.recompare:
        cache = out_dir / "prompt.txt"
        prompt = cache.read_text(encoding="utf-8").strip() if cache.exists() else ""
        runs = _load_existing_runs(out_dir, base, args)
        print(f"[bench] 只重建报告：读到 {len(runs)} 份字幕")
    else:
        _ensure_wav(ffmpeg, video, args.wav, args.force)
        prompt = _build_prompt(task, config, out_dir, use_llm=not args.no_prompt)
        print(f"[bench] 音频 {duration / 60:.1f} 分钟，提示词 {len(prompt)} 字符")

        if args.only in ("all", "whisper"):
            if args.whisper_srt:
                reuse = Path(args.whisper_srt)
                if not reuse.exists():
                    raise SystemExit(f"--whisper-srt 指向的文件不存在: {reuse}")
                print(f"[bench] 复用首轮 whisper 产物: {reuse.name}")
                runs.append({"label": "A · faster-whisper（首轮复用）", "wall": args.whisper_wall,
                             "srt": reuse, "asr_reported": None, "truncated": 0})
            else:
                runs.append(_run_whisper(video, config, prompt, out_dir, f"{base}_whisper"))

        if args.only in ("all", "phonon"):
            for model in [m.strip() for m in args.models.split(",") if m.strip()]:
                runs.append(_run_phonon(model, args.wav, config, prompt, out_dir,
                                        f"{base}_{_slug(model)}", args.threads, args.hotword_limit))

    sr_cfg = config.get("subtitle_reconstruction", {})
    for run in runs:
        entries = metrics.load_entries(run["srt"])
        run["stats"] = metrics.subtitle_stats(
            entries, duration,
            max_chars=sr_cfg.get("max_clause_chars", 84),
            max_duration=sr_cfg.get("max_duration_sec", 7.0))
        run["entries"] = entries

    existing_stats = None
    production_srt = artifact_paths(task["task_id"], config["original_filename"], PROJECT_ROOT)["en_srt"]
    if production_srt.exists() and production_srt.stat().st_size > 0:
        existing_stats = metrics.subtitle_stats(
            metrics.load_entries(production_srt), duration,
            max_chars=sr_cfg.get("max_clause_chars", 84),
            max_duration=sr_cfg.get("max_duration_sec", 7.0))

    whisper_run = next((r for r in runs if r["label"].startswith("A")), None)
    if whisper_run:
        for run in runs:
            if run["label"].startswith("B"):
                run["diff"] = metrics.compare_word_stream(whisper_run["entries"], run["entries"])

    report = _write_report(out_dir, task, video, duration, prompt, runs,
                           existing_stats, config, args.wav.name)

    print("\n[bench] 完成。产物：")
    for run in runs:
        print(f"  {run['label']}: {run['srt']}")
    print(f"  报告: {report}")
    print("[bench] 注意：RTF 含模型加载；首次运行还会包含模型下载时间，看第二次的数字。")


if __name__ == "__main__":
    main()
