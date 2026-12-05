"""ASR 引擎调度：`config["asr"]` 的读取点只有这里，别在其他模块再读一遍。

读取点分散就会出现"改了键名/段名不生效"的静默失效（subtitle 段踩过一次）。
默认 whisper：不切引擎时行为与旧版完全一致。
"""
DEFAULT_ENGINE = "whisper"
SUPPORTED_ENGINES = ("whisper", "phonon")


def get_engine(config: dict) -> str:
    """取当前 ASR 引擎；未知值必须吵出来再回退，不许静默。"""
    engine = (config.get("asr") or {}).get("engine") or DEFAULT_ENGINE
    if engine in SUPPORTED_ENGINES:
        return engine
    print(f"[asr] ⚠️ 未知 ASR 引擎 {engine!r}，回退 faster-whisper（whisper）")
    return DEFAULT_ENGINE
