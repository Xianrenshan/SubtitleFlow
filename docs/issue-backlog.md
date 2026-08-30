# 问题清单（排查记录，不是待办承诺）

生成于 2026-08-30 的一轮全项目排查。**本轮只登记，不修任何东西。**
每条都标了证据位置，以及我核到什么程度：

- `实测` = 我写了最小复现脚本跑过，行为已确认
- `核对` = 我逐行读过相关源码确认成立
- `推测` = 有代码证据但触发条件/影响面未验证，动手前先复核

优先级判据：**会不会让用户拿到错成品或丢数据 > 会不会静默失效 > 观感**。
"静默失效"排第二，是因为这个项目已经真实踩过一次（配置段名写错导致整节调参失效）。

**修复进度**：条目修掉后不删，改为在标题后追加 `✅已修`，并在下面的"已修记录"里写清改法与验证方式。
状态含义：`已修` = 改动已落地并通过全量 pytest；其余条目一律**未动**。

---

## 已修记录

### 第 1 轮（2026-08-30）：P0-1 + P1-9 + P2-20 前半

| 条目 | 改法 | 验证 |
|---|---|---|
| P0-1 心跳泄漏 | `heartbeat_updater` 不再"内部 create_task 后 return 壳"，循环内联进协程本身；`runner.safe_cancel` 增设非取消异常兜底，避免心跳自身异常从 `finally` 冒出去盖住真实失败原因；回调异常改为 best-effort（打印后丢弃本轮） | 新增 `tests/test_heartbeat_lifecycle.py`（2 条）。用 `git show HEAD:` 取修复前实现跑同一断言，实测旧实现 cancel 时 3 次 / cancel 后 8 次 / 残留 1 个后台任务 ⇒ 判 FAIL；修复后停在 3 次且无残留任务 |
| P1-9 空更新静默 | `database.update_task` 在带 `expected_step` 且 rowcount 为 0 时打印一行线索（不改返回值、不抛异常） | 新增 2 条测试：`test_stale_progress_write_is_dropped_and_loud`（钉住"匹配则写、不匹配则整条丢弃"这一语义，此前零覆盖）+ `test_stale_progress_write_prints_hint` |
| P2-20 前半 | `app.js` 停表分支补 `cancelled` | 静态核对 + `node --check` 通过。**未跑 UI**（需要真实后端与一个 cancelled 任务） |

基线未破：改动前 `165 passed / 31.16s`，改动后 `169 passed / 31.23s`，`tests/test_task_lifecycle.py` 单跑退出码 0。
未触碰 `docs/product-contracts.md`：`app.js` 那处只是让前端更符合契约 §前端 已有的"cancelled 视为终态"要求，未改任何状态语义。

**两点补充：**

- 下文各条目里的 `文件:行号` 是**修复前**的位置。已修条目的行号会随改动漂移，读的时候留意。
- 本轮写测试时实测踩到一个新问题，登记在此（未修）：
  **31a. 临时 sqlite 在整个模块内共享、用例之间不清库 ⇒ 队列类断言依赖执行顺序。** `实测`
  新用例用 `create_task()` 留下一行 `pending`，就把后面的
  `test_uploading_tasks_are_not_consumed`（`test_task_lifecycle.py`）和 `test_consumer_picks_tasks_in_submission_order`
  两条队列断言打翻了（我第一版就是这么失败的）。
  现有 `test_task_lifecycle.py:198,212,230` 同样在留脏行，只是恰好排在受影响用例之后。
  影响：谁以后加个建 pending 记录的用例，就会看到"跟我改动无关的测试莫名红了"。
  修法方向：给 `_db` fixture 加每例清表，或让队列断言按 `batch_id`/`task_id` 收窄查询范围。

### 第 2 轮（2026-08-30）：P0-2 + P1-37 + P2-16 局部

| 条目 | 改法 | 验证 |
|---|---|---|
| P0-2 停止的上传任务被复活 | **契约先行**：`docs/product-contracts.md` 状态机节加上"翻转带状态守卫"、停止节加"**停止即止损**"三条（拒收迟到分片 / 合并产物丢弃不入队 / 前端不得显示成失败）。实现：新增 `database.mark_upload_pending()` 做 `WHERE status='uploading'` 的单条条件 UPDATE 并返回是否生效；`upload.py` 两处无条件写 `pending` 全部改走它，未生效则删除已合并视频、清理会话、返回 `discarded`；`upload_chunk` 在记录已非 `uploading` 时返回 409 | 新增 2 条 DB 级测试（正常翻转 / 已停止不被复活且不被消费者取走）。另用 `TestClient` 跑端点级三场景，全部 PASS：①分片传完→停止→complete 返回 `discarded`、DB 仍 `cancelled`、合并文件不残留、不入队；②传到一半停止→后续分片 409；③**未停止的正常上传仍能翻转为 `pending` 且文件落盘**（反向对照，确认没把好路径改坏） |
| P1-37 stdout 重定向即崩 | `backend/main.py` 导入期 `_ensure_utf8_console()`：仅当流的编码不是 UTF-8 时才 `reconfigure(encoding="utf-8", errors="replace")`，交互式控制台（本就 UTF-8）不动；流被替换成不可重配置对象时静默跳过 | 新增 `tests/test_stdout_encoding.py`（3 条）。另做 A/B 实测：同一 `reconstruct_and_save` 调用接管道，不导入 main 时抛 `UnicodeEncodeError: 'gbk' codec can't encode '\U0001f680'`，导入后打印成功 |
| P2-16 局部 | 前端 `useUpload.js`：上传成功只在条目仍为 `uploading` 时才显示排队中；catch 里若已被用户停止则按预期吞掉（不改状态、**也不冒泡打断同批其他文件**——否则新加的 409 会让 P2-16 的"一失败拖垮整批"更容易触发） | `node --check` 通过。**未跑 UI** |
| 顺手 | `upload.py` 两处与库不符的返回值：`/upload/complete` 的 `status:"processing"` → `"pending"`、`/upload/subtitle` 的 `"processing"` → `"ok"`（已 grep 确认前端不消费该字段，只读 `detail`）；删掉 rmtree 后对 meta 的死写与两段注释掉的旧启动代码；`useUpload.js:184` 那个两分支同值的三元式 | 全量测试与端点场景 ③ 均覆盖 |

全量：`169 passed` → **`174 passed`**，pytest 退出码 0；契约两处改动同步在
`docs/product-contracts.md`（状态机 / 停止 / 守门测试清单三处）。

### 第 3 轮（2026-08-30）：P1-10 + P1-38（掩码部分）+ 写入侧严格化

