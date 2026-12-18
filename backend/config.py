import json
import os
from pathlib import Path
from typing import Any, Dict
import copy

PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_PATH = Path(os.getenv("SUBTITLEFLOW_CONFIG", str(PROJECT_ROOT / "config.json")))

class ConfigManager:
    """全局配置管理器（单例）"""
    _instance = None
    _config: Dict[str, Any] = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._load()
        return cls._instance

    def _load(self):
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(
                f"配置文件不存在: {CONFIG_PATH}\n"
                f"请复制 config.example.json 为 config.json 并填写真实路径与密钥，"
                f"或通过环境变量 SUBTITLEFLOW_CONFIG 指定配置文件路径。"
            )
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            self._config = json.load(f)

    def save(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self._config, f, indent=2, ensure_ascii=False)

    def get_all(self) -> Dict[str, Any]:
        return copy.deepcopy(self._config)

    def update(self, changes: dict):
        self._deep_merge(self._config, changes)
        self.save()

    @staticmethod
    def _deep_merge(base: dict, updates: dict):
        for key, value in updates.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                ConfigManager._deep_merge(base[key], value)
            else:
                base[key] = value

# 全局实例
config_manager = ConfigManager()

# libx264 合法 preset 白名单。ffmpeg 收到未知 preset 会直接退出，所以要在配置层就收口，
# 而不是等压制阶段才发现。写入方（/api/config 的 Pydantic 模型）与读取方（step4）共用这一份。
X264_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)
DEFAULT_X264_PRESET = "veryfast"


def normalize_x264_preset(value) -> str:
    """把配置里的 preset 收口到合法值；非法值回落默认值并大声告警，绝不静默。"""
    if isinstance(value, str) and value.strip().lower() in X264_PRESETS:
        return value.strip().lower()
    if value is not None:
        print(f"⚠️ ffmpeg.preset={value!r} 不是合法 x264 preset（可选 {', '.join(X264_PRESETS)}），"
              f"已回落 {DEFAULT_X264_PRESET}")
    return DEFAULT_X264_PRESET

# 后端特有配置（不从 config.json 读取）
class BackendConfig:
    UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", PROJECT_ROOT / "uploads"))
    OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", PROJECT_ROOT / "output"))
    ARCHIVE_DIR = Path(os.getenv("ARCHIVE_DIR", PROJECT_ROOT / "output_archive"))
    LOG_DIR = Path(os.getenv("LOG_DIR", PROJECT_ROOT / "logs"))
    MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "2048"))
    CLEANUP_INTERVAL_HOURS = int(os.getenv("CLEANUP_INTERVAL_HOURS", "24"))
    TASK_RETENTION_HOURS = int(os.getenv("TASK_RETENTION_HOURS", "48"))

backend_config = BackendConfig()