"""ASR 引擎调度：`config["asr"]` 的读取点只有这里与 asr_phonon（都用 .get，不硬取）。

读取点分散就会出现"改了键名/段名不生效"的静默失效（subtitle 段踩过一次）。
默认 whisper：不切引擎时行为与旧版完全一致。
"""
DEFAULT_ENGINE = "whisper"
SUPPORTED_ENGINES = ("whisper", "phonon")

# 与 config.example.json / backend/api/config.py 的 AsrConfig 默认值保持一致
DEFAULT_PHONON_MODEL = "phonon-2.5-en"
DEFAULT_PHONON_THREADS = 0     # 0 = 交给 fermion 自己挑线程数
DEFAULT_HOTWORD_LIMIT = 25     # Phonon-2 系列上限


def get_engine(config: dict) -> str:
    """取当前 ASR 引擎；未知值必须吵出来再回退，不许静默。"""
    engine = (config.get("asr") or {}).get("engine") or DEFAULT_ENGINE
    if engine in SUPPORTED_ENGINES:
        return engine
    print(f"[asr] ⚠️ 未知 ASR 引擎 {engine!r}，回退 faster-whisper（whisper）")
    return DEFAULT_ENGINE


def run_asr(video_path, config: dict, prompt_text: str = "", output_dir=None,
            progress_callback=None, progress_dict=None):
    """按 config["asr"]["engine"] 分派；参数与返回值形状与 run_whisper 完全一致。"""
    engine = get_engine(config)
    if engine == "phonon":
        # 懒 import：不切引擎时不碰子进程/CLI 相关依赖
        from backend.pipeline.asr_phonon import run_phonon
        return run_phonon(video_path, config, prompt_text, output_dir,
                          progress_callback, progress_dict)

    # 同样是懒 import：step2_whisper 会拉 stable_whisper，测试与不切引擎的部署都不该为它付导入开销
    from backend.pipeline.step2_whisper import run_whisper
    return run_whisper(video_path, config, prompt_text, output_dir,
                       progress_callback, progress_dict)
