"""批量翻译的故障分流（translate_online.translate_batch / call_api_with_prompt）。

这正是本次未提交改动的核心：硬故障拉黑端点、软故障只当批切换、行数对不上只二分不换端点、
劈到 5 行以内仍失败则部分接受保留英文。全部通过 monkeypatch 传输层完成，零网络、零配额。
"""
import re

import pytest

from backend import llm_adapter
from backend.llm_adapter import QuotaExhaustedError
from backend.pipeline import translate_online

PRIMARY = "https://primary.test/v1"
BACKUP = "https://backup.test/v1"


def parse_batch(prompt):
    """从发出的 prompt 里还原本批次 [{序号}] 文本，用于断言二分后的实际批次内容。

    非翻译场景（Step1 提示词生成 / Step3 元数据分析）的 prompt 没有该标记，返回空列表。
    """
    marker = "待翻译文本：\n"
    if marker not in prompt:
        return []
    items = []
    for line in prompt.split(marker, 1)[1].strip().split("\n"):
        m = re.match(r"\[(\d+)\]\s*(.*)", line.strip())
        if m:
            items.append((int(m.group(1)), m.group(2)))
    return items


class FakeTransport:
    """假传输层：记录每次调用的端点与批次内容，按 policy 返回文本或抛异常。"""

    def __init__(self, policy):
        self.policy = policy
        self.calls = []

    def install(self, monkeypatch):
        monkeypatch.setattr(translate_online, "send_llm_request", self)
        return self

    def __call__(self, **kwargs):
        items = parse_batch(kwargs["prompt"])
        self.calls.append((kwargs["base_url"], [i for i, _ in items]))
        return self.policy(kwargs["base_url"], items)

    @property
    def endpoints_used(self):
        return [base for base, _ in self.calls]


def translate_all(base, items):
    return "\n".join(f"[{i}] 译{t}" for i, t in items)


def drop_tail(keep):
    def policy(base, items):
        return "\n".join(f"[{i}] 译{t}" for i, t in items[:keep])
    return policy


def texts(n):
    return [f"l{i + 1}" for i in range(n)]


# ========== 正常路径 ==========
def test_aligned_batch_returns_translations_in_order(online_config, monkeypatch):
    fake = FakeTransport(translate_all).install(monkeypatch)

    out = translate_online.translate_batch(texts(10), online_config)

    assert out == [f"译l{i + 1}" for i in range(10)]
    assert fake.calls == [(PRIMARY, list(range(1, 11)))]


# ========== 软故障：429 限流 ==========
def test_soft_failure_switches_endpoint_for_this_batch_only(online_config, monkeypatch):
    def policy(base, items):
        if base == PRIMARY:
            raise RuntimeError("429 RateLimitError: 触发限流")
        return translate_all(base, items)

    fake = FakeTransport(policy).install(monkeypatch)

    out = translate_online.translate_batch(texts(3), online_config)
    assert out == ["译l1", "译l2", "译l3"]
    assert fake.calls == [(PRIMARY, [1, 2, 3]), (BACKUP, [1, 2, 3])]
    # 关键：软故障不得拉黑主 API
    assert online_config.get("_fallback_exhausted", set()) == set()

    fake.calls.clear()
    translate_online.translate_batch(texts(2), online_config)
    assert fake.calls[0][0] == PRIMARY, "下一批必须仍然优先尝试主 API"


# ========== 硬故障：额度/鉴权 ==========
def test_hard_failure_blacklists_endpoint(online_config, monkeypatch):
    def policy(base, items):
        if base == PRIMARY:
            raise QuotaExhaustedError("insufficient_quota")
        return translate_all(base, items)

    fake = FakeTransport(policy).install(monkeypatch)

    translate_online.translate_batch(texts(3), online_config)
    assert PRIMARY + "|test-model" in online_config["_fallback_exhausted"]

    fake.calls.clear()
    translate_online.translate_batch(texts(2), online_config)
    assert fake.endpoints_used == [BACKUP], "硬故障端点在本任务内应被永久跳过"