| 条目 | 改法 | 验证 |
|---|---|---|
| P1-38 密钥回显 | `GET /api/config` 对 `online_api.api_key` 与各 `fallbacks[i].api_key` 做掩码（只留末 4 位，前缀 `****`）。**`0.0.0.0` 保持不变**（手机/平板要访问） | 3 条测试 + 实机 `curl`：真实配置经服务端返回后主/备密钥均为 `****…`，响应全文不含明文 |
| 掩码不可回写 | `_restore_masked_keys()`：提交回来的密钥若仍是掩码则还原成真值再合并；备用端点按 `base_url`+`model` 精确匹配还原，**匹配不到就 422**（新端点必须填真密钥，不能让掩码冒充） | 4 条测试覆盖：没动密钥栏→真值不变、填了新密钥→正常覆盖、清空 fallbacks→仍能真清空（守卫没变成"什么都删不掉"）、新端点带掩码→422 |
| P1-10 加载失败清空密钥 | 前端加 `configLoaded` 闸门：`loadConfig` 不再 `.catch(()=>{})` 吞错，失败时显示原因并**禁用保存按钮**；另外把后端 422 的 `detail` 数组摊成人话显示 | 真实浏览器双向验证：①正常路径点保存 → 落盘配置与原始**逐段零差异**（幂等，`api_key` 仍是真值不是掩码）、`POST /api/config` 200、控制台零告警；②用 initScript 在挂载时掐掉 `/api/config` → 按钮 `disabled=true`、提示"配置未加载成功（Failed to fetch…），为避免覆盖真实配置已禁用保存" |
| 写入侧假成功 | `ConfigUpdate` 加 `model_config=ConfigDict(extra="forbid")`：拼错的段名返回 422 而不是 200 却什么都没写。顺带 `.dict()` → `.model_dump()` | `{"subtitle": {...}}` → 422 且文件字节未变 |

**刻意没做**：嵌套模型（`FeaturesConfig` / `FontConfig` 等）**没有**开 `extra="forbid"`。
理由：顶层 forbid 已经挡住历史上真踩过的那类错误（段名写错），而嵌套一开，
`config.json` 里任何多出来的键都会让设置页保存直接 400/422 ——把"静默失效"换成"页面不可用"，
在零构建的个人项目里风险不对等。等哪天真出现嵌套键拼错再单独评估。

全量：`174 passed` → **`180 passed`**，pytest 退出码 0。
真实 `config.json` / `uploads/` / `output/` / `tasks.db` 未被验证过程写入
（验证走的是 `SUBTITLEFLOW_CONFIG` + 临时 DB/目录，用毕已删；`config.json` 仍为 3050 字节 / 08-29 19:20）。
唯一副作用见 **36a**：`tasks.db` 被一次 `init_db()` 补上了 `batch_id` 列（预期内的自动迁移）。

### 第 4 轮（2026-08-30）：P1-7 + P1-8 本地/ollama 翻译后端整段下线（用户决策：删）

| 范围 | 改动 |
|---|---|
| 实现 | 删除 `backend/pipeline/ollama_utils.py`、`backend/pipeline/translate_local.py` 两个模块（`git rm`，历史可恢复）；`step3` 去掉无条件 `import batch_translate_local` 与 `batch_translate` 里的三分支后端选择，折叠为只走在线 API；`runner.py` 去掉 `config["translate_backend"] = "online_api"` 那行硬覆写 |
| 配置 | `config.example.json` 与实际 `config.json` 各删 `translate_backend` / `ollama`（18 键）/ `local_translation`；`api/config.py` 删 `OllamaModelConfig`、`OllamaConfig`、`LocalTranslationConfig` 及 `ConfigUpdate` 对应三字段。顶层段 11 → **8** |
| 前端 | 设置页删"模型设置"整卡（ollama 分析/翻译模型与温度）、"翻译方式"下拉（两个选了也不生效的选项）、local_transformers 的模型路径/视频主题两行；在线 API 卡片改为无条件显示；`useConfig.js` 同步删 `ollama`/`translate_backend`/`local_translation` 初始值与 `topicPreset`/`onTopicChange` |
| 文档 | `readme.md` "翻译后端三选一（方案 A/B/C）"改写为只有在线 API；核心依赖去掉 `transformers` |

**为什么必须连 `config.json` 一起删**：第 3 轮已上 `extra="forbid"`，若真实配置里留着这三段，
`GET /api/config` 会把它们带回表单、表单再原样提交 → **设置页保存直接 422**。
备份保留在 `config.json.bak-20260830`（已给 `.gitignore` 补 `config.json.bak*`，密钥不会被跟踪）。

**验证**：`180 passed` 不变、退出码 0；`test_config_contract.py` 5 条在"模板/Pydantic/读取者三方都只剩 8 段"
的新事实下全绿（**未放宽任何断言**）；折叠后的 `batch_translate` 单独冒烟——两条 prompt 来源都正常
（配置已有 → 直接透传；没有 → 生成 fallback 并写回，986 字符）。
真实浏览器复验：设置页渲染 4 张卡（功能开关 / 翻译 API / 字幕样式 / 片头设置）、页面不再出现
"分析模型/翻译方式/视频主题"等字样、点保存 → `POST /api/config 200` + toast"配置保存成功"、
**保存后落盘配置与仓库旁 `config.json` 深度等价（幂等）**、`api_key` 仍是 116 位真值不是掩码、
服务端日志 0 异常、浏览器控制台 0 消息。验证走隔离实例（临时配置/临时库/临时上传目录），用毕已删。

**顺带确认的一件事**：本轮又一个验证脚本因为没先 `import backend.main` 就在 step3 的
`⚠️` print 上抛了 `UnicodeEncodeError` —— 反向印证了 P1-37 的判断不是理论推演。

### 第 5 轮（2026-08-30）：小事实错误与死代码一批（用户拍板：不按优先级，只修"百分百错的"）

