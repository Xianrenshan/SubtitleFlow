from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from typing import Any, Dict, List, Literal, Optional
from backend.config import DEFAULT_X264_PRESET, config_manager, normalize_x264_preset

router = APIRouter()


def _migrate_legacy_thinking(item, label: str):
    """旧字段 enable_thinking 的迁移：False → thinking="off"。

    已废弃但必须保留一版：旧 config.json 与旧前端提交都还带着它，静默丢弃等于让
    "关闭思考"悄悄失效（glm-5.4 这类强制思考模型会立刻变成 400）。
    """
    if item.enable_thinking is None:
        return item
    if item.enable_thinking is False and item.thinking is None:
        print(f"⚠️ [deprecated] {label}.enable_thinking=false 已废弃，本次按 thinking=\"off\" 生效；"
              f"请改用 thinking 字段")
        item.thinking = "off"
    else:
        print(f"⚠️ [deprecated] {label}.enable_thinking 已废弃且被忽略（请改用 thinking 字段）")
    return item

class FeaturesConfig(BaseModel):
    enable_asr_prompt: bool = True
    enable_ad_detection: bool = False
    enable_summary: bool = False
    enable_titles: bool = False
    enable_tags: bool = False
    enable_denoise: bool = False  # 声学人声净化前处理开关

class WhisperConfig(BaseModel):
    model_dir: str
    device: str = "cpu"
    compute_type: str = "int8"
    beam_size: int = 5
    language: str = "en"

class AsrConfig(BaseModel):
    engine: Literal["whisper", "phonon"] = "whisper"   # 默认 A 路径，不切就与旧版行为一致
    phonon_model: str = "phonon-2.5-en"
    phonon_threads: int = 0        # 0 = 交给 fermion 自己挑线程数
    hotword_limit: int = 25        # Phonon-2 系列上限 25

class FontConfig(BaseModel):
    zh: str = "Microsoft YaHei"
    en: str = "Arial"
    scale: float = 1.15
    zh_color: str = "#FFE62B"
    en_color: str = "#D0D0D0"
    zh_outline: float = 3.5
    en_outline: float = 2.5
    shadow: float = 2.0
    min_font_size_zh: int = 24
    min_font_size_en: int = 18
    max_font_size_zh_ratio: float = 0.06
    max_font_size_en_ratio: float = 0.045

class FfmpegConfig(BaseModel):
    executable: str
    ffprobe: str
    preset: str = DEFAULT_X264_PRESET   # libx264 编码档位，默认 veryfast

    @field_validator("preset", mode="before")
    @classmethod
    def _check_preset(cls, v):
        # 非法值不报错、回落 veryfast 并打日志：这是调参项，不该让整个配置保存失败
        return normalize_x264_preset(v)

class ApiFallbackItem(BaseModel):
    name: str = "备用API"
    base_url: str = ""
    api_key: str = ""
    provider: str = "openai"
    model: str = ""
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    thinking: Optional[Literal["off", "low"]] = None
    extra_body: Optional[Dict[str, Any]] = None
    enable_thinking: Optional[bool] = None   # 已废弃，保留一版做迁移，见 _migrate_legacy_thinking

    @model_validator(mode="after")
    def _migrate_thinking(self):
        return _migrate_legacy_thinking(self, "online_api.fallbacks[]")


class OnlineApiConfig(BaseModel):
    provider: str = "openai"
    base_url: str = ""
    api_key: str = ""
    model: str = "gpt-3.5-turbo"
    temperature: Optional[float] = 0.3
    max_tokens: int = 2048
    request_delay: float = 0.5
    thinking: Optional[Literal["off", "low"]] = None
    extra_body: Optional[Dict[str, Any]] = None
    enable_thinking: Optional[bool] = None   # 已废弃，保留一版做迁移，见 _migrate_legacy_thinking
    fallbacks: Optional[List[ApiFallbackItem]] = None
    # 批次大小实际由下面两个字段控制（batch_mode/batch_size 是已废弃的旧开关，已从配置与界面移除）
    max_payload_tokens: int = 400
    max_lines: int = 20
    max_input_tokens: int = 1200

    @model_validator(mode="after")
    def _migrate_thinking(self):
        return _migrate_legacy_thinking(self, "online_api")

class SubtitleReconstructionConfig(BaseModel):
    max_clause_chars: int = 84          # 单条字幕最大字符数（约两行）
    max_duration_sec: float = 7.0       # 单条字幕最大持续时间
    min_duration: float = 0.8           # 单条字幕最短显示时间
    target_cps: float = 14.0            # 软目标 CPS，语速快时向后延伸显示时间而非切碎

class IntroConfig(BaseModel):
    enable: bool = False
    video_path: str = ""

