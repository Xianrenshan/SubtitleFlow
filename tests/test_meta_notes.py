"""AI 元话语注释的检测与处理。

模型偶尔会在译文里塞"（备注：…）""（本句为上一句结尾）"这类说明。行数对齐校验抓不住它：
序号齐全、注释贴在译文里，成品字幕就被污染了。这里覆盖四件事：
合法括号不误伤、说明类就地剥离、边界类触发二分重发、小批次剥离但不重发。零网络。
"""
import re

from backend.pipeline import translate_online


def texts(n):
    return [f"l{i + 1}" for i in range(n)]


def parse_items(prompt):
    marker = "待翻译文本：\n"
    if marker not in prompt:
        return []
    items = []
    for line in prompt.split(marker, 1)[1].strip().split("\n"):
        m = re.match(r"\[(\d+)\]\s*(.*)", line.strip())
        if m:
            items.append((int(m.group(1)), m.group(2)))
    return items


def render(items, suffix=""):
    return "\n".join(f"[{i}] 译{t}{suffix}" for i, t in items)


# ========== 纯函数 ==========
def test_legit_parentheses_are_never_touched():
    for text in ("按照英格兰足球联赛（EFL）新制度",
                 "那一集叫《最后一程》(One for the Road)",
                 "PTI（《打断一下》）节奏快"):
        cleaned, kind = translate_online.strip_meta_notes(text)
        assert cleaned == text
        assert kind == "none"


def test_annotation_note_is_stripped():
    cleaned, kind = translate_online.strip_meta_notes("他拿到了（备注：指排位赛）杆位。")
    assert cleaned == "他拿到了杆位。"
    assert kind == "annotation"


def test_boundary_note_is_flagged_and_stripped():
    cleaned, kind = translate_online.strip_meta_notes("（本句为上一句结尾）他赢了。")
    assert cleaned == "他赢了。"
    assert kind == "boundary"


def test_english_note_is_stripped():
    cleaned, kind = translate_online.strip_meta_notes(
        "他赢了 (Note: continuation of the previous line)")
    assert "Note" not in cleaned
    assert cleaned == "他赢了"
    assert kind == "annotation"


# ========== 接线：二分重发 / 就地剥离 ==========
def test_boundary_note_triggers_bisect_and_recovers(online_config, monkeypatch):
    calls = []

    def fake_send(**kwargs):
        items = parse_items(kwargs["prompt"])
        calls.append([i for i, _ in items])
        lines = []
        for i, t in items:
            suffix = "（本句为上一句结尾）" if len(items) > 5 and i == 1 else ""
            lines.append(f"[{i}] 译{t}{suffix}")
        return "\n".join(lines)

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    out = translate_online.translate_batch(texts(10), online_config)

    assert out == [f"译l{i + 1}" for i in range(10)]
    assert calls == [list(range(1, 11)), list(range(1, 6)), list(range(1, 6))], \
        "大批次命中边界注释应二分重发，且注释不得留在译文里"


def test_small_batch_boundary_note_is_stripped_without_resend(online_config, monkeypatch, capsys):
    calls = []

    def fake_send(**kwargs):
        items = parse_items(kwargs["prompt"])
        calls.append(len(items))
        return render(items, "（本句为上一句结尾）")

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    out = translate_online.translate_batch(texts(3), online_config)

    assert out == ["译l1", "译l2", "译l3"]
    assert calls == [3], "小批次不得无限重发"
    assert "已剥离接受" in capsys.readouterr().out


def test_annotation_note_is_stripped_without_extra_calls(online_config, monkeypatch):
    calls = []

    def fake_send(**kwargs):
        items = parse_items(kwargs["prompt"])
        calls.append(len(items))
        return render(items, "（备注：此处为说明）")

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    out = translate_online.translate_batch(texts(10), online_config)

    assert out == [f"译l{i + 1}" for i in range(10)]
    assert calls == [10], "纯说明类注释应就地剥离，不浪费一次 API 调用"


def test_prompt_carries_fixed_no_annotation_rule(online_config, monkeypatch):
    prompts = []

    def fake_send(**kwargs):
        prompts.append(kwargs["prompt"])
        return render(parse_items(kwargs["prompt"]))

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)
    translate_online.translate_batch(texts(2), online_config)

    assert "禁止括号注释" in prompts[0], "硬编码规则必须每次都发，不能只靠定制提示词"