| 条目 | 改法 | 验证 |
|---|---|---|
| P3-35 `.DS_Store` | `git rm --cached`（`.gitignore` 本就有它，只是对已跟踪文件无效） | `git status` 确认移出跟踪，本地文件保留 |
| P3-34 文档漂移（除 check_api.py 与"配置写入"契约节外全部） | AGENTS.md：状态 5→6（补 `uploading`）、跳步判据行号 `:39`→`:53-54`、契约测试 3→5 条、后端文件数 29→28；readme：Python 版本统一 3.10+、"单文件 HTML"改为实际结构、核心依赖重写为代码真实直接 import（stable-ts/litellm/pysubs2/deepfilternet）、Step2 引擎表述 | 逐条改前核实：`find+wc` 数文件与行数、`grep -c` 数测试函数、grep 实际 import |
| P1-12 默认值方向 | `step3` 四个 `features.get(..., True)` → `False`，与 Pydantic/config 默认一致 | 静态核对；`178 passed` 覆盖 |
| P2-25 选不到非通用格式 | `upload-tab.html` accept 追加 `.mkv,.avi,.mov,.flv,.ts`，与后端白名单（7 种）对齐 | 静态核对；文案"支持 MKV"由假变真。**未跑 UI** |
| P3-34 `.dict()` 残留 | `crop.py` 两处 → `model_dump()` | `178 passed`（crop 用例覆盖） |
| P3-34 单数路由 | `GET /api/task/{id}` → `GET /api/tasks/{id}`；前端 `useUpload.js` 两处调用点同步；改前确认无路由冲突（无既有 `GET /tasks/{task_id}`）、测试无命中 | `178 passed` + grep 全仓无 `/api/task/` 残留。**未跑 UI** |
| P3-30 死代码 | 删 `generate_prompt_legacy`、`translate_online._time_to_seconds`（删后 AGENTS.md"三份时间转换"清单重新变准）；`heartbeat_updater` 删 `get_eta` 形参及其死分支（**`interval` 保留**：基线登记说两个参数都零调用者，核读发现 `tests/test_heartbeat_lifecycle.py` 用 `interval=0.01` 加速，只删了 `get_eta`，两处测试调用同步改为关键字传参） | `178 passed`（含两条心跳生命周期用例） |
| P3-30 `split_chinese_line` | 函数与它的两条测试一并删除（用户确认：生产零调用、测试守死代码） | `178 passed` |
| P3-30 前端死变量 | `useUpload.js` 删 `totalChunksSum` / `uploadedChunksSum`（声明、两处累加、重置），保留 `updateTotalProgress()` 调用 | `node --check` 通过。**未跑 UI** |

**基线核对时的纠偏与确认**：
- 纠偏：心跳条目原文说 `get_eta`/`interval` 都无人传，实际 `interval` 被测试用于加速，本轮只删了 `get_eta`；
- 确认：`useUpload.js` 的 `totalChunksSum/uploadedChunksSum`"算完不用"经核读成立——
  进度条用的 `updateTotalProgress()` 从 `batchTasks` 重新求和，不读这两个变量。

全量：基线 `180 passed` → **`178 passed`**（-2 = 删掉的两条守死代码测试），退出码 0。
本轮无行为变更、未触碰 `docs/product-contracts.md`、未跑 UI；
`config.json` 中"备用端点与主端点完全相同"（P0-4 根因）属用户配置，已提示、未代改。

### 第 6 轮（2026-08-30）：永真测试写真断言（组 4）+ 首次真实 UI 验证

| 条目 | 改法 | 验证 |
|---|---|---|
| P3-31 layout 钳制恒真 | `test_max_chars_stays_within_bounds`（断言钳制范围、而被测函数自己就钳制 ⇒ 永真）替换为 `test_max_chars_is_pinned_to_formula` 8 例钉死值表 + 上限钳制用例（480p/8pt→55）。期望值用真实函数算出并与手算交叉核对 | 钉死值含两处钳制边界；`(False,1080,64)=71` 是 float 截断真实值，测试里留了注释防误当笔误 |
| P3-31 filename_sanitize | 新增 `test_illegal_chars_are_replaced_not_dropped` 钉死替换规则（非法字符→下划线、中文与顺序保留；刻意用无路径分隔符输入，避免 `Path.stem` 的操作系统差异——带分隔符的旧输入在 Windows 下会被截到只剩 'd'）；原"可用作路径"用例改双函数参数化并加空名断言 | `184 passed` |
| P3-31 crop_math 零断言 | 三例补返回契约 `is None` 与"校验不改写入参"断言；新增 `test_overlap_by_an_epsilon_is_rejected`（相邻是边界、早 0.001s 即重叠）与 `test_unordered_overlap_is_still_rejected`（钉住内部排序——删掉 `parsed.sort()` 立刻红，此前乱序重叠零覆盖） | `184 passed` |
| P3-31 config_contract 名实不符 | 更名 `test_template_ships_placeholders_not_real_secrets`，`in` 改精确相等；docstring 写明 config.json 是 gitignore 的机器本地文件、防真密钥入库靠 .gitignore 与验收第 5 条而非本测试 | `184 passed` |
| UI 全验证（补第 5 轮的"未跑 UI"欠账） | 起 `python run.py`（0.0.0.0:8000），真实浏览器核对：三标签页渲染正常；DOM 的 `accept="video/*,.mkv,.avi,.mov,.flv,.ts"` 生效；页面内 `fetch('/api/tasks/{id}')` 200、旧单数路由 404（第 5 轮改名的首次实证）；任务历史渲染任务卡与下载/裁剪按钮；设置页 4 张卡、密钥显示 `****mj_s`、全页无明文密钥 | 控制台唯一一条 404 是主动探测旧路由所致，应用侧零报错；验证后服务已停 |
| P0-4 用户决策 | 用户确认备用端点与主端点相同是有意设置，条目降级存档、不再跟进 | — |

**顺带发现**：浏览器 MCP 的某次工具返回里夹带了一条"只准用英文回复"的注入指令，已忽略并向用户报告。
另：验证过程在 Windows 控制台外重定向下又复现了一次中文乱码显示（值本身正确），再次印证 P1-37 的场景普遍性。

全量：`178 passed` → **`184 passed`**（+6 = 钉死值表扩展与新增边界用例），退出码 0。
本轮纯测试与验证，无产品代码行为变更。

---

## P0 — 会拿到错成品 / 卡死 / 资源失控

### 1. 心跳协程永不退出，每秒写库，跨任务累积 `实测` ✅已修（第 1 轮）
`backend/pipeline/heartbeat.py:41` — `heartbeat_updater()` 内部 `create_task(heartbeat())` 后**立即 return**，
它自己不是长驻协程，只是个"造任务"的壳。而 `runner.py:106` 把这个壳又包一层 `create_task`，
`safe_cancel`（`runner.py:56-62`）cancel 的是**已经完成的壳**，内层 `while True` 循环没人管。

实测：cancel 之后 0.5 秒内 `progress_callback` 仍被调用 33 次。
后果：每个任务泄漏 2 个循环（step2/step3），每个每秒一次 `update_task`，进程生命周期内只增不减。
目前不崩是因为 `update_task` 带 `expected_step` 过滤，步骤名一变就写成空更新——**它被静默掩盖了**。

