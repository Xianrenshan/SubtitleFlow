# 文案生成启动模板

> 用法：新开一个窗口，复制下面「模板正文」整段，把 `<...>` 占位符改成你要的范围，直接发送。
> 规则依据：`docs/video-distribution-copy-json-sop.md`；字段契约与校验见 `backend/publishing/draft.py`。
> 同目录另有 `asr-term-fix.md`（英文专名纠错）、`zh-note-check.md`（中文字幕 AI 元话术检查）。

## 占位符说明

| 占位符 | 填什么 | 常用值 |
|---|---|---|
| `<范围>` | 处理哪些视频 | `最近 6 个有压制成品的`、`全部只有字幕的`、`task_id 为 xxx 的那条` |
| `<是否覆盖>` | 已存在 `_publish.json` 时怎么办 | `否`（默认，跳过）、`是`（覆盖） |

---

## 模板正文

```
按 docs/video-distribution-copy-json-sop.md 生成文案，写进各任务的 _publish.json。
开工前读一次 AGENTS.md（第 8 条）。

【范围】
处理：<范围>
已存在 _publish.json 时：<是否覆盖>

【第一步：盘点，先给我确认再动手】
列出 output/ 下符合范围的任务，每条给：
task_id | 原标题 | 有无压制成品（<base>_subtitled.mp4）| 已有 _publish.json（有/无）
盘点完停下来等我确认。

【第二步：逐条生成】
确认后，一条任务一个子代理，一次只处理一条，严格隔离：
- 只读 output/<task_id>/ 下的英文字幕 <base>.txt
- 必须分段读到文件末尾（大文件约 1200 行），不许只读开头就动笔
- 严禁引入字幕之外的外部常识；人名按字幕拼写；数字必须以字幕为准，
  ASR 弄乱的数字宁可略过
- 多条题材相近时事实不得串用

【第三步：落盘】
输出 output/<task_id>/<base>_publish.json，字段：
  titles（4 条，第 1 条直译，每条 ≤80 字）
  summary（按 SOP 模块二三段式：前 150 字折叠区 + 2–4 段正文 + 第一人称 + 去 AI 腔自检）
  ads（数组，可为空；start/end 为 HH:MM:SS,mmm，start < end）
  tags_suggest（3–6 个，不带 # 号，不含空格）
写完用 backend.publishing.draft 的 validate_publish_draft 自检，error 必须为 0。

【第四步：汇报】
1. 表格：task_id | 原标题 | 标题数 | 简介字数 | 广告条数 | 有压制成品
2. 广告排查单独用文字列一份清单（不放进表格），格式：
   <编号> <标题> | <start> → <end> | <类型> | <删除/保留> | <衔接说明>
   没有广告的写「无」
3. 每条 json 的绝对路径

【硬边界】
- 不改代码、不改配置、不改字幕文件、不动视频和 srt
- 不发布、不碰 B站 接口
- 每个任务只新增 _publish.json 一个文件
- 不 git commit（output/ 已被 gitignore）
```

---

## 一次只做一部分时的简写

只要文案不要广告排查：

```
按 docs/video-distribution-copy-json-sop.md 给 <范围> 生成 _publish.json，
只做 titles / summary / tags_suggest，ads 写 []。先盘点给我确认。
```

只要广告排查（不改已有文案）：

```
按 docs/video-distribution-copy-json-sop.md 的模块三，扫描 <范围> 的英文字幕，
用文字列出所有广告段（时间轴 + 类型 + 建议删除/保留 + 衔接说明），不要改任何文件。
```
