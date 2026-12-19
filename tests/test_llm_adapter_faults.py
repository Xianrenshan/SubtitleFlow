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


# ========== 思考模式 / 温度（配置驱动，不再有按厂商分支） ==========
def test_thinking_off_sets_enable_thinking_false(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(thinking="off")

    assert rec.kwargs["extra_body"] == {"enable_thinking": False}


def test_thinking_low_puts_reasoning_effort_in_extra_body(monkeypatch):
    """B1-0 探针定论：顶层 reasoning_effort 会被 litellm 的 dashscope 参数白名单拒成
    UnsupportedParamsError（请求都发不出去），只能走 extra_body。"""
    rec = Recorder(result="ok").install(monkeypatch)
    call(thinking="low")

    assert "reasoning_effort" not in rec.kwargs
    assert rec.kwargs["extra_body"] == {"reasoning_effort": "low"}


def test_thinking_unset_sends_no_thinking_params(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call()

    assert "enable_thinking" not in rec.kwargs
    assert "reasoning_effort" not in rec.kwargs
    assert "extra_body" not in rec.kwargs


def test_extra_body_overrides_thinking_generated_keys(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(thinking="off", extra_body={"enable_thinking": True, "top_k": 5})

    assert rec.kwargs["extra_body"] == {"enable_thinking": True, "top_k": 5}


def test_temperature_none_is_omitted(monkeypatch):
    """kimi-k3 系列不接受非默认温度：None 必须完全不出现该键，不能塞 null。"""
    rec = Recorder(result="ok").install(monkeypatch)
    call(temperature=None)

    assert "temperature" not in rec.kwargs


def test_temperature_defaults_to_omitted(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call()

    assert "temperature" not in rec.kwargs


def test_temperature_is_passed_when_set(monkeypatch):
    rec = Recorder(result="ok").install(monkeypatch)
    call(temperature=0.3)

    assert rec.kwargs["temperature"] == 0.3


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