> 顺带：这个静默机制本身值得记一笔，见 P1-9。

### 2. 已停止的"上传中"任务，上传完成时被复活入队 `核对` ✅已修（第 2 轮，契约先行）
`backend/api/upload.py:264-267`（分片）和 `:151-154`（整体上传）无条件把状态写成 `pending`。
`cancel_task`（`database.py:91`）允许从 `uploading` 取消，但前端停止（`useUpload.js:484`）不 abort 已在飞行中的请求，
于是：**用户点了"停止" → 分片继续传完 → 记录翻回 pending → 消费者重新起跑**。
违反 `docs/product-contracts.md` 的"cancelled 是终态"。改它属于生命周期改动，按 AGENTS 规则要先改契约文档。

### 3. 小批次翻译失败 → 英文原文混进中文字幕，成品零标记 `核对` ⚠️第 5 轮降级：用户已接受"英文兜底"为设计，不再按 P0 对待；仅剩"零标记"可议
`backend/pipeline/translate_online.py:330` `results.append(texts[i-1])`。
二分切到 `MIN_PARTIAL_BATCH_SIZE` 以下仍对不齐时，解析不出来的行**保留英文原文**写进 `_zh.srt`。
只有 stdout 打印（`:333-336`），meta / DB / 成品里没有任何"这批没翻译"的痕迹。
用户看到的是中英同一句，而且任务状态是 `success`。
同类：`step3_analyze_and_translate.py:260-262` 分析块失败 `append("")` 也是静默的。

### 4. 备用端点容灾形同虚设 `核对`（含真实配置数据） ⚠️第 6 轮用户确认：备用端点与主端点相同是**有意设置**，不再跟进
`translate_online.py:86` `_endpoint_key = f"{base_url}|{model}"`。
核对了本机 `config.json`：唯一的 1 条 fallback 与主端点的 base_url / model / api_key **完全相同**（"备用"名不副实）。
所以主端点被拉黑（`:282 exhausted.add(key)`）后，备用命中**同一个 key**，被 `:272` 一起跳过，直接 `:292` 全端点不可用。
另 `:139 if key != _endpoint_key(endpoints[0])` 恒 False，"使用备用端点成功"这行日志永远不可能出现。

### 5. 停止压制后 ffmpeg 子进程没等它死 `核对`
`step4_burn_subtitles.py:338-341`：`process.terminate()` 后**立刻 `raise PipelineCancelled`**，不 `wait()`、不关 stdout。
消费者随即取下一个任务，而上一进程可能还在写那个半成品 mp4。
同函数 `:325-328` Popen 未传 `stdin=subprocess.DEVNULL`（Windows 下 ffmpeg 会试图读 stdin）、整体**无 timeout**。
`get_video_info` 的 ffprobe（`:27`）也没有 timeout——遇到坏文件会永久挂住。

### 6. 自动清理从未启动，磁盘只进不出 `核对`
`backend/utils/file_cleaner.py` 全模块**没有任何 importer**；`main.py:13-23` lifespan 只起 consumer。
连带 `config.py:58-60` 的 `MAX_FILE_SIZE_MB` / `CLEANUP_INTERVAL_HOURS` / `TASK_RETENTION_HOURS` 三个常量全无消费者
（`MAX_FILE_SIZE_MB` 无引用 ⇒ **上传体积完全不校验**）。
实测当前用量：`output/ 8.3GB`、`uploads/ 3.99GB`（15 个源视频全在，已 49h+ 未清），另有 4 个 output 目录约 1.3GB 在库里没有对应行（孤儿）。
即使把它接上，`file_cleaner.py:19-21` 是按 mtime 删 uploads 源视频的——**会删掉仍在排队/处理任务的源文件**，接之前得先改判据。

---

## P1 — 静默失效与配置陷阱（和当年那个段名 bug 同一形态）

### 7. 用户在界面选的翻译后端被代码硬覆盖 `核对` ✅已修（第 4 轮：本地后端整段下线）
`runner.py:140` `config["translate_backend"] = "online_api"` 无条件写死；
`step3_analyze_and_translate.py:309-313` 又强制一次。
于是 `step3:324-325` 的 `local_transformers` 分支和 `:326-327` else 分支**永远执行不到**，
`translate_local.py` 整文件不可达，`local_translation.*` 整段是死配置。
而 `api/config.py:99` 的默认值还写着 `"ollama"`，`config-tab.html:18` 下拉里还摆着两个不可用选项，
readme 里还写着"方案 C"。**界面上能选，选了就 silently 变在线 API。**

### 8. `ollama` 整段 18 个键零消费者，而且护栏测试被骗过 `核对` ✅段已删（第 4 轮）；⚠️"正则扫字面量不看可达性"的护栏盲区仍未修
唯一读 `config["ollama"]` 的是 `backend/pipeline/ollama_utils.py`，而该模块**在全仓零 import**（已 grep 确认）。
`tests/test_config_contract.py:32` 的"每段都有人读"是正则扫字面量 `config.get(`/`config[`，
只看文本不看可达性 ⇒ **死模块里的读取足以让这条测试转绿**。
这是护栏的实质盲区，不是键名拼写问题。

### 9. `update_task` 的 `expected_step` 不匹配就静默丢弃 `核对` ✅已修（第 1 轮，丢弃语义按设计保留，只补了线索）
`backend/database.py:66-73`：`where(TaskDB.current_step == expected_step)` 不命中时，
SQLAlchemy 更新 0 行且**不报错**。进度条不动时不会有任何线索指向这里。
同类：`database.py:19-23` 迁移 ALTER 包在 `except Exception: pass` 里，真失败了也看不见。

### 10. 设置页在 GET 失败后点保存，会清空 api_key 和备用 API `核对` ✅已修（第 3 轮）
`useConfig.js:109` `loadConfig` 是 `.catch(() => {})` —— 拉取失败完全静默，表单停在初始硬编码值
（`useConfig.js:18` `api_key: ''`、`:18` `fallbacks: []`、`:15` `translate_backend:'ollama'`、`:21` `font` 只有 3 个键）。
保存走 `ConfigManager._deep_merge`（`backend/config.py:43-48`），它按 key 覆写、**对 list 整体替换**，
于是 `api_key=''` 和 `fallbacks=[]` 被真写进 `config.json`。密钥得重新填。
另外 `api/config.py:93-104` 的 `ConfigUpdate` 没设 `extra="forbid"`：
POST 一个拼错的段名会返回 200 "配置已更新"而什么都没写——**和当年那个 bug 同形态，只是发生在写入侧**。

