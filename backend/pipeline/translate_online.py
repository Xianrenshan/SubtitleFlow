#!/usr/bin/env python3
"""
translate_online.py - 在线 API 翻译模块

故障处理架构（两层分离）：
1. 传输层故障（端点不可用）→ 备用 API 切换机制
   - 硬故障（额度耗尽/鉴权失败，QuotaExhaustedError）：当批切换 + 写入黑名单，本任务内永久跳过
   - 软故障（429限流/网络超时等普通异常）：仅当批切换，不拉黑，下一批仍优先尝试主 API
2. 内容层故障（行数对齐失败，BatchAlignmentError）→ 二分降级机制
   - API 本身没问题，但批次太大导致输出被截断/格式错位
   - 立即二分切批重试（绝不换端点、不重试原批次），一路劈到 MIN_PARTIAL_BATCH_SIZE 行以内
   - 小批次仍失败 → 部分接受：解析出几行用几行，缺失行保留英文原文并打日志，任务不失败
"""

import re
import time
from typing import List, Dict, Optional

import litellm

# 引入统一大模型请求适配层
from backend.llm_adapter import send_llm_request, QuotaExhaustedError
from backend.cancellation import PipelineCancelled

# 二分降级的终止阈值：批次切到该行数以内仍对齐失败时，走"部分接受"兜底
MIN_PARTIAL_BATCH_SIZE = 5


class BatchAlignmentError(Exception):
    """
    内容层故障：模型输出的带序号行与输入批次行数不对齐。

    本质原因通常是批次内容过长导致输出被 max_tokens 截断，或模型格式偶发错位。
    该故障与 API 端点无关，切换端点毫无意义，应立即触发二分降级。

    携带 partial_results（已成功解析的 {序号: 译文}），供小批次部分接受兜底使用。
    """

    def __init__(self, message: str, partial_results: Optional[Dict[int, str]] = None,
                 expected_count: int = 0, actual_count: int = 0):
        super().__init__(message)
        self.partial_results = partial_results or {}
        self.expected_count = expected_count
        self.actual_count = actual_count


def _thinking_of(cfg: dict, label: str) -> Optional[str]:
    """取端点的思考模式；旧字段 enable_thinking=false 迁移成 "off"，绝不静默丢弃。"""
    thinking = cfg.get("thinking")
    if cfg.get("enable_thinking") is False and thinking is None:
        print(f"⚠️ [deprecated] {label} 仍在使用 enable_thinking=false，已按 thinking=\"off\" 处理；"
              f"请改用 thinking 字段")
        return "off"
    return thinking


def _get_api_endpoints(config: dict) -> list:
    """
    构建端点链：[主API, 备用1, 备用2, ...]
    """
    api_cfg = config.get("online_api", {})
    endpoints = []

    # 主 API
    if api_cfg.get("base_url") and api_cfg.get("api_key"):
        endpoints.append({
            "name": "主API",
            "provider": api_cfg.get("provider", "openai"),
            "base_url": api_cfg.get("base_url", ""),
            "api_key": api_cfg.get("api_key", ""),
            "model": api_cfg.get("model", ""),
            "temperature": api_cfg.get("temperature"),
            "max_tokens": api_cfg.get("max_tokens", 1024),
            "thinking": _thinking_of(api_cfg, "主API"),
            "extra_body": api_cfg.get("extra_body"),
        })

    # 备用 API 列表
    for fb in api_cfg.get("fallbacks", []):
        if fb.get("base_url") and fb.get("api_key"):
            endpoints.append({
                "name": fb.get("name", "备用API"),
                "provider": fb.get("provider", "openai"),
                "base_url": fb.get("base_url", ""),
                "api_key": fb.get("api_key", ""),
                "model": fb.get("model", ""),
                "temperature": fb.get("temperature") if fb.get("temperature") is not None else api_cfg.get("temperature"),
                "max_tokens": fb.get("max_tokens") if fb.get("max_tokens") is not None else api_cfg.get("max_tokens", 1024),
                "thinking": _thinking_of(fb, f"备用API {fb.get('name', '')}"),
                "extra_body": fb.get("extra_body"),
            })

    return endpoints


def _endpoint_key(ep: dict) -> str:
    """生成端点的唯一标识"""
    return f"{ep['base_url']}|{ep['model']}"


