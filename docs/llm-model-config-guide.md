# 大模型参数配置判定手册

> 用途：换模型 / 接新模型时，按本文判断 `thinking`、`temperature`、`max_tokens` 该怎么填。
> 背景与决策依据见 `docs/decisions.md` ADR-003，方案见 `docs/llm-thinking-plan.md`。
> 适用前提：`provider = "qwen"`（阿里百炼 OpenAI 兼容模式），走 `extra_body` 透传。

## 一、需要判断的三件事

| 判断项 | 结论决定什么 | 判断错会怎样 |
|---|---|---|
| 思考模式能不能关 | `thinking` 填 `"off"` 还是 `"low"` | 填 `off` 但模型强制思考 → 400，翻译整批失败 |
| 是否接受 `temperature` | `temperature` 填数值还是 `null` | 模型只收 1 时传 0.3 → 400 |
| 默认思考是否吃掉输出预算 | `max_tokens` 填 2048 还是更大 | 思考耗光预算 → 返回空内容，表现为「无法解析响应」 |

## 二、判定流程（每次换模型照做）

### 第 1 步：确认模型名存在

```bash
python -c "import json,requests;c=json.load(open('config.json',encoding='utf-8'))['online_api'];r=requests.get(c['base_url'].rstrip('/')+'/models',headers={'Authorization':'Bearer '+c['api_key']},timeout=30).json();print([m['id'] for m in r.get('data',[]) if '关键词' in m['id'].lower()])"
```

把「关键词」换成模型族（如 `glm`、`kimi`）。注意同一模型常有多写法（`glm-5.4` 与 `ZHIPU/GLM-5.4`），任选其一即可。

### 第 2 步：跑探针（本文第三节脚本）

脚本会依次尝试 5 种调用，打印每种的 `reasoning_tokens` 与报错原文。

### 第 3 步：照第四节对照表落配置

### 第 4 步：真实翻译一次验证

改完 `config.json` 重启后端，跑一条短视频的「翻译」阶段，确认没有 400、没有空返回。

## 三、探针脚本

保存为临时文件（放 `%TEMP%`，不要放仓库），改 `MODEL` 后执行。

```python
import json
import time

import requests

cfg = json.load(open(r"d:\SubtitleFlow\config.json", encoding="utf-8"))
oa = cfg["online_api"]
key = oa["api_key"]
base = oa["base_url"].rstrip("/")
H = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}

MODEL = "glm-5.4"  # ← 改成要测的模型
PROMPT = "把这句英文翻译成中文，只输出译文：Hello world."


def call(label, extra=None, temperature=None, max_tokens=64):
    body = {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": max_tokens}
    if temperature is not None:
        body["temperature"] = temperature
    if extra:
        body.update(extra)
    t0 = time.time()
    r = requests.post(base + "/chat/completions", headers=H, json=body, timeout=120)
    cost = time.time() - t0
    d = r.json()
    if d.get("error"):
        e = d["error"]
        print("[{}] FAIL {:.1f}s code={} msg={}".format(label, cost, e.get("code"), str(e.get("message"))[:140]))
        return
    u = d.get("usage") or {}
    det = u.get("completion_tokens_details") or {}
    msg = ((d.get("choices") or [{}])[0].get("message") or {})
    print("[{}] OK {:.1f}s content={!r} completion={} reasoning={}".format(
        label, cost, (msg.get("content") or "").replace("\n", " ")[:60],
        u.get("completion_tokens"), det.get("reasoning_tokens")))


call("1-bare")                                              # 看默认是否思考
call("2-enable_thinking=false", {"enable_thinking": False})  # 能否完全关闭
call("3-reasoning_effort=low", {"reasoning_effort": "low"})   # 能否降到最低
call("4-temperature=0.3", temperature=0.3)                   # 是否接受常见温度
call("5-max_tokens=64-temp=1", temperature=1)                # 看思考是否吃光预算
```

`reasoning_effort` 必须放 `extra_body`（即请求体的顶层字段），**不能**作为 litellm 的顶层 kwarg——
litellm 对 dashscope 会直接抛 `UnsupportedParamsError`，请求发不出去。

## 四、结果 → 配置对照表

| 探针现象 | 判定 | 配置写法 |
|---|---|---|
| 裸调用 `reasoning_tokens` 为 0 或不存在 | 不思考的普通模型 | `thinking` 不填 |
| 裸调用有 reasoning，且 `enable_thinking=false` 成功且 reasoning 归 0 | 混合型（可关） | `"thinking": "off"` |
| `enable_thinking=false` 报 `restricted to True` / `not supported`，但 `reasoning_effort=low` 成功 | **强制思考** | `"thinking": "low"` |
| `temperature=0.3` 报 `not supported` | 不接受该温度 | `"temperature": null` |
| 传 `max_tokens=64` 时 `content` 为空、reasoning 占满 | 默认思考吃预算 | `"max_tokens": 4096`（翻译场景） |
| `extra_body` 里某个参数报 unknown | 不支持该参数 | 从配置里删掉，或在 `extra_body` 里换写法 |

配错的表现就是 400，后台会打印 B站/网关返回的原文，照着改即可，不需要改代码。

## 五、已知模型速查（2026-12-19 实测）

| 模型 | 类型 | thinking | temperature | 备注 |
|---|---|---|---|---|
| `qwen4-max` | 混合 | `"off"` | `0.3` | 裸调用 reasoning≈8；关闭后为 0 |
| `kimi-k3.1-pro` | 混合（可关） | `"off"` | `null` | **只接受 temperature=1**；不支持 `thinking_budget` |
| `glm-5.4` | **强制** | `"low"` | `0.3` | 任何关闭参数都 400 |
| `deepseek-v4.1-flash-1214` | 未实测 | 待测 | 待测 | 当前作 fallback 使用 |

## 六、常见报错对照

| 报错原文片段 | 原因 | 处理 |
|---|---|---|
| `Parameter 'temperature'=0.3 is not supported` | 该模型只接受特定温度 | `temperature: null` |
| `The value of the enable_thinking parameter is restricted to True` | 强制思考模型 | `thinking: "low"`，不要填 `off` |
| `Parameter thinking_budget is not supported` | 该模型无预算参数 | 不要用 `thinking_budget`，改用 `reasoning_effort` |
| 返回 `content` 为空字符串 | 思考吃光 `max_tokens` | 提高 `max_tokens`，或把思考关掉 |
| `does not support parameters: ['reasoning_effort']` | litellm 顶层参数白名单拒绝 | 把 `reasoning_effort` 放进 `extra_body` |
| 401 / `invalid_api_key` | 密钥未填或失效 | 检查 `online_api.api_key` |

## 七、两个容易踩的点

1. **`config.json` 会覆盖代码默认值。**
   `api/config.py` 里 `max_tokens` 默认 2048，但配置文件里写了多少就用多少。
   改完代码默认值不等于生效，必须看配置文件。

2. **fallback 要单独配。**
   主 API 与每个 `fallbacks[]` 项是各自独立的配置对象，
   给主 API 配了 `thinking: "off"` 不代表 fallback 也有；漏配会按"不传思考参数"走。
