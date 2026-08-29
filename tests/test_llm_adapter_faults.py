"""故障归一层（llm_adapter.send_llm_request）。

本次未提交改动的判据全在这里：429 是"可自愈的临时故障"，绝不能升级成 QuotaExhaustedError，
否则主 API 会被整个任务拉黑、备用 API 独自承压白烧配额。这几条测试就是这条边界的护栏。
"""
import pytest

import litellm

from backend import llm_adapter
from backend.llm_adapter import QuotaExhaustedError, send_llm_request


class Recorder:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.kwargs = None

    def __call__(self, **kwargs):
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return {"choices": [{"message": {"content": self.result}}]}

    def install(self, monkeypatch):
        monkeypatch.setattr(llm_adapter.litellm, "completion", self)
        return self


def call(**overrides):
    args = dict(provider="openai", api_key="k", base_url="https://x.test/v1",
                model="m", prompt="p")
    args.update(overrides)
    return send_llm_request(**args)


# ========== 硬 / 软故障分层 ==========
def test_rate_limit_is_soft_and_stays_retriable(monkeypatch):
    """429 必须以普通异常上抛：上层只当批切换端点，不写黑名单。"""
    Recorder(error=litellm.RateLimitError(message="429 too many requests",
                                          llm_provider="openai", model="m")).install(monkeypatch)

    with pytest.raises(RuntimeError) as exc:
        call()

    assert not isinstance(exc.value, QuotaExhaustedError)
    assert "不拉黑" in str(exc.value)


def test_auth_failure_is_hard(monkeypatch):
    Recorder(error=litellm.AuthenticationError(message="invalid api key",
                                               llm_provider="openai", model="m")).install(monkeypatch)

    with pytest.raises(QuotaExhaustedError):
        call()


@pytest.mark.parametrize("message", [
    "Error code: 400 - {'error': {'message': 'Insufficient balance'}}",
    'Error code: 400 - {"error": "余额不足"}',
    "Error code: 400 - insufficient_quota",
    "Error code: 400 - 请求次数超过免费配额限制",
])
def test_bad_request_with_quota_wording_is_hard(monkeypatch, message):
    Recorder(error=litellm.BadRequestError(message=message, model="m",
                                           llm_provider="openai")).install(monkeypatch)

    with pytest.raises(QuotaExhaustedError):
        call()


def test_bad_request_without_quota_wording_propagates(monkeypatch):
    err = litellm.BadRequestError(message="unsupported model name", model="m",
                                  llm_provider="openai")
    Recorder(error=err).install(monkeypatch)

    with pytest.raises(litellm.BadRequestError) as exc:
        call()

    assert exc.value is err, "非额度类 400 应原样上抛，交给上层当批切换"


def test_timeout_propagates_unchanged(monkeypatch):
    Recorder(error=TimeoutError("read timeout")).install(monkeypatch)

    with pytest.raises(TimeoutError):
        call()


# ========== 响应解析 ==========
def test_success_returns_stripped_content(monkeypatch):
    Recorder(result="  译文内容\n").install(monkeypatch)
    assert call() == "译文内容"


@pytest.mark.parametrize("content", ["", None])
def test_empty_content_raises_value_error(monkeypatch, content):
    Recorder(result=content).install(monkeypatch)

    with pytest.raises(ValueError, match="响应内容为空"):
        call()


# ========== 厂商参数注入 ==========
def test_provider_maps_to_litellm_prefix(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(provider="qwen", model="qwen-plus")

    assert rec.kwargs["model"] == "dashscope/qwen-plus"
    assert rec.kwargs["api_base"] == "https://x.test/v1"


def test_already_prefixed_model_is_not_double_prefixed(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(provider="openai", model="openai/gpt-4o")

    assert rec.kwargs["model"] == "openai/gpt-4o"


def test_unknown_provider_defaults_to_openai(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(provider="somegateway", model="x")

    assert rec.kwargs["model"] == "openai/x"


@pytest.mark.parametrize("provider,enable_thinking,expected", [
    ("zhipu", False, {"thinking": {"type": "disabled"}}),
    ("zhipu", True, {"thinking": {"type": "enabled"}}),
    ("qwen", False, {"enable_thinking": False}),
    ("deepseek", True, {"include_reasoning": True}),
])
def test_thinking_switch_injected_per_provider(monkeypatch, provider, enable_thinking, expected):
    rec = Recorder(result="ok").install(monkeypatch)
    call(provider=provider, model="m", enable_thinking=enable_thinking)

    assert rec.kwargs["extra_body"] == expected


def test_openai_gets_no_extra_body(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(provider="openai", model="m")

    assert "extra_body" not in rec.kwargs


def test_trailing_slash_in_base_url_is_stripped(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(base_url="https://x.test/v1/")

    assert rec.kwargs["api_base"] == "https://x.test/v1"


def test_system_prompt_becomes_first_message(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(system_prompt="你是翻译")

    assert [m["role"] for m in rec.kwargs["messages"]] == ["system", "user"]