def _call_single_api(ep: dict, prompt: str, system_prompt: str = None,
                     max_tokens: int = 512, temperature: Optional[float] = 0.3,
                     model: str = None) -> str:
    """
    调用单个 API 端点
    """
    try:
        result = send_llm_request(
            provider=ep.get("provider", "openai"),
            api_key=ep['api_key'],
            base_url=ep['base_url'],
            model=model or ep['model'],
            prompt=prompt,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            thinking=ep.get("thinking"),
            extra_body=ep.get("extra_body"),
        )
        return result
    except QuotaExhaustedError:
        raise
    except Exception as e:
        raise e


def call_api_with_prompt(config: dict, prompt: str, system_prompt: Optional[str] = None,
                         max_tokens: int = 512, temperature: float = 0.3,
                         model: Optional[str] = None) -> str:
    """
    通用 API 调用接口（支持多端点回退）。
    供 Step1 提示词生成、Step3 元数据分析、Tailored Prompt 生成等非翻译场景使用。

    故障策略：
    - QuotaExhaustedError（硬故障）→ 拉黑该端点（作用域：当前任务），换下一个
    - 普通异常（429限流/网络故障等临时性故障）→ 当批换下一个端点，但不拉黑
    """
    endpoints = _get_api_endpoints(config)
    exhausted = config.setdefault("_fallback_exhausted", set())

    if not endpoints:
        raise ValueError("在线 API 的 base_url 或 api_key 未配置，且无备用 API")

    last_error = None

    for ep in endpoints:
        key = _endpoint_key(ep)
        if key in exhausted:
            continue
        try:
            result = _call_single_api(ep, prompt, system_prompt, max_tokens, temperature, model)
            if key != _endpoint_key(endpoints[0]):
                print(f"[call_api] ✅ 使用备用端点 {ep['name']} 成功")
            return result
        except QuotaExhaustedError as e:
            print(f"[call_api] ❌ {e}")
            exhausted.add(key)
            last_error = e
            continue
        except Exception as e:
            print(f"[call_api] ⚠️ {ep['name']} 请求失败（临时性故障，不拉黑）: {e}")
            last_error = e
            continue

    raise RuntimeError(f"所有 API 端点均不可用 (共 {len(endpoints)} 个): {last_error}")


