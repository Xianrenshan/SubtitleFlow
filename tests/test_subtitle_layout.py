"""Step4 排版纯函数：字号、每行字数上限、中英换行。

这些函数零依赖、分支密集，且直接决定成片字幕长什么样，是最容易"改坏且看不出来"的一段。
"""
import pytest
from backend.pipeline.step4_burn_subtitles import (
    MAX_LINES,
    calculate_font_size,
    calculate_max_chars_per_line,
    parse_color,
    split_text_into_lines,
)


# ========== parse_color ==========
@pytest.mark.parametrize("raw,expected", [
    ("#FFE62B", (255, 230, 43)),
    ("#ffffff", (255, 255, 255)),
    ("#fff", (255, 255, 255)),      # 缩写式按 CSS 规则每位翻倍
    ("#abc", (170, 187, 204)),
    ("  #000000  ", (0, 0, 0)),
    ("rgb(1,2,3)", (1, 2, 3)),
    ("rgb(10, 200, 255)", (10, 200, 255)),
])
def test_parse_color_accepts_hex_and_rgb(raw, expected):
    c = parse_color(raw)
    assert (c.r, c.g, c.b) == expected


@pytest.mark.parametrize("raw", ["red", "", "not-a-color"])
def test_parse_color_falls_back_to_white(raw):
    c = parse_color(raw)
    assert (c.r, c.g, c.b) == (255, 255, 255)


# ========== calculate_font_size ==========
def test_font_size_uses_scale_and_defaults_at_1080p():
    assert calculate_font_size(1080, {}) == (64, 45)


def test_font_size_clamped_by_minimum_on_short_video():
    # 240p 下按比例算出的字号低于下限，必须被 min_font_size_* 抬起来
    assert calculate_font_size(240, {}) == (28, 20)


def test_font_size_clamped_by_ratio_ceiling():
    cfg = {"scale": 10.0}
    zh, en = calculate_font_size(2160, cfg)
    assert zh == int(2160 * 0.08)
    assert en == int(2160 * 0.055)


@pytest.mark.parametrize("height", [240, 480, 720, 1080, 1440, 2160, 3840])
def test_chinese_font_never_smaller_than_english(height):
    zh, en = calculate_font_size(height, {})
    assert zh >= en


# ========== calculate_max_chars_per_line ==========
# 期望值由现公式（95%~96% 宽估算 / 字宽比例 / 上下钳制）逐个算出后钉死：
# 改公式、改比例、改钳制边界，这里必须红。注意 (False,1080,64) 的 71 是
# float 截断的真实结果（1843.2/25.6 略小于 72），不是笔误。
@pytest.mark.parametrize("is_chinese,height,font_size,expected", [
    (True, 480, 24, 52),
    (True, 1080, 64, 44),
    (True, 2160, 172, 32),
    (True, 3840, 400, 25),     # 恰好落在中文下限钳制
    (False, 480, 24, 85),
    (False, 1080, 64, 71),
    (False, 2160, 172, 53),
    (False, 3840, 400, 50),     # 恰好落在英文下限钳制
])
def test_max_chars_is_pinned_to_formula(is_chinese, height, font_size, expected):
    assert calculate_max_chars_per_line(height, font_size, is_chinese) == expected


def test_max_chars_hits_upper_clamp_on_small_font():
    # 480p + 8pt 字号按公式算出 157，必须被上限钳回 55
    assert calculate_max_chars_per_line(480, 8, True) == 55


def test_max_chars_grows_when_font_shrinks():
    assert calculate_max_chars_per_line(1080, 40, True) > calculate_max_chars_per_line(1080, 80, True)


# ========== split_text_into_lines ==========
def test_short_text_passes_through_untouched():
    assert split_text_into_lines("今天天气不错", 20, is_chinese=True) == ["今天天气不错"]


def test_chinese_breaks_on_punctuation_not_mid_clause():
    text = "前半句说完了，后半句还很长继续往下说"
    lines = split_text_into_lines(text, 10, is_chinese=True)
    assert lines == ["前半句说完了，", "后半句还很长继续往下说"]
    assert "".join(lines) == text


@pytest.mark.parametrize("is_chinese", [True, False])
def test_never_exceeds_max_lines(is_chinese):
    zh = "这是一个很长的中文句子，里面有逗号，还有句号。另外补充一些内容用来触发换行逻辑。再来一句。"
    en = "This is a rather long English sentence with plenty of words that should force wrapping. " \
         "Another clause follows right here to make it even longer than a line."
    text = zh if is_chinese else en
    lines = split_text_into_lines(text, 20, is_chinese=is_chinese)
    assert len(lines) <= MAX_LINES


def test_english_splits_on_word_boundaries():
    text = "the quick brown fox jumps over the lazy dog again and again"
    lines = split_text_into_lines(text, 30, is_chinese=False)
    assert all(line == line.strip() for line in lines)
    assert all("  " not in line for line in lines)
    assert " ".join(lines).split() == text.split()


def test_english_hard_breaks_a_word_longer_than_the_limit():
    text = "supercalifragilisticexpialidocious short"
    lines = split_text_into_lines(text, 10, is_chinese=False)
    assert len(lines) <= MAX_LINES
    # 超长词只在还有行位时按 max_chars 硬切；最后一行吸收剩余，所以宽度不再受保证
    assert "".join(lines).replace(" ", "") == text.replace(" ", "")


def test_empty_and_whitespace_input_yields_single_line():
    assert split_text_into_lines("   ", 20, is_chinese=True) == [""]


# ========== 核心契约：宁可行宽超标，也不静默丢字 ==========
# 修复前：中文分支最后一行按 remaining[:max_chars + 8] 截断尾部；
#         英文分支走到最后一行时 break，剩余所有词直接丢弃。
# 约束优先级是不丢文本 > 行数上限 > 单行宽度，所以下面只断言"无损 + 行数"，不断言宽度。
@pytest.mark.parametrize("is_chinese,text,max_chars", [
    (True, "，".join(["内容" * 9] * 6), 20),
    (False, " ".join(["wordy"] * 14), 20),
    (True, "字" * 400, 42),
    (False, " ".join(["abcd efghij klm"] * 20), 30),
])
def test_long_text_is_never_silently_truncated(is_chinese, text, max_chars):
    lines = split_text_into_lines(text, max_chars, is_chinese=is_chinese)
    assert len(lines) <= MAX_LINES
    if is_chinese:
        assert "".join(lines) == text
    else:
        assert " ".join(lines).split() == text.split()
