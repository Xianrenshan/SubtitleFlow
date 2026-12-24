# 文案生成启动模板

> 用法：新开一个窗口，复制下面「模板正文」整段，把 `<...>` 占位符改成你要的范围，直接发送。
> 规则依据：`docs/video-distribution-copy-json-sop.md`；字段契约与校验见 `backend/publishing/draft.py`。
> 同目录另有 `asr-term-fix.md`（英文专名纠错）、`zh-note-check.md`（中文字幕 AI 元话术检查）。

## 占位符

| 占位符 | 常用值 |
|---|---|
| `<范围>` | `最近 9 个`、`全部有压制成品的`、`task_id 为 xxx 的那条` |
| `<是否覆盖>` | `否`（默认，跳过已有的）、`是` |

---

## 模板正文

```
按 docs/video-distribution-copy-json-sop.md 生成文案，写进各任务的 _publish.json。
开工前读一次 AGENTS.md（第 8 条）。

【范围】
处理：<范围>
已存在 _publish.json 时：<是否覆盖>

【第零步：准备参考数据（只做一次）】
1. 分区表：读 frontend/data/bili-partitions.json（两级，子分区带 tid）
2. 合集列表：调 GET http://127.0.0.1:8000/api/bili/seasons，把结果存成临时文件供子代理读取
   返回 401（未配 Cookie）就跳过：所有任务都不写 season_id

【第一步：盘点，先给我确认再动手】
task_id | 原标题 | 有无压制成品（<base>_subtitled.mp4）| 已有 _publish.json（有/无）
确认后再往下。

【第二步：并行生成（重点：不要一条一个子代理）】
- 每个子代理处理 3–4 条任务，最多同时跑 3 个子代理
- 每个子代理只读分给它的任务目录，严禁跨任务引用事实、数字、人名

子代理必须遵守：
- 标题：把该任务的英文字幕 <base>.txt 读完到末尾（标题质量靠这个），不许只读开头
- 简介：按 SOP 模块二，一段 2–4 句、60–120 字，**把标题展开**，不要写长、不要打磨
- 标签：3–6 个，不带 # 号
- 分区 tid：读分区表选一个子分区，必填
- 合集 season_id：只在已有合集里选明显匹配的，没有合适的就不写
- 广告：按 SOP 模块四，**先用关键词定位候选段，再局部精读**，不要全文逐行扫

【第三步：落盘与自检】
输出 output/<task_id>/<base>_publish.json：
  titles（4 条，第 1 条直译，每条 ≤80 字）
  summary（一段 2–4 句，展开标题）
  ads（可为空；时间轴 HH:MM:SS,mmm，start < end）
  tags_suggest（3–6 个）
  tid（必填，必须在分区表里存在）
  season_id（可选，必须在合集列表里存在；没有合适的不写）
写完用 backend.publishing.draft 的 validate_publish_draft 自检，error 必须为 0。

【第四步：汇报】
1. 表格：task_id | 标题数 | 简介字数 | 广告条数 | tid（分区名）| season_id（合集名或空）| 有无压制成品
2. 广告排查单独用文字列一份清单（不放进表格），格式：
   <编号> <标题> | <start> → <end> | <类型> | <删除/保留> | <衔接说明>
   没有广告的写「无」
3. 每条 json 的绝对路径

【硬边界】
- 不改代码、不改配置、不改字幕文件、不动视频和 srt
- 不发布、不碰投稿接口；唯一允许的网络请求是 GET /api/bili/seasons
- 每个任务只新增 _publish.json 一个文件
- 不 git commit（output/ 已被 gitignore）
```

---

## 简写版本

只要文案、不要广告排查：

```
按 docs/video-distribution-copy-json-sop.md 给 <范围> 生成 _publish.json，
只做 titles / summary / tags_suggest / tid / season_id，ads 写 []。
每 3–4 条派一个子代理并行。先盘点给我确认。
```

只要广告排查、不改任何文件：

```
按 docs/video-distribution-copy-json-sop.md 的模块四，扫描 <范围> 的英文字幕，
先用关键词定位候选段再局部精读，用文字列出所有广告段
（时间轴 + 类型 + 建议删除/保留 + 衔接说明），不要改任何文件。
```
