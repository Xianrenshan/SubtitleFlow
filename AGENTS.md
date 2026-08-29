# SubtitleFlow — 给 AI 会话的项目说明

个人项目：上传英文视频 → 输出带中英双语字幕的成品。FastAPI 后端 + CDN 引入的 Vue 3 前端，无构建步骤。
后端约 3.9k 行，29 个 Python 文件。**任何改动请遵守文末的验收标准。**

## 流水线与步骤间契约

`backend/pipeline/runner.py` 串起 4 步。**步骤之间不传对象，只传文件**，所以文件名和文本格式就是接口：

| 步 | 模块 | 输入 | 输出（均在 `output/<task>/`） |
|---|---|---|---|
| 1 | `step1_generate_prompt.py` | 视频标题 | ASR 提示词（注入 Whisper `initial_prompt`） |
| 2 | `step2_whisper.py` + `subtitle_reconstruction.py` | 视频 | `<base>.srt`、`<base>.txt`、`<base>_words.json` |
| 3 | `step3_analyze_and_translate.py` | `<base>.txt` | `<base>_zh.srt`、`<base>_zh.txt`、`<base>_meta.json` |
| 4 | `step4_burn_subtitles.py` | 两个 srt + 视频 | 成品 mp4 |

- 唯一的跨步格式：`<idx>\n<HH:MM:SS,mmm> --> <HH:MM:SS,mmm>\n<text>\n\n`。
  写方是 `subtitle_reconstruction.format_timestamp`，读方是 `step3.parse_subtitle_entries` 里的硬编码正则。
  **改任一侧格式必须同时改另一侧**，`tests/test_subtitle_parsing.py` 有往返测试会挡。
- 步骤可跳过重跑，判据是"输出文件存在且非空"（`runner.py:39`）。
- `<base>_words.json`（词级时间戳）目前**没有任何消费者**，step4 的 `words_json_path` 参数收了也不用。

## 配置

`config.json`（gitignore，含真实密钥，**绝不提交**）由 `backend/config.py` 在 **import 期**读取，
路径可用环境变量 `SUBTITLEFLOW_CONFIG` 覆盖。模板是 `config.example.json`。

后端读配置只认 `config.get("<段名>")`，段名/键名写错不会报错，只会**静默退回硬编码默认值**
（曾经真实发生过：代码读 `subtitle`，配置给 `subtitle_reconstruction`，整节调参失效）。

## 任务生命周期

状态共 5 个：`pending / processing / success / failed / cancelled`；消费者（`backend/tasks.py` consumer_loop）
**串行**取队列任务，失败隔离（一个任务失败不连坐排队任务）。停止（`POST /api/tasks/{id}/cancel`）
走协作式取消：步骤之间查状态、翻译批循环与 ffmpeg 进度循环轮询事件（`backend/cancellation.py`）；
Whisper 转录不可打断，跑完后即止步，**不再发起后续 API 调用**。
完整行为契约（停止/删除/重新制作/失败隔离）在 `docs/product-contracts.md`——
**改生命周期先改那份文档，再改代码，并同步 `tests/test_task_lifecycle.py`。**

## 跑测试

```bash
pip install -r requirements-dev.txt   # 只有 pytest
python -m pytest                      # 全离线：不联网、不加载模型、不需要 ffmpeg
```
约 28 秒，但测试本体只占 ~1.5 秒，其余是 `import torch / stable_whisper / litellm` 的固定开销
（`tests/conftest.py` 已屏蔽 litellm 联网拉 cost map）。

测试边界：
- 纯函数与 `subtitle_reconstruction` 引擎（假 Whisper 对象 + `tmp_path`）已覆盖。
- LLM 故障分流靠 monkeypatch `translate_online.send_llm_request` / `llm_adapter.litellm.completion` 覆盖，
  **不要在测试里发起真实 API 调用**（会烧配额）。
- Whisper 转写质量、ffmpeg 压制效果、ASS 排版观感**无法自动化验证**，只能改完跑一个真实视频人眼看。
- `step2_whisper` 可以正常 import（`stable-ts` 装的是 `stable_whisper` 模块），但只有 `format_timestamp`
  这类纯函数适合离线测试；`run_whisper()` 会真的加载模型，**不要在测试里调它**。

## 已知缺陷与刻意取舍（改到相关代码时请注意，别顺手"验证通过"）

- `step4.split_text_into_lines` 的约束优先级是 **不丢文本 > 行数上限 > 单行宽度**：文本长到 2 行装不下时，
  最后一行会超出 `max_chars`（ASS `WrapStyle=1` 下会顶出画面，看得见、好回改）。这是刻意选择，
  **别改回"截断保宽度"**——修复前中文丢尾部、英文丢剩余词，都是静默的。
  由 `tests/test_subtitle_layout.py::test_long_text_is_never_silently_truncated` 守住。
- `parse_color` 不支持 3 位缩写十六进制（`#fff` 会抛 ValueError 打断 step4）。
- 时间格式化函数有 3 份独立实现：`subtitle_reconstruction.format_timestamp`、`step2_whisper.format_timestamp`（逐字重复，
  已由 `tests/test_subtitle_parsing.py` 钉住两者必须一致）、
  `crop_service.time_str_to_seconds` / `step4.time_str_to_seconds`（后者用裸 `except:` 把非法输入变成 0）。
- 观测手段只有 `print`（91 处）。`backend/utils/logger.py` 的 `setup_logger` 无人调用，是死代码。
- `online_api.system_prompt`、`batch_mode`、`batch_size`、`time_window` 和 `features` 里 3 个 `enable_*_agent`
  目前**后端没有任何读取点**（改前端设置界面时别以为它们生效了）。

## 验收标准（每轮改动都要满足）

1. `python -m pytest` 全绿。不许随手加 `xfail`/`skip` 来让测试通过；确实要钉住已知缺陷时用 `strict=True`，
   并在 reason 里写清"修好后请删标记"。
2. 新增或改名配置键：同步 `config.example.json` + `backend/api/config.py` 的 Pydantic 模型，
   并确认 `tests/test_config_contract.py` 三条一致性测试仍绿——它是防静默失效的护栏，不要放宽它。
3. 改动 `subtitle_reconstruction` / `translate_online` / `step4` 的切分、降级、排版逻辑：
   补或改对应测试，不要在没跑过 pytest 的情况下声称"改好了"。
4. 不引入构建系统、前端测试框架或 CI：本项目刻意保持零构建、依赖里有 torch 和模型权重，CI 不划算。
5. 密钥不落任何被跟踪文件。`.gitignore` 已忽略 `config.json`、`uploads/`、`output/`、`logs/`、`tasks.db`、
   `tools/test_video/`、`tools/tools_code/`（注意 `tools/intro_video/*.mp4` 是随仓库提交的）。
   `tools/tools_code/check_api.py` 里硬编码了一个明文可用密钥——它没进过 git 历史（已核对全量历史），
   但请改成从环境变量读取，别哪天顺手把整个 `tools/` 强制加进版本库。
6. 改动任务生命周期（状态机、停止、删除、重新制作、队列语义）：先改 `docs/product-contracts.md`，
   再改代码，同步 `tests/test_task_lifecycle.py`，并确认前端把 `cancelled` 当终态（轮询/徽章/状态文案）。