def _translate_batch_single_endpoint(ep: dict, texts: List[str], system_prompt: str = "",
                                     context_prev: str = "") -> List[str]:
    """
    使用单个端点进行单次批量翻译。

    🚫 不做任何格式重试、不做网络重试：
    - 行数对不上 → 立即抛 BatchAlignmentError（内容层故障，换端点无意义，上层走二分）
    - 端点故障   → 异常直接上抛（传输层故障，由上层决定是否切换端点）
    """
    model = ep.get("model", "")

    batch_text = "\n".join([f"[{i+1}] {text}" for i, text in enumerate(texts)])

    # 估算活跃 Payload 文本的 Token 数
    try:
        payload_tokens = litellm.token_counter(model=model, text=batch_text)
    except Exception:
        payload_tokens = len(batch_text) // 4

    user_prompt = (
        "请将以下带序号的英文逐句翻译成中文，严格保持 [序号] 格式，"
        "每行输出一个翻译结果，不要解释，不要合并或拆分句子。\n"
        "译文只输出台词本身：禁止括号注释、备注、说明或任何元话语；"
        "若某条是上一句的结尾，直接翻译，不要解释它的归属。\n"
        "注意：部分条目可能是同一句话的子句（以逗号等标点结尾），"
        "翻译时请保持与前后条的语义连贯自然。\n\n"
    )
    if context_prev:
        user_prompt += f"前文参考（保持术语和风格一致）：\n{context_prev}\n\n"

    user_prompt += f"待翻译文本：\n{batch_text}"

    # 构建并计算请求体总 Input Tokens（包含 System Prompt 以及 API 格式包装）
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})

    try:
        total_input_tokens = litellm.token_counter(model=model, messages=messages)
    except Exception:
        total_input_tokens = sum(len(m["content"]) for m in messages) // 4

    # 请求日志：输出请求体的 Token 数以及行数，便于后续优化与调整
    print(f"[translate_online] 🚀 [请求日志] 实例: {ep['name']} | 模型: {model} | "
          f"行数: {len(texts)} 行 | Payload Tokens: {payload_tokens} | "
          f"请求体总 Input Tokens: {total_input_tokens}")

    temperature = ep.get("temperature")
    max_tokens = ep.get("max_tokens") or 1024

    # 单次调用，无重试
    content = send_llm_request(
        provider=ep.get("provider", "openai"),
        api_key=ep['api_key'],
        base_url=ep['base_url'],
        model=model,
        prompt=user_prompt,
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        temperature=temperature,
        thinking=ep.get("thinking"),
        extra_body=ep.get("extra_body"),
    )

    # 解析 [序号] 格式（顺带剥离 AI 元话语注释）
    zh_lines = {}
    meta_boundary = 0
    meta_annotation = 0
    for line in content.split("\n"):
        match = re.match(r'\[(\d+)\]\s*(.*)', line.strip())
        if match:
            idx = int(match.group(1))
            text_val = match.group(2).strip()
            if text_val:
                cleaned, kind = strip_meta_notes(text_val)
                if kind == "boundary":
                    meta_boundary += 1
                elif kind == "annotation":
                    meta_annotation += 1
                if cleaned:
                    zh_lines[idx] = cleaned

    if meta_annotation:
        print(f"[meta_note] 🧹 剥离 AI 注释 {meta_annotation} 处"
              f"（{ep['name']}，批次 {len(texts)} 行）")

    # 边界类注释说明译文可能整体错位：大批次直接二分重发，小批次剥离后继续
    if meta_boundary and len(texts) > MIN_PARTIAL_BATCH_SIZE:
        raise BatchAlignmentError(
            f"{ep['name']} 检测到 {meta_boundary} 处 AI 边界注释，"
            f"译文可能错位，触发二分重发",
            partial_results=zh_lines,
            expected_count=len(texts),
            actual_count=len(zh_lines),
        )
    if meta_boundary:
        print(f"[meta_note] ⚠️ 小批次仍有 {meta_boundary} 处边界注释，"
              f"已剥离接受（批次 {len(texts)} 行）")

    # 对齐完整性硬校验：要求序号 1..N 全部存在且不多不少
    # 不通过 → 立即抛内容层故障异常（携带部分结果供兜底），绝不在此重试或换端点
    expected = set(range(1, len(texts) + 1))
    actual = set(zh_lines.keys())
    if actual != expected:
        missing = sorted(expected - actual)
        raise BatchAlignmentError(
            f"{ep['name']} 行数对齐失败: 期望 {len(texts)} 行, "
            f"实际解析到 {len(zh_lines)} 行 (缺失序号: {missing[:10]})",
            partial_results=zh_lines,
            expected_count=len(texts),
            actual_count=len(zh_lines),
        )

    return [zh_lines[i] for i in range(1, len(texts) + 1)]


