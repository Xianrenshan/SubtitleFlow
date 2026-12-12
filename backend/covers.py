"""封面匹配：把封面文件名与任务视频文件名对上（纯函数，便于离线单测）。

规则与优先级见 docs/cover-upload-plan.md 第 3 节：视频ID 命中 > 归一化同名 > 相似度。
只做字符串层面判断，不读图片内容，也不拿扩展名参与比较（封面与视频扩展名天然不同）。
"""
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

# 11 位视频 ID：`Some Title [ijKC17MK8TE].mp4`
VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
# 封面文件名常见的尾部噪声词（"_封面" / "-cover" / " thumbnail" 等）
_NOISE_RE = re.compile(r"[_\-\s]*(封面|cover|thumbnail|thumb|poster)$", re.IGNORECASE)
SIMILARITY_FLOOR = 0.85

_METHOD_RANK = {"similarity": 1, "same_name": 2, "video_id": 3}


def extract_video_id(name: str) -> str | None:
    """从文件名里取 11 位视频 ID，取不到返回 None。"""
    match = VIDEO_ID_RE.search(unicodedata.normalize("NFKC", Path(name).stem))
    return match.group(1) if match else None


def normalize_stem(name: str) -> str:
    """文件名主干的归一化串：全角转半角、小写、去尾部噪声词、抹掉所有标点空白与下划线。"""
    stem = unicodedata.normalize("NFKC", Path(name).stem).lower()
    stem = _NOISE_RE.sub("", stem)
    return re.sub(r"[\W_]+", "", stem)


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _latest(cands: list[dict]) -> dict:
    """created_at 最大者优先；None 排最后（同一时刻保持原顺序由 max 的稳定性兜底）。"""
    return max(cands, key=lambda c: (c["created_at"] is not None, c["created_at"] or datetime.min))


def _best_hits(cover_name: str, prepared: list[dict]) -> tuple[list[dict], str | None, float]:
    """按 视频ID → 同名 → 相似度 的顺序取最高优先级的一组候选。"""
    cover_id = extract_video_id(cover_name)
    cover_norm = normalize_stem(cover_name)

    if cover_id:
        hits = [p for p in prepared if p["video_id"] == cover_id]
        if hits:
            return hits, "video_id", 1.0

    if not cover_norm:
        return [], None, 0.0

    hits = [p for p in prepared if p["norm"] == cover_norm]
    if hits:
        return hits, "same_name", 1.0

    scored = [(similarity(cover_norm, p["norm"]), p) for p in prepared if p["norm"]]
    scored = [(s, p) for s, p in scored if s >= SIMILARITY_FLOOR]
    if not scored:
        return [], None, 0.0
    top = max(s for s, _ in scored)
    return [p for s, p in scored if s == top], "similarity", round(top, 2)


def match_covers(cover_names: list[str], tasks: list[dict]) -> dict:
    """封面文件名 × 任务列表 → 匹配结果。tasks 每项需含 task_id / original_filename / created_at。

    返回 {"matches": [...], "unmatched": [...]}，两者各自保持 cover_names 的相对顺序。
    match 项：{"cover_name", "task_id", "task_filename", "method", "score", "note"}，
    method ∈ {"video_id", "same_name", "similarity"}，cover_name 为**原始文件名**。
    """
    prepared = []
    for t in tasks:
        filename = t.get("original_filename") or ""
        prepared.append({
            "task_id": t.get("task_id"),
            "task_filename": filename,
            "created_at": t.get("created_at"),
            "video_id": extract_video_id(filename),
            "norm": normalize_stem(filename),
        })

    # 第一步：逐张封面按优先级取候选，并解决"一张封面命中多个任务"
    picked = []
    for name in cover_names:
        hits, method, score = _best_hits(name, prepared)
        entry = {"cover_name": name, "task": None, "method": method, "score": score, "note": ""}
        if hits:
            entry["task"] = _latest(hits)
            duplicates = len(hits) - 1
            if duplicates > 0:
                entry["note"] = f"还有 {duplicates} 个同名任务"
        picked.append(entry)

    # 第二步：解决"多张封面命中同一任务"——按 method 优先级、再按 score 留最优
    by_task: dict[str, list[int]] = {}
    for idx, entry in enumerate(picked):
        if entry["task"]:
            by_task.setdefault(entry["task"]["task_id"], []).append(idx)

    winner_of: dict[str, int] = {}
    for task_id, idxs in by_task.items():
        winner_of[task_id] = max(
            idxs, key=lambda i: (_METHOD_RANK[picked[i]["method"]], picked[i]["score"], -i))

    matches, unmatched = [], []
    for idx, entry in enumerate(picked):
        if not entry["task"]:
            unmatched.append({"cover_name": entry["cover_name"], "note": ""})
            continue
        winner = winner_of[entry["task"]["task_id"]]
        if winner == idx:
            matches.append({
                "cover_name": entry["cover_name"],
                "task_id": entry["task"]["task_id"],
                "task_filename": entry["task"]["task_filename"],
                "method": entry["method"],
                "score": entry["score"],
                "note": entry["note"],
            })
        else:
            unmatched.append({
                "cover_name": entry["cover_name"],
                "note": f"目标已被 {picked[winner]['cover_name']} 占用",
            })

    return {"matches": matches, "unmatched": unmatched}
