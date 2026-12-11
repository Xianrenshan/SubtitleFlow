# ASR B 路径（Phonon）实施规格

> 交给实现窗口执行的规格书。评审窗口只核对证据，不逐行审代码。
> 分支：`feature/staged-batch`。每完成一个提交点就 commit，便于回滚。

## 0. 背景与决策依据（实测，勿重测）

2026-12-05 在 `d79a426c`（9 分 23 秒，572.4s）上做过影子实验，三份字幕都过同一套断句引擎：

| 引擎 | ASR 墙钟（含加载，不含下载） | RTF | 相对 whisper | 词级一致率 |
|---|---|---|---|---|
| faster-whisper large-v3-turbo int8 | 372.0 s | 1.5× | 1.00× | 基准 |
| phonon-2.5-en | 34.3 s | 16.7× | **10.83×** | 94.2% |
| phonon-2 | 34.4 s | 16.7× | 10.82× | 91.7% |

字幕形态：条目 177 / 177 / 191，最长字符 86 / 87 / 87，无超 7 秒条目，末条覆盖 98.4% / 98.5%，`truncated` 均为 false。
差异双向：Phonon 的数字与单位更规范（`twelve point five billion dollars`），人名偶有硬错（`Toto Wolff` 被听成 `total world`）。

**结论：采用 `phonon-2.5-en` 作为 B 路径；whisper 保留为 A 路径；默认仍为 whisper，切换前行为零变化。**

证据文件：`tools/asr_bench/out/d79a426c-5490-4635-9a02-f99ecf7aa433/report.md`（本地，不入库）。
复现命令：`python -m tools.asr_bench.bench --task d79a426c --recompare --whisper-wall 372`。

## 1. 范围

**做**：配置段、引擎调度、Phonon 适配器、单元测试、依赖与文档、（可选）配置页下拉。

**不做**：删除或改写 whisper；改 `step3` / `step4`；改断句引擎；把进度做成真实百分比；B 路径复用 deepfilternet 降噪；支持多语言。

## 2. 配置契约

`config.example.json` 新增（放在 `whisper` 段之后）：

```json
"asr": {
  "engine": "whisper",
  "phonon_model": "phonon-2.5-en",
  "phonon_threads": 0,
  "hotword_limit": 25
}
```

`backend/api/config.py` 新增 Pydantic 模型并挂到 `ConfigUpdate`：

```python
class AsrConfig(BaseModel):
    engine: Literal["whisper", "phonon"] = "whisper"
    phonon_model: str = "phonon-2.5-en"
    phonon_threads: int = 0        # 0 = 交给 fermion 自己挑线程数
    hotword_limit: int = 25        # Phonon-2 系列上限 25
```

硬性要求：

- `engine` 默认 `"whisper"`，**不切就与现状完全一致**。
- 后端读取点只能是 `config.get("asr", {})`；运行时若读到未知值（手工改了 config.json），打印警告并回退 whisper，**不要静默**。
- 同步 `config.example.json` 后，`tests/test_config_contract.py` 五条必须全绿，不许放宽。

## 3. 模块与接口

### 3.1 新增 `backend/pipeline/asr_phonon.py`

```python
def run_phonon(video_path: Path, config: dict, prompt_text: str = "",
               output_dir: Path | None = None, progress_callback=None,
               progress_dict=None):
    """返回与 run_whisper 同形状的结果：result.segments[i].words[j].word/.start/.end"""
```

实现要求：

1. `output_dir` 缺省 `video_path.parent / "output"`，并 `mkdir(parents=True, exist_ok=True)`。
2. 用 `config["ffmpeg"]["executable"]` 抽音轨到 `output_dir / f"temp_{base}_phonon16k.wav"`：
   `-vn -acodec pcm_s16le -ar 16000 -ac 1`。`finally` 删除该临时文件。
3. 热词：把 `prompt_text` 按逗号拆开，去引号、去空白、大小写不敏感去重、丢弃长度 <2 的词，截断到 `hotword_limit`。
4. 找可执行文件：`shutil.which("fermion")`，找不到再试 `Path(sys.executable).parent/"Scripts"/"fermion.exe"` 与 `.../"bin"/"fermion"`。都没有则抛 `RuntimeError`，文案含安装命令 `pip install -r requirements.txt`。
5. 命令：`[fermion, "transcribe", model, wav, "--json"]`，有热词追加 `--hotwords <逗号串>`，`phonon_threads > 0` 时追加 `--threads N`。
6. 子进程 env 注入 `HF_ENDPOINT`（`setdefault`，默认 `https://hf-mirror.com`），否则国内首次下载必失败。
7. stdout 解析为 JSON（容错：取首个 `{` 到最后一个 `}`）。`returncode != 0` 抛 `RuntimeError`，附 stderr 末尾 800 字符。
8. 转结果：`words[]` → `SimpleNamespace(word=text, start, end)`，空文本丢弃；全部词放进**一个**合成 segment（断句引擎会自己扁平化）。
9. `payload["truncated"] is True` 时打印显式告警，禁止静默。
10. 进度：开始把 `progress_dict["percent"]` 置 0 并调用一次 `progress_callback(2, None)`；转写期间按「音频时长 ÷ 实测速度（`PHONON_RTF`）」每 1 秒估算一次百分比并封顶 90%，结束时置 100。fermion 不提供真实进度，日志与文档都要标明这是估算值，且不允许停在 99%。
11. 模块内**不得 `import fermion`**（只用 CLI），保证导入轻量、测试环境无需装包。

