# 大模型思考模式适配（配置驱动）

> 状态：方案已定，B1 待执行
> 起因：接入百炼的强制思考模型（glm-5.4）时 `enable_thinking=false` 直接 400

## 一、实测结论（2026-12-19，百炼兼容模式，直连 requests）

| 模型 | 类型 | 裸调用 reasoning | `enable_thinking:false` | `reasoning_effort:low` | temperature=0.3 |
|---|---|---|---|---|---|
| `qwen4-max` | 混合 | 8 | ✅ 关闭（0） | ✅ | ✅ 支持 |
| `kimi-k3.1-pro` | 混合（可关） | 42 | ✅ 关闭（0） | ✅ 仅降低（18） | ❌ **400 不支持** |
| `glm-5.4` | **强制** | 50 | ❌ **400 `restricted to True`** | ✅ 降到最低 | ✅ 支持 |

两条关键事实：

1. `glm-5.4` 是强制思考模型，**任何形式的关闭参数都会 400**，只能用 `reasoning_effort: "low"` 压到最低。
2. `kimi-k3` 系列**不接受 `temperature != 1`**，传 0.3 直接 400。这是独立于思考模式的另一个兼容问题。

`thinking_budget` 在 `kimi-k3.1-pro` 上明确报「不支持」，不作为方案选项。

## 二、设计原则：配置驱动，不写模型规则表

**放弃**按模型名匹配（账号内 197 个模型，存在 `glm-5.4` / `ZHIPU/GLM-5.4` / `ZHIPU/GLM-5.3-FlashX` 等变体，规则不可收敛）。

改为：每个端点自己声明怎么处理，代码只执行、不判断模型。

### 配置字段（`online_api` 与每个 `fallbacks[]` 项都支持）

| 字段 | 类型 | 语义 |
|---|---|---|
| `thinking` | `"off"` / `"low"` / 不填 | off = 传 `enable_thinking: false`；low = 传 `reasoning_effort: "low"` 且**不传** `enable_thinking`；不填 = 不传任何思考参数 |
| `extra_body` | object / null | 高级兜底，原样合并进请求体，**优先级最高**（覆盖 thinking 生成的同名键） |
| `temperature` | float / null | null 时不传该参数（用于 kimi-k3 这类不接受 0.3 的模型） |
| `max_tokens` | int | 默认提高到 2048（16 句一批，1024 偏紧） |

示例：

```json
"online_api": {
  "provider": "qwen",
  "model": "glm-5.4",
  "temperature": null,
  "thinking": "low",
  "max_tokens": 2048,
  "extra_body": null,
  "fallbacks": [
    { "provider": "qwen", "model": "qwen4-max", "thinking": "off", "temperature": 0.3 }
  ]
}
```

### 配错即报错

不做模型名兜底。给 `glm-5.4` 配 `thinking: "off"` 会 400，自行改配置即可。这是配置驱动的既定代价。

## 三、代码改动

### `backend/llm_adapter.py`

- `send_llm_request` 签名：删除 `enable_thinking`，新增 `thinking: Optional[str] = None`、`extra_body: Optional[dict] = None`；`temperature` 默认改为 `None`
- 删除第 99-113 行整段 `if provider == "zhipu" / "qwen" / "deepseek"` 分支
- 新增执行逻辑：

```python
kwargs = {"model": ..., "messages": ..., "max_tokens": ..., "stream": False}
if temperature is not None:
    kwargs["temperature"] = temperature

payload = {}
if thinking == "off":
    payload["enable_thinking"] = False
elif thinking == "low":
    payload["reasoning_effort"] = "low"   # 探针结论：只能走 extra_body，放顶层会被 litellm 参数白名单拒绝
if extra_body:
    payload.update(extra_body)
if payload:
    kwargs["extra_body"] = payload
```

`reasoning_effort` 放顶层还是 `extra_body`，已由 B1-0 的 litellm 探针定论（见第五节结论）。

### `backend/api/config.py`

