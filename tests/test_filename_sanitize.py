"""文件名清洗：下载名与任务基名。

这两处决定"上传的文件名 → 流水线中间文件名 → 下载文件名"能否对上，
且都涉及 Windows 非法字符与长度截断。
"""
import pytest

from backend.api.download import _sanitize_filename
from backend.api.upload import _generate_safe_base_name

ILLEGAL = set('\\/:*?"<>|')
NASTY = 'clip:名<称>*?"a|b\\c/d'


def test_sanitize_keeps_stem_of_a_path():
    assert _sanitize_filename("sub/dir/clip.mp4") == "clip"
    assert _generate_safe_base_name("sub/dir/clip.mp4") == "clip"


def test_sanitize_preserves_plain_and_chinese_names():
    assert _sanitize_filename("normal_name.srt") == "normal_name"
    assert _sanitize_filename("带中文的标题.mp4") == "带中文的标题"


@pytest.mark.parametrize("fn", [_sanitize_filename, _generate_safe_base_name])
def test_no_illegal_char_survives(fn):
    result = fn(NASTY)
    assert not (ILLEGAL & set(result)), result


@pytest.mark.parametrize("fn,limit", [(_sanitize_filename, 60), (_generate_safe_base_name, 50)])
def test_length_limits_differ_by_purpose(fn, limit):
    """下载名允许 60，任务基名只允许 50——两者不一致是有意的，改动会让历史任务文件名错位。"""
    assert len(fn("x" * 100 + ".mp4")) == limit


def test_sanitized_name_is_usable_as_a_path(tmp_path):
    name = _generate_safe_base_name(NASTY)
    p = tmp_path / f"{name}.srt"
    p.write_text("ok", encoding="utf-8")
    assert p.read_text(encoding="utf-8") == "ok"