### 3.2 新增 `backend/pipeline/asr.py`（调度器）

```python
def run_asr(video_path, config, prompt_text="", output_dir=None,
            progress_callback=None, progress_dict=None):
    engine = (config.get("asr") or {}).get("engine", "whisper")
    if engine == "phonon":
        from backend.pipeline.asr_phonon import run_phonon   # 懒 import
        return run_phonon(...)
    if engine != "whisper":
        print(f"[asr] ⚠️ 未知引擎 {engine!r}，回退 faster-whisper")
    from backend.pipeline.step2_whisper import run_whisper   # 懒 import
    return run_whisper(...)
```

### 3.3 `backend/pipeline/runner.py`

只改 Step 2 调用点：`step2_whisper.run_whisper(...)` → `asr.run_asr(...)`，参数与返回值形状不变。取消检查点、`stop_after` 语义、跳步逻辑都不动。

### 3.4 `tools/asr_bench` 去重

把 JSON→result 的转换函数迁到 `asr_phonon.py`（如 `words_to_result(items)`），`tools/asr_bench/metrics.py` 改为 import 它，删除重复实现，并同步更新 `tests/test_asr_bench_metrics.py`。**同一逻辑只允许存在一份。**

## 4. 测试（禁止真实模型、真实子进程、真实 LLM）

新增 `tests/test_asr_engine.py`，全部 monkeypatch：

1. 配置缺 `asr` 段时走 whisper；
2. `engine="phonon"` 时分派到 `run_phonon`；
3. `engine="typo"` 时打印警告并走 whisper（`capsys` 断言）；
4. 热词拆分：去重、去引号、截断到 25；
5. JSON→result：保留标点（`transcript,`）、丢弃空词、`truncated` 透传；
6. `run_phonon` 组命令：monkeypatch `subprocess.run`，断言 argv 含 `--json` / `--hotwords` / `--threads`，env 含 `HF_ENDPOINT`，ffmpeg 参数含 `-ar 16000 -ac 1`；
7. `fermion` 不存在时抛 `RuntimeError` 且文案含安装提示；
8. 临时 wav 在结束（含异常路径）后被删除。

另外必须保持：

- `python -m pytest` 全绿；不许新增 `xfail` / `skip`。
- 测试里不得 import `step2_whisper.run_whisper` 的调用路径，不得联网。

## 5. 依赖与文档

- `requirements.txt` 增加 `fermion-research==0.2.15`。
- `readme.md`：核心依赖补一行；安装说明补「模型首次运行自动下载，国内设置 `HF_ENDPOINT=https://hf-mirror.com`」。
- `AGENTS.md`：流水线表 Step 2 补 B 路径模块名；「Whisper 转录不可打断」改为「ASR 转录不可打断」；验收标准补一条「切换 ASR 引擎必须走派活识别，不能直接重跑」。
- `docs/product-contracts.md` 第 64 行同类措辞同步。
- 明确记录取舍：B 路径不复用 deepfilternet 降噪（用户确认不影响）；进度是按时长估算（封顶 90%），不是真实解码进度。

## 6. 提交拆分（每个提交点前跑一次 pytest）

| # | 内容 | 提交信息建议 |
|---|---|---|
| C1 | 配置契约三处（模板 + Pydantic + 默认值） | `配置：新增 asr 段（engine 默认 whisper）` |
| C2 | `asr.py` + `asr_phonon.py` + runner 接线 + 测试 + bench 去重 | `识别：新增 Phonon B 路径，whisper 保留为 A` |
| C3 | requirements + readme + AGENTS + 产品契约 | `文档：Phonon B 路径安装与行为说明` |
| C4（可选） | 配置页加「语音识别引擎」下拉 + 模型名输入 | `前端：配置页支持切换 ASR 引擎` |

禁止把 `config.json`、`output/`、`uploads/`、`tools/asr_bench/out/`、`tasks.db` 提交进库。

## 7. 证据清单（实现窗口回传，评审只看这些）

1. `git log --oneline -6` 与每个提交的 `git show --stat`。
2. `python -m pytest -q` 的完整尾部（含 passed 数、无 xfail/skip）。
3. 新增/修改文件清单（`git show --name-status`）。
4. 配置三处一致的证据：`config.example.json` 的 `asr` 段、`api/config.py` 的模型、调度器读取行（各 5 行以内片段）。
5. 新增测试名与每个测试断言的一句话说明。
6. `git grep -n "asr" -- backend config.example.json` 的输出（证明读取点唯一）。
7. 若做了真机验收：派活识别日志片段、新旧 srt 的条目数/最长字符/`truncated`、耗时对比。
8. 未完成项清单（例如前端未做）。

## 8. 人工验收（实现窗口完成后由评审执行）

- `engine` 保持默认 `whisper`：对一条已有任务派活「识别」，产出与改动前一致。
- 改成 `phonon`：对 `d79a426c` 派活「识别」（会清英文字幕三件套），产出 srt 的条目数、最长字符、时长约束不超限。
- 跑一次完整流程（翻译 + 压制），确认成品正常。
- 改回 `whisper` 可原样回滚运行行为。

## 9. 回滚

- 运行行为回滚：`asr.engine = "whisper"`。
- 代码回滚：按 C1→C4 逆序 `git revert`，每步独立可回。