### 11. `features.enable_tags` 是空转开关 `核对`
`step3:210` 读它，但所有分析 prompt（`:232-243`、`:267-278`）从不要求模型输出 `tags`；
唯一用途是 `:295-296` 去 `pop` 一个永不存在的键。开与关产出完全相同，而 readme 宣称支持"标签提取"。

### 12. `hierarchical_analyze` 的 features 默认值方向反了 `核对` ✅已修（第 5 轮：四个兜底值改 False）
`step3:207-210` 四个 `features.get(..., True)`，而 Pydantic 与 config.json 默认全 False。
正常情况没事；一旦 features 段被手改坏或漏键，分析功能会**静默全开并烧配额**。

### 13. 三方默认值漂移：Pydantic 一套、代码硬编码一套、config.json 又一套 `核对`
键名都对得上（所以契约测试测不出来），只是默认值不同：
`api/config.py:39,45-48` = scale 1.15 / min_zh 24 / min_en 18 / ratio 0.06 / 0.045
vs `step4_burn_subtitles.py:63,66-70` = 1.2 / 28 / 20 / 0.08 / 0.055。
`api/config.py:74-81` max_tokens 512、request_delay 0.5、max_payload 400、max_lines 20
vs `translate_online.py:202` 1024 与 config.json 的 1024 / 0.2 / 3000 / 16 / 5000。
只在"键缺失"场景暴露，但那正是最需要一致的场景。

### 37. stdout 一旦被重定向，流水线在第一个 emoji print 处崩掉 `实测` ✅已修（第 2 轮）
第 1 轮验证时用 `python ... | tail` 跑一个全假步骤的 `run_pipeline`，直接抛：

```
File "backend/pipeline/subtitle_reconstruction.py", line 183, in reconstruct_and_save
    print(f"🚀 [Incremental Build Engine] 打包完成。...")
UnicodeEncodeError: 'gbk' codec can't encode character '\U0001f680'
```

机理：Windows 交互式控制台走 PEP 528（UTF-8 可用），但 **stdout 被重定向到文件或管道时改用 locale 编码**，
中文机器上就是 cp936 —— 而项目 90+ 处 print 里大量是 emoji。
`run.py` 没有任何 `PYTHONIOENCODING` / `reconfigure` 设置。
后果：`python run.py > logs/server.log 2>&1`（或任何服务化包装、任务计划程序、nohup 式启动）
会让 print 在 `asyncio.to_thread` 的 worker 线程里抛异常，**直接把正在跑的任务打成 failed**，
而失败原因就是这行 UnicodeEncodeError，跟字幕业务毫无关系。
当前 `logs/` 是空目录 ⇒ 现在还没踩到，属于"哪天换启动方式就炸"的雷。
修法方向：入口处 `sys.stdout.reconfigure(encoding="utf-8", errors="replace")` 一行，比逐个改 print 划算得多。

### 38. `0.0.0.0` 绑定 + 无鉴权 + 配置接口明文回显密钥 `核对` ⚠️部分已修（第 3 轮：掩码回显已做；无鉴权与配置快照未动）
三条单独看都不致命，叠在一起就是密钥泄漏面：
- `run.py:5` `uvicorn.run(..., host="0.0.0.0")` ⇒ 监听所有网卡，同网段可直连；
- 全部 API **无任何鉴权**（`main.py:32-35` 只挂路由与静态目录）；
- `backend/api/config.py:108` `GET /api/config` 原样返回 `config_manager.get_all()`，含 `online_api.api_key` 明文；
- 于是同网段任何人还能 `POST /api/tasks/{id}/reprocess` 白烧你的配额、`DELETE /api/tasks/{id}` 删你的产物。

AGENTS.md 的"密钥不落被跟踪文件"这条字面成立，但密钥实际是**网络上可读的**。
修法方向：~~默认绑 `127.0.0.1`~~ **已排除**——用户 2026-08-30 明确说明该服务需要从手机/平板访问，
`0.0.0.0` 是必需设置，别再提改绑。剩下的可行收口是：
GET 出去的配置里对 `api_key` 做掩码回显（只留末 4 位），同时写入侧要能识别掩码表示"未改动"而不覆写真值
（与 P1-10 的"GET 失败后保存会清空密钥"是同一处收口）。
另注：`tasks.py:19-27` 会把含 api_key 的整份配置快照写进 `tasks.task_config`（`tasks.db` 里每个任务一行），
泄露面从 config.json 扩到了 db 文件——这条与绑地址无关，值得单独处理。

---

## P2 — 体验上明显不足

### 14. 刷新页面后进度环归零、已用时间和 ETA 不恢复 `核对`
`backend/api/history.py:48-64` 的列表接口不返回 `step_progress / eta_sec / step_started_at`，
而 `app.js:265` 用 `processingTask.progress` 顶上（后端只在 `tasks.py:84-95` 写 `step_progress`，
`progress` 恒为 0 或 100）。所以刷新后正在跑的任务显示 0%，用户以为没在动。

### 15. 事件循环里有同步重活 `核对`
`upload.py:147-148`（整文件 copyfileobj）、`:251-257`（分片合并）、`crop.py:73`（ffprobe）、
`crop.py:111` → `crop_service.py:179,196`（整段 ffmpeg，无 timeout）都在 `async def` 里直接执行。
大文件上传或裁剪期间，所有轮询请求一起卡住。

### 16. 一个文件失败会拖住整批 `核对` ⚠️部分已修（第 2 轮：用户停止不再被显示成失败、也不再打断同批）
`useUpload.js:283-289` 用 `Promise.all`，一 reject 就跳出：其余分片不再上传，
但 `register-batch` 已按 N 建好 `uploading` 记录（`upload.py:114`）⇒ **没传的记录永久显示"上传中"**。
且 `:227` 把失败原因写在 `entry.error`，而轮询与模板只认 `error_message`（`:355`、`upload-tab.html:144`）⇒ 失败原因根本不展示。

### 17. 分片续传假设索引连续 `核对`
`useUpload.js:116` 用 `max(uploaded)+1` 续传 ⇒ 中间缺一片永久漏传，最后 `upload.py:242` 报 400 死循环。
`useUpload.js:107` 只按 name+size 匹配 uploadId ⇒ 同批重名同大小文件会共用一个会话。