def translate_batch(texts: List[str], config: dict, system_prompt: str = "",
                    context_prev: str = "", max_retries: int = 3) -> List[str]:
    """
    批量翻译入口：故障分流中枢。

    分流规则：
    1. BatchAlignmentError（行数对不上，内容层故障）
       → 立即穿透端点循环，触发二分降级（批次对半切，递归重试）
       → 批次已 ≤ MIN_PARTIAL_BATCH_SIZE 行仍失败 → 部分接受兜底
    2. QuotaExhaustedError（额度/鉴权硬故障，传输层）
       → 拉黑该端点（作用域：当前任务），当批切换备用端点重发相同批次
    3. 其他异常（429限流/网络超时等临时性故障，传输层）
       → 不拉黑，当批切换下一个端点重发相同批次；下一批仍优先尝试主 API

    注：max_retries 参数仅为兼容旧调用签名保留，本版本不再做原地重试
    （换端点本身就是传输层故障的解药，原地重试纯属浪费时间）。
    """
    endpoints = _get_api_endpoints(config)
    exhausted = config.setdefault("_fallback_exhausted", set())

    if not endpoints:
        raise ValueError("在线 API 的 base_url 或 api_key 未配置，且无备用 API")

    last_error = None

    try:
        for ep in endpoints:
            key = _endpoint_key(ep)
            if key in exhausted:
                continue
            try:
                return _translate_batch_single_endpoint(ep, texts, system_prompt, context_prev)
            except BatchAlignmentError:
                # 内容层故障：换端点无意义，立即上抛触发二分降级
                raise
            except QuotaExhaustedError as e:
                # 传输层硬故障：拉黑（本任务内永久跳过），当批切换备用端点
                print(f"[fallback] ❌ {ep['name']} 硬故障（额度/鉴权），本任务内永久跳过: {e}")
                exhausted.add(key)
                last_error = e
                continue
            except Exception as e:
                # 传输层软故障：当批切换下一端点，不拉黑，下一批仍优先尝试主 API
                print(f"[fallback] ⚠️ {ep['name']} 临时性故障，当批切换下一端点: {e}")
                last_error = e
                continue

        # 所有端点均硬故障被拉黑，或全部尝试失败
        raise RuntimeError(f"所有 API 端点均不可用 (共 {len(endpoints)} 个): {last_error}")

    except BatchAlignmentError as align_err:
        # ============ 内容层故障恢复：二分降级 / 部分接受 ============

        if len(texts) > MIN_PARTIAL_BATCH_SIZE:
            # 批次还不够小：对半切，递归走完整流程（含端点选择）
            mid = len(texts) // 2
            print(f"[fallback] 🔄 行数对齐失败，启动二分切分："
                  f"将 {len(texts)} 行切分为 {mid} 行 与 {len(texts) - mid} 行重试...")

            # 处理前半部分
            left_texts = texts[:mid]
            left_translated = translate_batch(left_texts, config, system_prompt, context_prev)

            # 提取前半部分翻译的最后三句，作为后半部分极其重要的上游语义环境
            last_three = left_translated[-3:] if len(left_translated) >= 3 else left_translated
            new_context = "\n".join([f"[{k+1}] {text}" for k, text in enumerate(last_three)])

            # 处理后半部分
            right_texts = texts[mid:]
            right_translated = translate_batch(right_texts, config, system_prompt, new_context)

            return left_translated + right_translated

        else:
            # ============ 终极兜底：小批次部分接受 ============
            # 已切到 ≤ MIN_PARTIAL_BATCH_SIZE 行仍对不上：
            # 能解析出几行带序号的译文就算几行；解析不出的行保留英文原文。
            # 打日志记录缺失行号，任务继续，绝不让整个任务因此失败。
            partial = {k: v for k, v in align_err.partial_results.items()
                       if 1 <= k <= len(texts)}
            results = []
            missing = []
            for i in range(1, len(texts) + 1):
                if i in partial:
                    results.append(partial[i])
                else:
                    results.append(texts[i - 1])
                    missing.append(i)

            if missing:
                print(f"[fallback] ⚠️ 小批次(≤{MIN_PARTIAL_BATCH_SIZE}行)对齐失败，部分接受兜底: "
                      f"共 {len(texts)} 行，成功 {len(texts) - len(missing)} 行，"
                      f"缺失 {len(missing)} 行保留英文原文 (缺失行号: {missing})")
            else:
                # 序号越界过滤后恰好齐全的安全分支
                print(f"[fallback] ✅ 小批次对齐失败，但部分结果过滤后恰好完整，已全部采用译文")

            return results


# AI 元话语注释检测：模型偶尔会在译文里塞"（备注：…）""（本句为上一句结尾）"这类说明。
# 合法括号（缩写、译名、片名）很常见，所以只按关键词判定，绝不做"见括号即杀"。
_META_NOTE = re.compile(r"[（(]([^（）()]{1,120})[）)]")
_BOUNDARY_WORDS = (
    "上一句", "上句", "本句", "这句", "此句", "该句", "前一句", "下一句",
    "承接", "上文", "下文", "句意", "语意", "未完", "说话人", "旁白",
)
_ANNOTATION_WORDS = (
    "备注", "注：", "注:", "说明", "解释", "提示", "译注", "注脚",
    "意译", "直译", "译文", "原文",
)
_ENGLISH_META = re.compile(r"\b(note|translator|literally|meaning|i\.e\.)", re.IGNORECASE)


