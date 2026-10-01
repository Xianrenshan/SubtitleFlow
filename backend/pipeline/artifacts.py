"""产物路径推导：runner 与派活 API 共用的唯一命名逻辑。

文件名即接口（AGENTS.md）：产物文件名由 original_filename 推导，步骤之间只传文件，
任何一处单独改命名都会让下游读不到产物。历史上 runner 与跳步判定曾各自实现，
本模块把它们收口到一处，禁止再抄副本。
"""
import re
from pathlib import Path

from backend.config import PROJECT_ROOT

# 与旧 runner 实现保持一致：文件名（不含扩展名）做非法字符替换并截断
_MAX_STEM_LEN = 50

# 全部产物键（不含 base/output_dir）：用于存在性判断与派活清产物
_ARTIFACT_KEYS = ("en_srt", "en_txt", "words_json", "zh_srt", "meta", "video")


def safe_base_name(original_filename: str) -> str:
    stem = Path(original_filename).stem
    stem = re.sub(r'[\\/:*?"<>|]', '_', stem)
    return stem[:_MAX_STEM_LEN]


def artifact_paths(task_id: str, original_filename: str, output_root: Path | None = None) -> dict:
    """由 task_id + 原始文件名推导 `output/<task_id>/` 下全部产物路径。

    output_root 参数供 runner 传入（测试会 monkeypatch runner.PROJECT_ROOT），
    缺省用真实项目根。返回 dict 含 base（安全文件名）、output_dir 与各产物 Path。
    """
    root = output_root if output_root is not None else PROJECT_ROOT
    base = safe_base_name(original_filename)
    output_dir = root / "output" / task_id
    return {
        "base": base,
        "output_dir": output_dir,
        "en_srt": output_dir / f"{base}.srt",
        "en_txt": output_dir / f"{base}.txt",
        "words_json": output_dir / f"{base}_words.json",
        "zh_srt": output_dir / f"{base}_zh.srt",
        "meta": output_dir / f"{base}_meta.json",
        "video": output_dir / f"{base}_subtitled.mp4",
    }


def _is_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def expected_artifacts(task_row) -> dict:
    """由任务行推导产物路径与存在性（派活前置检查 / 清产物共用）。

    task_row 按 duck-typing 读 task_id / original_filename / input_video_path。
    exists 的判据与 runner 跳步逻辑一致：文件存在且非空——
    空文件对 runner 而言等于"没跑过"，派活前置检查必须同样口径，否则会放进一个
    必然假跑（跳步失效）或必然重跑识别的任务。
    """
    original = task_row.original_filename or task_row.input_video_path or ""
    paths = artifact_paths(task_row.task_id, original)
    return {
        **paths,
        "exists": {key: _is_nonempty_file(paths[key]) for key in _ARTIFACT_KEYS},
    }
