"""影子实验台的纯计算部分：解析字幕、统计形态、算 A/B 差异、转换 Phonon 结果。

刻意不 import fermion / whisper：这里只做数据换算，测试不用加载任何模型。
字幕格式解析复用 step3，不另写一份正则（格式是跨模块契约，抄副本迟早对不上）。
"""
import re
from difflib import SequenceMatcher
from pathlib import Path
from types import SimpleNamespace

from backend.pipeline.step3_analyze_and_translate import parse_subtitle_entries

_WORD = re.compile(r"[a-z0-9']+")


def parse_timestamp(ts: str) -> float:
    """'HH:MM:SS,mmm' -> 秒。只给统计用，不参与写盘。"""
    hms, ms = ts.split(",")
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _tokenize(entries: list[dict]) -> tuple[list[str], list[str]]:
    """字幕条目 -> 扁平词流 + 每个词所在条目的起始时间（用于定位差异）。"""
    words, times = [], []
    for entry in entries:
        for token in _WORD.findall(entry["text"].lower()):
            words.append(token)
            times.append(entry["start"])
    return words, times


def compare_word_stream(left: list[dict], right: list[dict], context: int = 6,
                        top: int = 20, min_block: int = 2) -> dict:
    """按词流对齐两套字幕，而不是按序号。

    字幕边界两边必然不同（同一句话可能被切成两条），按序号比只会得到一堆假差异。
    这里把全部词摊平后用 SequenceMatcher 对齐，只挑连续差异（>= min_block 个词）出来，
    单个虚词的口音差异直接忽略，免得报告被噪音淹没。
    """
    a, a_times = _tokenize(left)
    b, b_times = _tokenize(right)
    if not a or not b:
        return {"left_tokens": len(a), "right_tokens": len(b), "agreement": 0.0,
                "diff_words": len(a) + len(b), "block_count": 0, "blocks": []}

    matcher = SequenceMatcher(None, a, b, autojunk=False)
    blocks = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal" or (i2 - i1) + (j2 - j1) < min_block:
            continue
        start = a_times[i1] if i1 < len(a_times) else (b_times[j1] if j1 < len(b_times) else "")
        blocks.append({
            "time": start,
            "kind": tag,
            "left": " ".join(a[max(0, i1 - context):i2 + context]),
            "right": " ".join(b[max(0, j1 - context):j2 + context]),
            "left_diff": " ".join(a[i1:i2]),
            "right_diff": " ".join(b[j1:j2]),
        })
    blocks.sort(key=lambda x: -(len(x["left_diff"].split()) + len(x["right_diff"].split())))

    matched = sum(block.size for block in matcher.get_matching_blocks())
    return {
        "left_tokens": len(a),
        "right_tokens": len(b),
        "agreement": round(2 * matched / (len(a) + len(b)), 3),
        "diff_words": len(a) + len(b) - 2 * matched,
        "block_count": len(blocks),
        "blocks": blocks[:top],
    }


def load_entries(path: Path) -> list[dict]:
    """读 srt/txt（两者同格式），返回 index/start/end/text。"""
    return parse_subtitle_entries(Path(path))


def subtitle_stats(entries: list[dict], video_duration: float | None = None,
                   max_chars: int = 84, max_duration: float = 7.0) -> dict:
    """字幕形态体检：条目数、长度、时长、停顿、首尾覆盖。

    这几个阈值不是拍脑袋，就是 subtitle_reconstruction 的配置值：
    超了说明断句引擎的产物已经顶到硬约束上。
    """
    count = len(entries)
    if count == 0:
        return {"count": 0}

    lengths = [len(e["text"].replace("\n", " ")) for e in entries]
    durations = [parse_timestamp(e["end"]) - parse_timestamp(e["start"]) for e in entries]
    gaps = [
        parse_timestamp(cur["start"]) - parse_timestamp(prev["end"])
        for prev, cur in zip(entries, entries[1:])
    ]

    last_end = parse_timestamp(entries[-1]["end"])
    return {
        "count": count,
        "mean_chars": round(sum(lengths) / count, 1),
        "max_chars": max(lengths),
        "over_max_chars": sum(1 for n in lengths if n > max_chars),
        "max_duration": round(max(durations), 2),
        "over_max_duration": sum(1 for d in durations if d > max_duration + 1e-6),
        # 断句引擎最依赖"停顿 >= 0.3s"这个信号，所以单独看小于 0.3s 的相邻间隔
        "tight_gap_ratio": round(sum(1 for g in gaps if g < 0.3) / len(gaps), 3) if gaps else 0.0,
        "overlaps": sum(1 for g in gaps if g < -0.001),
        "first_start": entries[0]["start"],
        "last_end": entries[-1]["end"],
        "coverage": round(last_end / video_duration, 3) if video_duration else None,
    }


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


def prompt_to_hotwords(prompt: str, limit: int = 25) -> list[str]:
    """Step 1 产出的逗号分隔专名表 -> Phonon 热词表（上限 25）。"""
    seen, out = set(), []
    for part in prompt.split(","):
        term = part.strip().strip('"').strip("'")
        if not term or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
        if len(out) >= limit:
            break
    return out