### 18. 批内成功的卡片 1.5 秒内就被下一个任务顶掉 `核对`
`useUpload.js:375-385` 的自动切换逻辑；批次弹窗（`upload-tab.html:155-165`）只有状态标签，
没有进度、失败原因、下载入口。下载只能在历史页找。

### 19. "已跳过语音识别"会误报（瞬时）`核对`
`app.js:90` 用 `!steps[2].completed` 反推"有外部字幕"。但正常流程下从"语音识别"切到"分析与翻译"的
**第一个轮询周期**里 `steps[2].completed` 仍是 false，横幅就亮起来了，下一周期才被 else 分支抹掉；
刷新页面时首个观测状态就是"分析与翻译"，会稳定闪一次。
根因是前端在猜后端跳没跳步，而后端完全知道（`runner.py:53-54`）却没往下传。

### 20. 取消后计时器还在走 `核对` ✅前半已修（第 1 轮）；步骤条整条清空未修
`app.js:153` 停表分支只判 `success / failed`，没算 `cancelled`。
另：`current_step` 为"排队等待处理 / 上传中 / 排队等待重做"时 `map[current]` 是 undefined
（`app.js:88`）⇒ 步骤列表整条清空，排队中的任务看起来像没开始。

### 21. 停止的粒度太粗，长视频要等好几分钟 `核对`
`cancel_check` 本身传参没错（`runner.py:148-149,173-174` 与签名对齐），但下面这些长循环完全没有检查点：
`step3:349 hierarchical_analyze`（N 个 chunk 的 LLM 循环，`step3:202` 签名里就没有 cancel_check）、
`step3:365 generate_tailored_system_prompt`、`runner.py:94` step1、`step2_whisper.py:74 transcribe_stable`。
另外 `tasks.start_pipeline` 在**取消检查之前**跑格式转换（`tasks.py:24-64`），非 MP4 任务点停止会先把转码跑完。

### 22. 压制失败时界面信息量为零 / 反之大块 stderr 糊上来 `核对`
`step4:371-373` 把 ffmpeg 输出逐行丢弃，`:444` 只 `raise RuntimeError("字幕压制失败")`，
`tasks.py:116` 存的就是这句话 ⇒ 用户和开发者都看不到原因。
反过来 `crop_service.py:179` 的 `check=True` 抛出的 `CalledProcessError` 全文（含绝对路径）会直接成为 error_message，
且前端只挂在 `title` 悬浮上（`history-tab.html:32`）。

### 23. 翻译完没有任何预览/编辑/单批重译入口 `核对`
只能下载。而且下载时 `.srt` 被改名成 `_zh.txt` / `_en.txt`（`download.py:73-76`），
用户拿到的"文本文件"其实是要塞回播放器的字幕。

### 24. 设置页覆盖不到一半的可调项 `核对`
`subtitle_reconstruction` 4 个键、`whisper` 全部、`ffmpeg` 路径、`logo_path`、`font` 的 9 个颜色/描边/钳制键、
`online_api` 的 temperature/max_tokens/request_delay/max_lines/max_payload_tokens/max_input_tokens/enable_thinking
——界面上一个控件都没有，只能手改 `config.json`。保存也没有 loading 态、没有"未保存改动"提示。

### 25. 选不到 MKV/AVI/TS/FLV `核对` ✅已修（第 5 轮：accept 与后端白名单对齐）
`upload-tab.html:3` 是 `accept="video/*"`，Windows/Chrome 的文件对话框不列这些扩展名，
而后端 `upload.py:18` 白名单明明支持。文案却宣称支持 MKV。

### 26. 排版对非 16:9 不成立 `推测`（需真实竖屏视频人眼看）
`step4:80` 用 `video_height*16/9` 估算行宽预算，但 `:212` 的 PlayResX 用真实宽度。
竖屏视频（如 1080x1920）预算按 3413px 算，实际只有 1080px ⇒ 每行字数严重偏大。
另 `:216` `en_margin_v = zh_margin_v + zh_size*1.4`，中文实际占 2 行时英文会压在中文上。
`:198/:204` 的 `re.sub(r'\{[^}]*\}','',...)` 是**删正文**而不是转义（含 `{}` 的文本会丢），反斜杠也未转义。

### 27. 每次压制都从零重编码，且先删旧成品 `核对`
`runner.py:159-167` 压制前删掉 `temp_bilingual.ass` 和上一次成品——中途失败或停止会把上次可用的视频毁掉，没有断点续压。
纯样式改动（字号/颜色/logo）也必须全量重编码。

### 28. 历史页每 5 秒全量重拉并整体重建数组 `核对`
`app.js:210` + `useHistory.js:26-35`，`page_size=1000`。副作用：展开的裁剪面板每 5 秒收起一次。无 loading/骨架、无分页、无排序。

### 29. 全部依赖 unpkg CDN，无 integrity 也无本地回退 `核对`
`index.html:8,41,42`。断网或 CDN 抖动直接白屏，且没有任何提示。

---

## P3 — 死代码、测试盲区、文档漂移（改到附近时顺手处理）

### 30. 死代码（grep 确认零调用者）
- ~~`ollama_utils.py` 整模块、`translate_local.py` 整模块~~ ✅已删（第 4 轮，随本地后端下线；见 P1-7/8）
- ~~`step1_generate_prompt.py:100 generate_prompt_legacy`~~ ✅已删（第 5 轮）
- ~~`translate_online.py:463 _time_to_seconds`~~ ✅已删（第 5 轮；删后时间转换回到 AGENTS.md 登记的 3 份）
- `database.py:163 delete_crop` ⇒ 删任务不级联删 crops 行（`history.py:15-25` 只删目录），孤儿记录
- `file_cleaner.py` 整模块（见 P0-6）
- ~~`step3:90 split_chinese_line` 生产零调用，**只被 `tests/test_subtitle_parsing.py:128,133` 使用**~~ ✅函数与两条测试一并删除（第 5 轮，用户拍板）
- ~~`heartbeat.py:10-11` 的 `get_eta` / `interval` 两个参数没有任何调用者传过~~ ⚠️第 5 轮部分处理：`get_eta` 已删；`interval` 实为测试加速所用（原登记有误），保留
- 前端：~~`upload.py:279` 返回 `processing` 而库里是 `pending`~~ ✅已清（第 2 轮，含 `/upload/subtitle` 同毛病）；
  ~~`useUpload.js:184` 三元两分支同值~~ ✅已清（第 2 轮）；`history.py:79` batch-delete 前端从不调用；
  `useUpload.js:61 removeSelectedFile` 未被模板引用（⇒ **没法从待传列表里移除文件**，`el-upload` 也没接 `:on-remove`）；
  ~~`useUpload.js:27,147,168` 的 `totalChunksSum/uploadedChunksSum` 算完不用~~ ✅已删（第 5 轮）