def test_all_endpoints_hard_failed_raises(online_config, monkeypatch):
    def policy(base, items):
        raise QuotaExhaustedError("鉴权失败")

    FakeTransport(policy).install(monkeypatch)

    with pytest.raises(RuntimeError, match="所有 API 端点均不可用"):
        translate_online.translate_batch(texts(3), online_config)


def test_no_endpoint_configured_raises(sample_config, monkeypatch):
    sample_config["online_api"]["api_key"] = ""
    sample_config["online_api"]["fallbacks"] = []

    with pytest.raises(ValueError, match="未配置"):
        translate_online.translate_batch(texts(3), sample_config)


# ========== 内容层故障：二分降级 ==========
def test_misalignment_bisects_and_recovers(online_config, monkeypatch):
    """>6 行的批次会被截断，劈到 6 行以内即恢复正常：必须全量拿到译文，且绝不换端点。"""
    def policy(base, items):
        return translate_all(base, items) if len(items) <= 6 else drop_tail(4)(base, items)

    fake = FakeTransport(policy).install(monkeypatch)

    out = translate_online.translate_batch(texts(10), online_config)

    assert out == [f"译l{i + 1}" for i in range(10)]
    assert fake.endpoints_used == [PRIMARY] * 3, "内容层故障换端点毫无意义，必须只二分"
    assert [idxs for _, idxs in fake.calls] == [
        list(range(1, 11)), list(range(1, 6)), list(range(1, 6))]


def test_second_half_receives_first_half_as_context(online_config, monkeypatch):
    """二分后的右半批必须带上左半批末尾三句作为上下文，否则跨批语义会漂。"""
    prompts = []

    def fake_send(**kwargs):
        items = parse_batch(kwargs["prompt"])
        if len(items) == 10:                      # 大批次被截断 → 触发二分
            return "\n".join(f"[{i}] 译{t}" for i, t in items[:4])
        if items and items[0][1] == "l6":         # 右半批：留下完整 prompt 供断言
            prompts.append(kwargs["prompt"])
        return "\n".join(f"[{i}] 译{t}" for i, t in items)

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)

    out = translate_online.translate_batch(texts(10), online_config)

    assert len(out) == 10
    right_half_prompt = prompts[0]
    assert "前文参考" in right_half_prompt
    assert "译l3" in right_half_prompt and "译l5" in right_half_prompt


def test_deep_bisection_falls_back_to_partial_accept(online_config, monkeypatch):
    """劈到 ≤5 行仍对不齐：解析出几行用几行，缺失行保留英文原文，任务不得失败。"""
    fake = FakeTransport(drop_tail(4)).install(monkeypatch)

    out = translate_online.translate_batch(texts(10), online_config)

    assert out == ["译l1", "译l2", "译l3", "译l4", "l5",
                   "译l6", "译l7", "译l8", "译l9", "l10"]
    assert fake.endpoints_used == [PRIMARY] * 3


def test_unparsable_response_keeps_all_english(online_config, monkeypatch):
    def policy(base, items):
        return "抱歉，我无法完成这个任务。"

    FakeTransport(policy).install(monkeypatch)

    out = translate_online.translate_batch(texts(6), online_config)

    assert out == texts(6), "完全解析不出时必须原样保留英文，而不是抛异常中断任务"


# ========== call_api_with_prompt（Step1/Step3 复用的通用入口）==========
def test_generic_call_soft_failure_does_not_blacklist(online_config, monkeypatch):
    def policy(base, items):
        if base == PRIMARY:
            raise RuntimeError("429")
        return "ok"

    fake = FakeTransport(policy).install(monkeypatch)
    out = translate_online.call_api_with_prompt(online_config, "prompt")

    assert out == "ok"
    assert online_config.get("_fallback_exhausted", set()) == set()
    assert fake.endpoints_used == [PRIMARY, BACKUP]


def test_generic_call_hard_failure_blacklists(online_config, monkeypatch):
    def policy(base, items):
        if base == PRIMARY:
            raise QuotaExhaustedError("余额不足")
        return "ok"

    FakeTransport(policy).install(monkeypatch)
    translate_online.call_api_with_prompt(online_config, "prompt")

    assert online_config["_fallback_exhausted"] == {PRIMARY + "|test-model"}
