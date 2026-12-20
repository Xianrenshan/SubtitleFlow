"""`_publish.json` 的读取与校验：全部纯函数，不联网、不写盘。

契约见 docs/bilibili-upload-plan.md 第 3.1 节，交付标准见
docs/video-distribution-copy-json-sop.md。校验只产出错误列表，**绝不静默丢弃**：
文案不合规时由弹窗逐条标红，让 Agent 改文件重写。
"""
import json
import re
from pathlib import Path

from backend.pipeline.artifacts import artifact_paths

PUBLISH_FILENAME_SUFFIX = "_publish.json"

TITLE_MIN_COUNT = 2
TITLE_MAX_COUNT = 6
TITLE_MAX_CHARS = 80
SUMMARY_MAX_CHARS = 2000
TAG_MIN_COUNT = 1
TAGS_MAX_COUNT = 10
TAGS_MAX_CHARS = 200

# 与流水线 srt 时间轴同款：HH:MM:SS,mmm（毫秒固定 3 位）
_TIMECODE_RE = re.compile(r"^\d{2}:\d{2}:\d{2},\d{3}$")


def publish_json_path(task_id: str, original_filename: str,
                      output_root: Path | None = None) -> Path:
    """`output/<task_id>/<base>_publish.json`。

    base 与流水线产物同源（artifacts.safe_base_name），不另写一套命名。
    output_root 仅供测试传入临时根目录，缺省用项目根。
    """
    paths = artifact_paths(task_id, original_filename, output_root)
    return paths["output_dir"] / f"{paths['base']}{PUBLISH_FILENAME_SUFFIX}"


def parse_timecode(text: str) -> float:
    """`HH:MM:SS,mmm` → 秒（float）。格式不对直接抛 ValueError，不静默变 0。"""
    if not isinstance(text, str) or not _TIMECODE_RE.match(text.strip()):
        raise ValueError(f"时间轴格式必须是 HH:MM:SS,mmm: {text!r}")
    hours, minutes, rest = text.strip().split(":")
    seconds, millis = rest.split(",")
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000


def parse_positive_int(value) -> int | None:
    """正整数或纯数字字符串 → int；其余（bool / 0 / 负数 / 浮点 / 其他字符串）→ None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        number = int(value.strip())
        return number if number > 0 else None
    return None


def validate_tags(tags, *, label: str = "tags_suggest", required: bool = False) -> list[str]:
    """标签规则：最多 10 个、逗号拼接后 ≤200 字；`required=True` 时至少 1 个。

    与前端 `usePublish.js` 的 `publishTagsError` 是同一套规则（标签在弹窗里可增删）：
    前端提交前先拦，这里读 `tags_suggest` 时同样按这套规则标红，**改一处必须同步另一处**。
    `required=False` 保留原行为：`tags_suggest` 是可选字段，不写到不报错。
    """
    if not isinstance(tags, list):
        return [f"{label} 必须是数组"]
    if any(not isinstance(tag, str) for tag in tags):
        return [f"{label} 每一项必须是字符串"]

    if required and sum(1 for tag in tags if tag.strip()) < TAG_MIN_COUNT:
        return [f"{label} 至少填 {TAG_MIN_COUNT} 个"]

    errors: list[str] = []
    if len(tags) > TAGS_MAX_COUNT:
        errors.append(f"{label} 最多 {TAGS_MAX_COUNT} 项，当前 {len(tags)} 项")
    joined = ",".join(tag.strip() for tag in tags)
    if len(joined) > TAGS_MAX_CHARS:
        errors.append(f"{label} 逗号拼接后超过 {TAGS_MAX_CHARS} 字（当前 {len(joined)}）")
    return errors


def validate_publish_draft(data: dict) -> list[str]:
    """校验文案草稿，返回错误列表；空列表 = 合法。"""
    if not isinstance(data, dict):
        return ["文案文件顶层必须是 JSON 对象"]

    errors: list[str] = []

    titles = data.get("titles")
    if not isinstance(titles, list):
        errors.append(f"titles 必须是数组（{TITLE_MIN_COUNT}–{TITLE_MAX_COUNT} 条）")
    else:
        if not TITLE_MIN_COUNT <= len(titles) <= TITLE_MAX_COUNT:
            errors.append(
                f"titles 需要 {TITLE_MIN_COUNT}–{TITLE_MAX_COUNT} 条，当前 {len(titles)} 条")
        for idx, title in enumerate(titles, 1):
            if not isinstance(title, str):
                errors.append(f"titles 第 {idx} 条不是字符串")
            elif not title.strip():
                errors.append(f"titles 第 {idx} 条为空")
            elif len(title.strip()) > TITLE_MAX_CHARS:
                errors.append(
                    f"titles 第 {idx} 条超过 {TITLE_MAX_CHARS} 字（当前 {len(title.strip())}）")

    summary = data.get("summary")
    if not isinstance(summary, str):
        errors.append("summary 必须是字符串")
    elif not summary.strip():
        errors.append("summary 为空")
    elif len(summary.strip()) > SUMMARY_MAX_CHARS:
        errors.append(f"summary 超过 {SUMMARY_MAX_CHARS} 字（当前 {len(summary.strip())}）")

    ads = data.get("ads")
    if ads is None:
        ads = []
    if not isinstance(ads, list):
        errors.append("ads 必须是数组（没有广告请写 []）")
    else:
        for idx, ad in enumerate(ads, 1):
            if not isinstance(ad, dict):
                errors.append(f"ads 第 {idx} 条不是对象")
                continue
            starts: dict[str, float] = {}
            for key in ("start", "end"):
                value = ad.get(key)
                if not isinstance(value, str) or not _TIMECODE_RE.match(value.strip()):
                    errors.append(f"ads 第 {idx} 条 {key} 必须是 HH:MM:SS,mmm")
                    continue
                starts[key] = parse_timecode(value)
            if len(starts) == 2 and starts["start"] >= starts["end"]:
                errors.append(f"ads 第 {idx} 条 start 必须早于 end")
            for key in ("type", "action", "note"):
                value = ad.get(key)
                if value is not None and not isinstance(value, str):
                    errors.append(f"ads 第 {idx} 条 {key} 必须是字符串")

    tags = data.get("tags_suggest")
    if tags is not None:
        errors.extend(validate_tags(tags))

    # 可选字段：出现就必须合法（字符串纯数字可转），不静默丢弃
    if "tid" in data and parse_positive_int(data.get("tid")) is None:
        errors.append("tid 必须是正整数")

    if "season_id" in data:
        value = data.get("season_id")
        if value is not None and parse_positive_int(value) is None:
            errors.append("season_id 必须是正整数或 null")

    return errors


def parse_publish_json(raw: str) -> tuple[dict | None, list[str]]:
    """解析文案文件内容，返回 (草稿, 错误列表)。

    - 空内容 / 空对象 → (None, [])：视为「未生成文案」，不是错误
    - JSON 坏掉或顶层不是对象 → (None, [错误])：弹窗标红，不 500
    - 有内容但不合规 → (草稿, [错误...])：草稿照常返回，前端仍能显示已有字段
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        return None, [f"JSON 解析失败: {exc}"]
    if not isinstance(data, dict):
        return None, ["文案文件顶层必须是 JSON 对象"]
    if not data:
        return None, []
    return data, validate_publish_draft(data)