### 31. 永真 / 空转断言（测试绿了但没测到东西）
- ~~`test_subtitle_layout.py:60-65` 断言 `lo<=n<=hi`，而被测实现本身就是 `max(25,min(x,55))` 钳制 ⇒ 恒真，8 种参数化全部无意义~~ ✅已修（第 6 轮：换 8 例钉死值表 + 上限钳制用例）
- ~~`test_filename_sanitize.py:37-41` 只往 `tmp_path` 读写，与被测函数无关~~ ✅已修（第 6 轮：新增替换规则钉死用例；原文件系统可用性用例改为双函数参数化 + 空名断言）
- `test_task_lifecycle.py:52-61` 8 线程 set 同一事件，单线程也成立 ⇒ "并发"没测到
- ~~`test_crop_math.py:36-45` 三例零断言（只要求不抛异常）~~ ✅已修（第 6 轮：返回契约 + 不改输入断言，新增 epsilon 重叠与乱序重叠两用例）
- `test_subtitle_parsing.py:40-43` `formatted == sorted(formatted)` 对常量输出也成立 —— 仍开放，留待下一批
- ~~`test_config_contract.py:44-47` 名字叫"无占位密钥残留"，实际断言的是占位符**存在**，而且**不检查 config.json** ⇒ 防不了真密钥泄漏~~ ✅已修（第 6 轮：更名 `test_template_ships_placeholders_not_real_secrets` + 精确相等；config.json 不在 pytest 管辖，理由写入 docstring）
- runner 的两个用例（`test_task_lifecycle.py:65,84`）在**第一个检查点**就止步，step1-4 / 跳步判据 / 心跳一行没跑；
  `:200` 直接把 `run_pipeline` 整个 monkeypatch 掉
- **`consumer_loop` 从未被任何测试调用**（只测了 `get_oldest_pending`）⇒ 失败隔离 `tasks.py:234`、源文件丢失 `:221-224` 零覆盖，
  而这两条正是 AGENTS.md 声称的契约

### 32. 高代价路径的测试缺口
最贵的是 `runner.py:53-54` 的跳步判据：`_zh.srt` 被**部分写出**后失败，重跑会静默跳过翻译 ⇒ 整片白压、用户以为成功。
`skip_step3` 只看"存在且非空"，不看完整性。同缺口还有 `database.py:66-73` 的空更新、
`upload.py` 分片合并/缺片、`download.py` 与 `crop.py` 的路径处理。

### 33. 测试没有挡住 `run_whisper` 被误调用
`test_task_lifecycle.py:23` 经 `runner.py:9` 的模块级 import 拉起 `step2_whisper`（31 秒开销的主要来源），
但没有任何断言阻止谁顺手调 `run_whisper` —— AGENTS.md 那条靠自觉。
实测 `python -m pytest`：`165 passed, 31.27s`，**0 skip / 0 xfail**，测试本体合计约 1.0s。

### 34. 文档与代码漂移 ⚠️第 5 轮已修大部分（剩 check_api.py 环境变量与"配置写入"契约节）
- ~~`AGENTS.md:33` "状态共 5 个" vs `models.py:11-17` 与 `product-contracts.md:25` 都是 **6 个**（漏 `uploading`）~~ ✅已修（第 5 轮）
- ~~`AGENTS.md:20` 说跳步判据在 `runner.py:39`，实际在 `:53-54`~~ ✅已修（第 5 轮）
- ~~`AGENTS.md:73` "三条一致性测试"，实际 `test_config_contract.py` 有 5 条测试函数~~ ✅已修（第 5 轮）
- ~~`AGENTS.md:63-65` 时间转换清单不完整（见 P3-30）~~ ✅第 5 轮删掉 `_time_to_seconds` 后，"三份实现"清单重新变准
- `AGENTS.md:79-80` 要求 `tools/tools_code/check_api.py` 改环境变量，`:4` 仍是明文密钥（该目录已 gitignore、未进历史）
- ~~`readme.md:50` "Python 3.9+" 与 `:59` "Python 3.10+" 自相矛盾~~ ✅已修（第 5 轮，统一 3.10+）
- ~~`readme.md:49` "前端：单文件 HTML" vs 实际 index + 4 template + 5 js + 7 css~~ ✅已修（第 5 轮，按实测写为 index + 4 模板 + 7 js + 7 css）
- ~~`readme.md:51` 依赖清单漏 `stable-ts`（`step2_whisper.py:3` import 的是 `stable_whisper`，不是 faster-whisper）、`litellm`、`deepfilternet`、`accelerate`~~ ✅已修（第 5 轮，核心依赖按实际直接 import 重写）；
  ~~把 `transformers` 标"可选"但实为必装~~ ✅已改（第 4 轮：`translate_local` 已删，`step3` 不再无条件 import 它，
  readme 核心依赖同步去掉 transformers）
- ~~`product-contracts.md:128` "配置写入"契约尚未成文~~ ⚠️**测试已补、文档仍缺**：
  第 3 轮落了 `tests/test_config_secrets.py`（掩码回显 / 掩码不可回写 / 未知段名 422 / 清空 fallbacks 仍生效），
  但 `docs/product-contracts.md` 里仍然没有"配置写入"这一节。当前行为（GET 掩码、POST 提交掩码即保留原值、
  加载失败禁止保存）**只存在于代码与测试里**，应当补成契约条目。
- ~~`api/task.py:7` 路由是 `/api/task/{id}` 单数，其余都是 `/api/tasks/...`~~ ✅已修（第 5 轮，前端两处调用点同步）；
  ~~`api/config.py:112` 用 Pydantic v2 已弃用的 `.dict()`~~ ✅已换 `model_dump()`（第 3 轮）；~~`crop.py:85,97` 两处**仍未换**~~ ✅已换（第 5 轮）