def strip_meta_notes(text: str) -> tuple[str, str]:
    """剥离译文里的 AI 元话语注释，返回 (清洗后文本, 类型)。

    类型：none（没问题）/ annotation（可安全剥掉的说明）/ boundary（"本句是上一句结尾"这类，
    意味着译文可能整体错位，调用方应优先重发而不是简单剥离）。
    """
    kind = "none"

    def _drop(match):
        nonlocal kind
        inner = match.group(1)
        if any(word in inner for word in _BOUNDARY_WORDS):
            kind = "boundary"
            return ""
        if any(word in inner for word in _ANNOTATION_WORDS) or _ENGLISH_META.search(inner):
            if kind == "none":
                kind = "annotation"
            return ""
        return match.group(0)

    cleaned = _META_NOTE.sub(_drop, text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，,、;；")
    return cleaned, kind


def batch_translate_online(entries: List[Dict], config: dict,
                           progress_callback=None, progress_dict=None,
                           cancel_check=None):
    """
    批量翻译核心：在线 API 后端（采用时间无关的全包 Token 动态打包控制）

    cancel_check：零参轮询函数，返回 True 表示任务已被停止，下一批开始前抛
    PipelineCancelled（行为契约见 docs/product-contracts.md）。
    """
    api_cfg = config.get("online_api", {})

    # 动态参数从 config.json 读取
    max_lines = api_cfg.get("max_lines", 20)
    max_payload_tokens = api_cfg.get("max_payload_tokens", 400)
    max_input_tokens = api_cfg.get("max_input_tokens", 1200)
    request_delay = api_cfg.get("request_delay", 0.2)
    model = api_cfg.get("model", "gpt-3.5-turbo")

    system_prompt = config.get("translation_system_prompt", "")
    if not system_prompt:
        system_prompt = (
            "You are a professional subtitle translator.\n"
            "Task: Translate English subtitle text to Simplified Chinese, LINE BY LINE, with STRICT sequence preservation.\n\n"
            "🚨 CRITICAL RULES:\n"
            "1. LINE COUNT MUST MATCH EXACTLY: Input has N lines, output MUST have exactly N lines.\n"
            "2. FORMAT LOCK: Each output line MUST start with '[序号]' followed by Chinese translation.\n"
            "3. ZERO CONVERSATIONAL FILLER: The very first character MUST be '['. No headers, footers, notes, or markdown boxes.\n"
        )

    total = len(entries)
    all_translated = []
    context_prev = ""
    i = 0

    while i < total:
        if cancel_check is not None and cancel_check():
            raise PipelineCancelled(f"翻译在 {i}/{total} 行处停止")

        # 动态计算基础固定开销 (Base Overhead)
        base_messages = []
        if system_prompt:
            base_messages.append({"role": "system", "content": system_prompt})

        user_overhead = "请将以下带序号的英文逐句翻译成中文，严格保持 [序号] 格式，每行输出一个翻译结果，不要解释。\n"
        if context_prev:
            user_overhead += f"前文参考：\n{context_prev}\n\n"
        user_overhead += "待翻译文本：\n"
        base_messages.append({"role": "user", "content": user_overhead})

        try:
            base_tokens = litellm.token_counter(model=model, messages=base_messages)
        except Exception:
            base_tokens = sum(len(m["content"]) for m in base_messages) // 4

        # 动态算出当前批次纯文本可分发到的实际 Token 配额上限
        available_payload_tokens = max(100, max_input_tokens - base_tokens)
        effective_payload_budget = min(max_payload_tokens, available_payload_tokens)

        # 贪婪装配字幕：不考虑时间轴间距，只对行数和动态 Token 预算进行精准卡控
        batch = []
        batch_indices = []
        accumulated_text = ""
        j = i
        while j < total:
            next_line = entries[j]['text']
            candidate_text = accumulated_text + f"[{len(batch) + 1}] {next_line}\n"

            try:
                candidate_tokens = litellm.token_counter(model=model, text=candidate_text)
            except Exception:
                candidate_tokens = len(candidate_text) // 4

            if len(batch) >= max_lines or candidate_tokens > effective_payload_budget:
                if len(batch) == 0:
                    batch.append(next_line)
                    batch_indices.append(j)
                    j += 1
                break

            batch.append(next_line)
            batch_indices.append(j)
            accumulated_text = candidate_text
            j += 1

        # 执行翻译
        zh_texts = translate_batch(batch, config, system_prompt, context_prev)

        # 回填结果
        for idx, zh_text in zip(batch_indices, zh_texts):
            all_translated.append({
                'index': entries[idx]['index'],
                'start': entries[idx]['start'],
                'end': entries[idx]['end'],
                'text': zh_text
            })

        # 更新下一批次所需的前文参考上下文
        last_three_idx = max(0, len(zh_texts) - 3)
        context_prev = "\n".join(
            [f"[{k+1}] {zh_texts[k]}" for k in range(last_three_idx, len(zh_texts))]
        )

        # 回调进度
        last_processed_idx = batch_indices[-1]
        percent = int((last_processed_idx + 1) / total * 100)
        if progress_dict is not None:
            progress_dict["percent"] = percent
        if progress_callback:
            progress_callback(percent, None)

        # 驱动主指针步进
        i = last_processed_idx + 1

        if i < total:
            time.sleep(request_delay)

    return all_translated