- `OnlineApiConfig` / `ApiFallbackItem` 增加 `thinking`、`extra_body`
- `temperature` 改为 `Optional[float]`
- 旧字段 `enable_thinking` 保留一版做迁移：值为 `False` 时映射成 `thinking="off"`，并打 deprecated 日志；不得静默丢弃
- `max_tokens` 默认值 512 → 2048

### `backend/pipeline/translate_online.py`

3 处传参改为传 `thinking` / `extra_body` / `temperature`（含 None 语义），来源为端点配置。

### `config.example.json`

补 `thinking` / `extra_body` 字段示例；`max_tokens` 示例值改 2048。

## 四、阶段划分

| 阶段 | 内容 | 完成判据 |
|---|---|---|
| **B1-0** | litellm 透传探针（不改仓库代码，临时脚本） | 确认 `reasoning_effort` 与 `extra_body` 经 litellm 后仍生效 |
| **B1** | 后端改造 + 离线测试 | pytest 全绿；三个模型真实调用各成功一次 |
| **B2** | 前端配置页 UI | 配置页可选思考模式、可留空 temperature、可填 extra_body |

B1 完成后即可通过改 json 使用，B2 仅为易用性。

## 五、B1-0 探针要回答的问题

用 litellm（而非 requests）调用 `glm-5.4` 与 `qwen4-max`，确认：

1. `reasoning_effort="low"` 作为顶层 kwarg 传给 litellm，是否成功把 glm-5.4 压到最低
2. 若顶层不行，改放 `extra_body={"reasoning_effort": "low"}` 是否可行
3. `extra_body={"enable_thinking": False}` 经 litellm 后是否仍能关闭 qwen4-max 的思考
4. litellm 是否会因未知参数在本地校验阶段就报错

结论需写进本文档第五节末尾，供 B1 实现时照做。

### 结论（2026-12-19 探针实测，litellm 直连百炼兼容模式）

| 探针 | 结果 |
|---|---|
| `glm-5.4` + 顶层 `reasoning_effort="low"` | ❌ 请求根本没发出：`litellm.UnsupportedParamsError: dashscope does not support parameters: ['reasoning_effort']` |
| `glm-5.4` + `extra_body={"reasoning_effort": "low"}` | ✅ 成功，`reasoning_tokens` 从基线 40 降到 0 |
| `qwen4-max` + `extra_body={"enable_thinking": False}` | ✅ 成功，`reasoning_tokens` 从基线 9 降到 0 |
| `litellm.utils.get_optional_params` 本地映射 | 顶层 `reasoning_effort` 直接被参数白名单拒绝；`extra_body` 原样保留 |

**定论：`reasoning_effort` 必须放 `extra_body`，不能放顶层。**
litellm 对 dashscope 有参数白名单，顶层 `reasoning_effort` 在本地校验阶段就抛
`UnsupportedParamsError`（HTTP 请求都没发出去），而 `extra_body` 是整包透传，实测生效。
因此 `thinking="low"` 生成的是 `extra_body` 里的键，与 `thinking="off"` 的 `enable_thinking` 同一个 dict。

## 六、验证矩阵（B1 完成后必跑）

| 模型 | 配置 | 期望 |
|---|---|---|
| `qwen4-max` | `thinking: "off"`, `temperature: 0.3` | 正常返回，`reasoning_tokens = 0` |
| `kimi-k3.1-pro` | `thinking: "off"`, `temperature: null` | 正常返回，不出现 temperature 400 |
| `glm-5.4` | `thinking: "low"` | 正常返回，不出现 `restricted to True` 400 |

## 七、硬边界

- 不改流水线 4 步、任务状态机、产物命名
- 不改 `send_llm_request` 的异常分类（配额/限流/鉴权的分层保持原样）
- 不改 `translate_online` 的批次切分、降级、黑名单逻辑
- 不引入新依赖（litellm 已存在）
- 测试全离线，不发起真实 API 调用（真实调用由 B1 结束后人工执行一次）