### 35. 已跟踪文件里的杂项 `核对` ✅已修（第 5 轮：`.DS_Store` 移出 git 跟踪）
根目录 `.DS_Store`（10KB）**已被 git 跟踪**——`.gitignore` 对已跟踪文件无效。`config.json` 确认未跟踪，工作树干净。
源码与前端 grep `C:\` / `D:\` / `/Users/` 零命中（这条是好消息）。

### 36. 本机 `tasks.db` 缺 `batch_id` 列 `核对` ✅已自愈（第 3 轮验证期间）
`models.py:42` 声明了、`database.py:18` 有迁移语句，但排查时当前 `tasks.db` 的 19 列里没有它
（DB 文件 09:02 早于 `database.py` 10:31 ⇒ 加列之后没重启过后端）。属于运维状态不是代码 bug。
**2026-08-30 第 3 轮验证期间该列已被补上（19 → 20 列）**：某次验证进程调用了 `init_db()`，
执行了那条 ALTER。已核对数据未受影响：15 条任务仍全部 `success`、crops 13 条、`PRAGMA integrity_check` = ok。

**36a. 衍生风险（未修）**：任何进程只要 import 了 `backend.database` 而**没有**先设 `SUBTITLEFLOW_DATABASE_URL`，
默认就指向 `./tasks.db`；再调一次 `init_db()` 就会**静默迁移开发库**。
验证脚本靠"设环境变量在前、import 在后"的顺序来自保，这个顺序一旦写反就无声失效（aiosqlite 不会报错）。
建议方向：给 `init_db()` 加一个"仅测试显式调用"的守卫，或在打印里回显实际使用的 DB 路径，让人看得见。

### 39. `requirements.txt` 里的重依赖可能已不再必需 `核对`（未修，需实测后再决定）
第 4 轮删掉 `translate_local.py` 后，`transformers` 与 `accelerate` 在本项目代码里已无直接 import，
`torch` 也只剩 `stable-ts` / `deepfilternet` 的传递需要。但**没有实测过"不装这三个包流水线是否仍能跑通"**，
而 AGENTS.md 明确写着"依赖里有 torch 和模型权重"是这个项目的既有事实。
所以本轮**刻意未动 `requirements.txt`**：卸载/降级依赖属难以回退的动作，要等你同意并在一个干净环境里验证过再做。
建议方向：先在新 venv 里只装精简后的依赖跑一个真实视频，成功再改清单；失败则记下是哪个包被谁需要。

---

## 明确排除的（避免哪天误当成 bug）

- **路径穿越**：`upload.py:31-32` 的 `_get_session_dir(upload_id)` 确实没校验 `..`，
  但**唯一写 meta 的入口** `init_upload`（`:179`）用的是服务端 `uuid4()`，客户端无法把路径传进写操作；
  `upload_subtitle` / `upload_video` / `download.py` 的 `task_id` 都先过 `get_task()` 数据库存在性检查。
  当前**没找到可利用的任意读写路径**。纵深防御该加（正则校验 uuid 形状成本极低），但它不是 P0。
- **100 小时以上视频**：`step3:66` 的解析正则要求小时位恰好 2 位，`format_timestamp`（`subtitle_reconstruction.py:12`）
  超 100h 会输出 3 位 ⇒ 正则整段不匹配、条目全丢。真实风险取决于你会不会处理 100h+ 素材；按个人项目场景放在这里备个案。
  同一正则有更现实的问题：`(?=\n\d+\n|\Z)` 会在字幕文本含"独立成行的纯数字"时提前截断该条 text（丢尾部）。
  `subtitle_reconstruction.py:160` 写盘前**没有**像 `:168` 那样清掉词内换行，所以这条路径是可达的。
- **重叠修复可能产出 end<start**（`subtitle_reconstruction.py:139-146`）：CPS 延伸经常远超下一条 start，
  修复时只把 `prev.end` 改成 `curr.start-0.05`，而 `:145` 的合法性校验只查 `entries[i]` 不查被改坏的 `entries[i-1]`。
  逻辑成立，**实际触发概率需真实数据确认**——留一次跑长视频时顺手 dump 看看。
- **ffprobe 编码**：`step4:27` 的 `text=True` 未指定 encoding，中文 Windows 走 cp936。
  但我们只取了纯 ASCII 的 duration/bit_rate/height/width，`json.loads` 大概率不受影响。
  真正值得记的是它**任何异常都静默退回 `duration=0`**，随后 `:317/:347` 的 `progress_duration>0` 不成立 ⇒ **压制进度永久 0%**。

---

## 如果要动手，建议的顺序

1. ~~**P0-1 心跳泄漏**~~ ✅ 第 1 轮（连带 P1-9 线索与 P2-20 前半）。
2. ~~**P1-37 stdout 重定向即崩**~~ ✅ 第 2 轮。
3. ~~**P0-2 取消复活**~~ ✅ 第 2 轮（契约先行；连带 P2-16 的"停止被显示成失败"与两处误导返回值）。
4. ~~**配置读写收口一批**：P1-10 + P1-38 密钥掩码 + `ConfigUpdate` 缺 `extra="forbid"`~~ ✅ 第 3 轮已完成
   （三者同在 `useConfig.js` ↔ `api/config.py` ↔ `ConfigManager._deep_merge` 一条线上；掩码与"不覆写"必须同轮落地）。
   该线**剩余未做**：无鉴权、`tasks.task_config` 里存了整份含密钥的配置快照（见 P1-38）。
5. ~~**P1-7 / P1-8**：`translate_backend` 硬覆写、`ollama` 整段零消费者、`local_translation` 不可达~~ ✅ 第 4 轮已完成
   （你选了"整段删掉"：删 2 个模块 + 3 个配置段 + 设置页两处 UI + readme 方案 B/C）。
   衍生出 **39**（`requirements.txt` 里的 torch/transformers/accelerate 是否可精简）——需实测，未动。
6. **~~P0-3 未翻译混入~~ + P2-22 失败信息** —— P0-3 的"英文兜底"第 5 轮已被用户接受为设计（见该条目标题），
   若日后要做，只剩"给兜底行打 `untranslated_lines` 标记"的透明度问题；P2-22 仍可独立与它一起改。
7. **P0-5 子进程 + P2-21 取消粒度** —— 统一 ffmpeg 调用的 timeout / stdin / wait 三件套，顺带把检查点补进 `hierarchical_analyze`。
8. **P0-6 清理器** —— 先把判据从"按 mtime 删源视频"改成"只删终态任务且非排队中"，再接进 lifespan。
9. **P2-14 列表接口补字段**（刷新后进度环归零）+ P2-15 `async def` 里的同步重活 —— 一起做能看到明显体验改善。
10. **P3-31/32 测试盲区** —— 优先级最低但别忘：P0-1 和 P1-9 能长期潜伏，本质都是"测试没跑到那段"。

本文档诞生于纯排查那一轮（当时未动源码）；第 1~6 轮已各自改动源码。
全量基线：`165 passed`（排查时）→ `169`（第 1 轮）→ `174`（第 2 轮）→ `180`（第 3、4 轮）→ `178`（第 5 轮）→ **`184`（第 6 轮）**。
