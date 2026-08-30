"""stdout/stderr 编码收口（docs/issue-backlog.md 的 P1-37）。

钉住三件事：cp936 流会被换成 UTF-8（emoji print 不再炸）、
本来就是 UTF-8 的流不许被动过、不可重配置的流要静默跳过而不是抛异常。
"""
import io
import sys

from backend import main


def test_gbk_stream_is_switched_to_utf8(monkeypatch):
    buf = io.BytesIO()
    gbk_stream = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    monkeypatch.setattr(sys, "stdout", gbk_stream)
    monkeypatch.setattr(sys, "stderr", gbk_stream)

    main._ensure_utf8_console()

    gbk_stream.write("🚀 打包完成")  # 收口之前这一行就是 UnicodeEncodeError
    gbk_stream.flush()
    assert "🚀".encode("utf-8") in buf.getvalue(), "emoji 没有按 UTF-8 落进流里"


def test_utf8_stream_is_left_alone(monkeypatch):
    buf = io.BytesIO()
    utf8_stream = io.TextIOWrapper(buf, encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", utf8_stream)
    monkeypatch.setattr(sys, "stderr", utf8_stream)

    main._ensure_utf8_console()

    utf8_stream.write("正常输出")
    utf8_stream.flush()
    assert buf.getvalue() == "正常输出".encode("utf-8")
    assert utf8_stream.encoding.lower().replace("-", "") == "utf8"


def test_stream_without_reconfigure_is_skipped_quietly(monkeypatch):
    class NotReconfigurable:
        encoding = "gbk"

        def write(self, *_args):
            pass

    monkeypatch.setattr(sys, "stdout", NotReconfigurable())
    monkeypatch.setattr(sys, "stderr", NotReconfigurable())

    main._ensure_utf8_console()  # 不得抛
