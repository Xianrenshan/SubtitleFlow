"""标签规则（标签在弹窗里可增删后可必填）的离线校验。

规则与前端 `frontend/js/modules/usePublish.js: publishTagsError` 同一套：
至少 1 个、最多 10 个、逗号拼接后 ≤200 字。这里钉住服务端这一份，
前端改阈值时必须同步改这里（反之亦然），否则弹窗放行的数据会对不上。
"""
from backend.publishing.draft import (
    TAG_MIN_COUNT,
    TAGS_MAX_CHARS,
    TAGS_MAX_COUNT,
    validate_tags,
)


def test_empty_tags_are_rejected_when_required():
    assert validate_tags([], required=True) == [
        f"tags_suggest 至少填 {TAG_MIN_COUNT} 个"]
    # 只有空白也算空
    assert validate_tags(["   ", ""], required=True) == [
        f"tags_suggest 至少填 {TAG_MIN_COUNT} 个"]
    # 文案里的 tags_suggest 仍是可选字段：不填不报错
    assert validate_tags([]) == []


def test_more_than_ten_tags_are_rejected():
    errors = validate_tags([f"标签{i}" for i in range(TAGS_MAX_COUNT + 1)], required=True)
    assert any(f"最多 {TAGS_MAX_COUNT} 项" in err for err in errors), errors
    # 恰好 10 个仍合法
    assert validate_tags([f"标签{i}" for i in range(TAGS_MAX_COUNT)], required=True) == []


def test_joined_tags_over_200_chars_are_rejected():
    # 10 × 20 字 + 9 个逗号 = 209，超限；10 × 19 字 + 9 个逗号 = 199，合法
    too_long = ["长" * 20 for _ in range(TAGS_MAX_COUNT)]
    errors = validate_tags(too_long, required=True)
    assert any(str(TAGS_MAX_CHARS) in err for err in errors), errors
    assert validate_tags(["短" * 19 for _ in range(TAGS_MAX_COUNT)], required=True) == []
    # 单条超长同样被拦（拼接长度就是判定口径，不按单条宽度）
    assert any(str(TAGS_MAX_CHARS) in err for err in validate_tags(["甲" * 201]))
