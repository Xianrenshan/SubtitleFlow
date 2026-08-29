import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# 测试一律不读本地 config.json：它被 gitignore（干净克隆里没有）且含真实密钥。
# 改用 config.example.json 的临时副本，避免测试意外写坏模板或真实配置。
_TEST_CONFIG = Path(tempfile.mkdtemp(prefix="subtitleflow-tests-")) / "config.json"
_TEST_CONFIG.write_text(
    (REPO_ROOT / "config.example.json").read_text(encoding="utf-8"), encoding="utf-8"
)
os.environ["SUBTITLEFLOW_CONFIG"] = str(_TEST_CONFIG)
# 同理：测试一律不碰开发库 ./tasks.db，指向临时 sqlite
_TEST_DB = Path(tempfile.mkdtemp(prefix="subtitleflow-tests-db-")) / "tasks.db"
os.environ["SUBTITLEFLOW_DATABASE_URL"] = "sqlite+aiosqlite:///" + _TEST_DB.as_posix()
# litellm 默认在 import 时拉取远端 model cost map，离线环境会白等 10s 超时
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import pytest
from types import SimpleNamespace


def make_result(segments):
    """构造假的 Whisper 转写结果。

    reconstruct_and_save 只按 duck-typing 读 result.segments[].words[] 的 word/start/end，
    因此无需加载任何模型即可离线测试该引擎。segments 形如 [[(word, start, end), ...], ...]。
    """
    return SimpleNamespace(
        segments=[
            SimpleNamespace(words=[SimpleNamespace(word=w, start=s, end=e) for w, s, e in seg])
            for seg in segments
        ]
    )


def make_entries(n, step=2.0, text_fmt="line {}"):
    """构造 step3 形态的字幕条目列表（index/start/end/text），时间戳用流水线同款格式。"""
    from backend.pipeline.subtitle_reconstruction import format_timestamp
    return [
        {
            "index": i + 1,
            "start": format_timestamp(i * step),
            "end": format_timestamp(i * step + step - 0.5),
            "text": text_fmt.format(i + 1),
        }
        for i in range(n)
    ]


@pytest.fixture
def fake_whisper_result():
    return make_result


@pytest.fixture
def subtitle_entries():
    return make_entries


@pytest.fixture
def sample_config():
    """每例一份全新的配置副本：translate_batch 会往配置里写 _fallback_exhausted 黑名单。"""
    import json
    return json.loads(_TEST_CONFIG.read_text(encoding="utf-8"))


@pytest.fixture
def online_config(sample_config):
    """两个可用端点（主 API + 备用），端点标识互不相同，用于验证回退与拉黑。"""
    api = sample_config["online_api"]
    api.update({"provider": "openai", "base_url": "https://primary.test/v1",
                "api_key": "test-key-primary", "model": "test-model"})
    api["fallbacks"] = [{
        "name": "备用", "provider": "openai", "base_url": "https://backup.test/v1",
        "api_key": "test-key-backup", "model": "backup-model",
    }]
    return sample_config
