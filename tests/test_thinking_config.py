"""思考模式 / 温度：配置文件 → 端点 → send_llm_request 的透传链路。

B1-0 探针（docs/llm-thinking-plan.md 第五节）的定论钉在这里：reasoning_effort 只能放进
extra_body，放顶层会被 litellm 的 dashscope 参数白名单拒成 UnsupportedParamsError。
全部离线：不发真实请求，也不写用户的 config.json。
"""
import pytest
from pydantic import ValidationError

from backend.api.config import ApiFallbackItem, OnlineApiConfig
from backend.pipeline import translate_online


def make_config(**overrides):
    online = {
        "provider": "qwen",
        "base_url": "https://primary.test/v1",
        "api_key": "test-key",
        "model": "test-model",
        "fallbacks": [],
    }
    online.update(overrides)
    return {"online_api": online}


# ========== 配置层：新字段与废弃字段迁移 ==========
def test_thinking_is_literal_off_low_or_absent():
    assert OnlineApiConfig().thinking is None
    assert OnlineApiConfig(thinking="off").thinking == "off"
    assert OnlineApiConfig(thinking="low").thinking == "low"
    with pytest.raises(ValidationError):
        OnlineApiConfig(thinking="high")


def test_deprecated_enable_thinking_false_migrates_to_off(capsys):
    """旧 config.json 里的 enable_thinking=false 不许静默丢弃，要变成 thinking="off"。"""
    cfg = OnlineApiConfig(enable_thinking=False)

    assert cfg.thinking == "off"
    assert "deprecated" in capsys.readouterr().out


def test_deprecated_enable_thinking_true_is_ignored_but_logged(capsys):
    cfg = OnlineApiConfig(enable_thinking=True)

    assert cfg.thinking is None
    assert "deprecated" in capsys.readouterr().out


def test_fallback_item_supports_thinking_extra_body_and_null_temperature():
    fb = ApiFallbackItem(thinking="low", extra_body={"top_k": 3}, temperature=None)

    assert fb.thinking == "low"
    assert fb.extra_body == {"top_k": 3}
    assert fb.temperature is None


def test_online_api_temperature_may_be_null_and_max_tokens_defaults_to_2048():
    assert OnlineApiConfig(temperature=None).temperature is None
    assert OnlineApiConfig().max_tokens == 2048


# ========== 端点构造：旧字段迁移成 thinking，新字段原样带出 ==========
def test_endpoints_carry_thinking_and_extra_body():
    endpoints = translate_online._get_api_endpoints(
        make_config(thinking="low", extra_body={"top_k": 3}, temperature=None))

    assert endpoints[0]["thinking"] == "low"
    assert endpoints[0]["extra_body"] == {"top_k": 3}
    assert endpoints[0]["temperature"] is None


def test_endpoints_migrate_legacy_enable_thinking_false(capsys):
    """配置里只剩 enable_thinking=false 时，端点仍要拿到 thinking="off"，否则关闭思考悄悄失效。"""
    endpoints = translate_online._get_api_endpoints(make_config(enable_thinking=False))

    assert endpoints[0]["thinking"] == "off"
    assert "deprecated" in capsys.readouterr().out


def test_endpoints_do_not_send_thinking_when_unset():
    endpoints = translate_online._get_api_endpoints(make_config())

    assert endpoints[0]["thinking"] is None
    assert endpoints[0]["extra_body"] is None


# ========== 传输层：整条链路按端点配置透传 ==========
def test_translate_batch_forwards_endpoint_thinking_config(monkeypatch):
    captured = {}

    def fake_send(**kwargs):
        captured.update(kwargs)
        return "[1] 译一"

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)
    config = make_config(thinking="low", extra_body={"top_k": 3}, temperature=None)

    translate_online.translate_batch(["hello"], config)

    assert captured["thinking"] == "low"
    assert captured["extra_body"] == {"top_k": 3}
    assert captured["temperature"] is None


def test_call_api_with_prompt_forwards_endpoint_thinking_config(monkeypatch):
    captured = {}

    def fake_send(**kwargs):
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(translate_online, "send_llm_request", fake_send)
    config = make_config(thinking="off")

    translate_online.call_api_with_prompt(config, "prompt")

    assert captured["thinking"] == "off"