class BiliConfig(BaseModel):
    enabled: bool = False
    sessdata: str = ""            # 等同账号密码，任何情况下不得明文下发
    bili_jct: str = ""            # csrf，同上
    default_tid: int = 0          # 默认分区
    default_season_id: int = 0    # 默认合集（0 = 不进合集）
    copyright: int = 2            # 版权声明默认值：1=自制 / 2=转载（发布弹窗可逐条改）
    chunk_size_mb: int = 8        # 分片大小（P1 上传用）
    max_concurrent: int = 1       # 批量发布并发口子；>1 暂不生效（本阶段固定串行）

class ConfigUpdate(BaseModel):
    # 未知情报必须吵出来：曾经出现过前端提交 `subtitle` 而后端只认 `subtitle_reconstruction`，
    # 默认"忽略多余键"让接口返回 200 却什么都没写，整节调参静默失效。
    model_config = ConfigDict(extra="forbid")

    features: Optional[FeaturesConfig] = None
    whisper: Optional[WhisperConfig] = None
    asr: Optional[AsrConfig] = None
    font: Optional[FontConfig] = None
    ffmpeg: Optional[FfmpegConfig] = None
    online_api: Optional[OnlineApiConfig] = None
    subtitle_reconstruction: Optional[SubtitleReconstructionConfig] = None
    logo_path: Optional[str] = None
    intro: Optional[IntroConfig] = None
    bili: Optional[BiliConfig] = None


# 密钥只在服务端落地，绝不下发原文：本服务绑 0.0.0.0 供手机/平板访问，任何同网段访客都能 GET 到配置。
MASK_PREFIX = "****"

# B站 凭证：等同账号密码，与在线 API 密钥同一套掩码规则
_BILI_SECRET_KEYS = ("sessdata", "bili_jct")


def _mask_key(value: str) -> str:
    if not value:
        return ""
    return f"{MASK_PREFIX}{value[-4:]}" if len(value) > 4 else MASK_PREFIX


def _mask_secrets(config: dict) -> dict:
    """就地把配置里的在线 API 密钥换成掩码（只保留末 4 位）。"""
    api = config.get("online_api")
    if isinstance(api, dict):
        if api.get("api_key"):
            api["api_key"] = _mask_key(api["api_key"])
        for fb in api.get("fallbacks") or []:
            if isinstance(fb, dict) and fb.get("api_key"):
                fb["api_key"] = _mask_key(fb["api_key"])
    bili = config.get("bili")
    if isinstance(bili, dict):
        for key in _BILI_SECRET_KEYS:
            if bili.get(key):
                bili[key] = _mask_key(bili[key])
    return config


def _is_masked(value) -> bool:
    return isinstance(value, str) and value.startswith(MASK_PREFIX)


def _restore_masked_keys(changes: dict, current: dict) -> None:
    """提交回来的密钥若仍是掩码（用户没动那一栏），就还原成服务端真值再合并。

    没有这一步，掩码会被当成新密钥写进 config.json，直接毁掉真实密钥。
    """
    changed_api = changes.get("online_api")
    if not isinstance(changed_api, dict):
        return
    current_api = current.get("online_api") or {}

    if _is_masked(changed_api.get("api_key")):
        changed_api["api_key"] = current_api.get("api_key", "")

    changed_fallbacks = changed_api.get("fallbacks")
    if isinstance(changed_fallbacks, list):
        current_fallbacks = current_api.get("fallbacks") or []
        for i, fb in enumerate(changed_fallbacks):
            if not isinstance(fb, dict) or not _is_masked(fb.get("api_key")):
                continue
            match = next(
                (c for c in current_fallbacks
                 if c.get("base_url") == fb.get("base_url") and c.get("model") == fb.get("model")),
                None,
            )
            if match is None:
                raise HTTPException(
                    422, f"备用 API 第 {i + 1} 条是新端点，请填写真实的 api_key（掩码值不可提交）")
            fb["api_key"] = match.get("api_key", "")


def _restore_bili_secrets(changes: dict, current: dict) -> None:
    """B站 凭证的掩码还原：用户没动那一栏时，不能用掩码值覆盖真实 Cookie。

    sessdata / bili_jct 直接决定登录态，写进 "****abcd" 等于把配置毁掉。
    """
    changed = changes.get("bili")
    if not isinstance(changed, dict):
        return
    current_bili = current.get("bili") or {}
    for key in _BILI_SECRET_KEYS:
        if _is_masked(changed.get(key)):
            changed[key] = current_bili.get(key, "")


@router.get("/config")
async def get_config():
    return _mask_secrets(config_manager.get_all())

@router.post("/config")
async def update_config(update: ConfigUpdate):
    changes = update.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "没有提供要更新的配置")
    current = config_manager.get_all()
    _restore_masked_keys(changes, current)
    _restore_bili_secrets(changes, current)
    config_manager.update(changes)
    return {"status": "ok", "message": "配置已更新"}