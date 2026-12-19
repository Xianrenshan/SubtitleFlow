#!/usr/bin/env python3
"""
llm_adapter.py - 统一大模型请求适配层（LiteLLM 薄封装版）

职责：
1. 封装不同厂商（OpenAI, DeepSeek, Zhipu, Qwen等）的 API 差异，统一委托给 LiteLLM 处理。
2. 维护业务特有的"关闭思考/推理"参数注入。
3. 故障分层归一：
   - 硬故障（余额不足、鉴权失败）→ QuotaExhaustedError，由上层写入黑名单，本任务内永久跳过该端点
   - 软故障（429限流、网络异常等）→ 普通异常抛出，由上层当批切换备用端点，
     但不进黑名单，下一批仍会优先尝试主 API
"""

import re
import litellm
from typing import Optional


class QuotaExhaustedError(Exception):
    """API 硬故障：额度/余额耗尽、鉴权失败。
    该类故障在任务期间基本不可能自愈，上层应将端点加入黑名单（作用域：当前任务）。"""
    pass


def send_llm_request(
    provider: str,
    api_key: str,
    base_url: str,
    model: str,
    prompt: str,
    system_prompt: Optional[str] = None,
    max_tokens: int = 512,
    temperature: Optional[float] = None,
    thinking: Optional[str] = None,
    extra_body: Optional[dict] = None,
) -> str:
    """
    发送 LLM 请求的统一函数，基于 LiteLLM 实现。

    Args:
        provider: 厂商标识 (e.g., 'openai', 'deepseek', 'zhipu', 'qwen')
        api_key: API 密钥
        base_url: API 基础地址（作为 api_base 透传给 LiteLLM，兼容自定义网关）
        model: 模型名称
        prompt: 用户提示词
        system_prompt: 系统提示词
        max_tokens: 最大生成 token 数
        temperature: 温度参数；None 表示不传该字段（kimi-k3 这类只接受默认值的模型需要它）
        thinking: 思考模式开关，按端点配置驱动，不做模型名判断：
            "off" → 传 enable_thinking=False；"low" → 传 reasoning_effort="low"；
            None → 不传任何思考参数（模型自行决定）
        extra_body: 高级兜底，原样合并进请求体，优先级最高（覆盖 thinking 生成的同名键）

    Returns:
        str: 模型返回的文本内容

    Raises:
        QuotaExhaustedError: 检测到额度耗尽/鉴权失败等硬故障时抛出
        RuntimeError: 检测到 429 限流等临时性故障时抛出（不拉黑，仅当批切换端点）
        Exception: 网络或其他请求错误
    """

    # ========== 1. 构造 LiteLLM 标准的 model 字符串 ==========
    # 将业务 provider 映射为 LiteLLM 的路由前缀
    litellm_prefix_map = {
        "openai": "openai",
        "deepseek": "deepseek",
        "siliconflow": "openai",   # SiliconFlow 完全兼容 OpenAI 格式，通过 api_base 路由
        "zhipu": "zai",
        "qwen": "dashscope",       # 通义千问在 LiteLLM 中的前缀是 dashscope
        "moonshot": "moonshot"
    }
    litellm_prefix = litellm_prefix_map.get(provider.lower(), "openai")

    # 如果模型名已经带了前缀，避免重复拼接
    if not model.startswith(f"{litellm_prefix}/"):
        litellm_model = f"{litellm_prefix}/{model}"
    else:
        litellm_model = model

    # ========== 2. 构建 Messages (OpenAI 格式标准) ==========
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    # ========== 3. 构建调用参数 ==========
    kwargs = {
        "model": litellm_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
    }

    # temperature 为 None 时不传：部分模型（如 kimi-k3 系列）不接受非默认温度，传了就 400
    if temperature is not None:
        kwargs["temperature"] = temperature

    # 兼容用户在配置文件中填写的 base_url（无论官方还是自建网关 One-API 等）
    if base_url:
        kwargs["api_base"] = base_url.rstrip("/")

    if api_key:
        kwargs["api_key"] = api_key

    # ========== 4. 思考模式（端点配置驱动，不判断模型） ==========
    # 注意：reasoning_effort 必须走 extra_body。litellm 对 dashscope 有参数白名单，
    # 放顶层会在本地校验阶段直接抛 UnsupportedParamsError（请求都发不出去）。
    payload = {}

    if thinking == "off":
        payload["enable_thinking"] = False
    elif thinking == "low":
        payload["reasoning_effort"] = "low"

    if extra_body:
        # 高级兜底优先级最高：同名键覆盖 thinking 生成的值
        payload.update(extra_body)

    if payload:
        kwargs["extra_body"] = payload

    # ========== 5. 发起请求并统一异常处理 ==========
    try:
        response = litellm.completion(**kwargs)
        content = response['choices'][0]['message']['content']

        if content:
            return content.strip()

        raise ValueError(f"无法解析 {provider} 的响应: 响应内容为空")

    except litellm.RateLimitError as e:
        # 🆕 429 限流属于"临时性故障"：通常由请求过密引起，等待片刻即可自愈。
        # 不再归类为 QuotaExhaustedError，避免主 API 被整个任务拉黑、
        # 导致备用 API 独自承压白白烧配额。
        # 处理策略：以普通异常抛出 → 上层"当批"切换备用端点继续干活，
        # 下一批仍会优先尝试主 API，天然实现软故障的自动回归。
        raise RuntimeError(
            f"{provider} 触发限流 (429 RateLimitError)，属临时性故障，不拉黑端点: {str(e)[:300]}"
        )

    except litellm.AuthenticationError as e:
        # 鉴权失败（Key 错误或账号封禁）：硬故障，任务期间不会自愈，拉黑
        raise QuotaExhaustedError(
            f"{provider} 鉴权失败或账号异常 (AuthenticationError): {str(e)[:300]}"
        )

    except litellm.BadRequestError as e:
        # 检查 400 错误是否包含额度关键词
        err_str = str(e).lower()
        quota_keywords = [
            'insufficient_quota',
            'quota exceeded',
            'out of quota',
            'insufficient balance',
            '余额不足',
            '额度不足',
            '免费额度',
            '请求次数超过免费配额限制'
        ]
        if any(kw in err_str for kw in quota_keywords):
            # 余额/配额耗尽：硬故障，拉黑
            raise QuotaExhaustedError(
                f"{provider} 请求报错且疑似额度问题 (BadRequestError): {str(e)[:300]}"
            )
        raise

    except Exception as e:
        # 其他网络或未知异常（超时、5xx 等）直接抛出，由上层当批切换端点处理
        raise
