"""配置读写的密钥与段名契约（docs/issue-backlog.md 的 P1-10 / P1-38 / P1-4）。

全部离线：每例一套 tmp_path 下的独立配置文件 + 独立 ConfigManager，
绝不读也绝不写开发用的 config.json。
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import config as config_module
from backend.api import config as config_api

PRIMARY_KEY = "sk-secret-primary-1234"
BACKUP_KEY = "sk-secret-backup-9999"


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "online_api": {
            "provider": "openai",
            "base_url": "https://primary.test/v1",
            "api_key": PRIMARY_KEY,
            "model": "m-primary",
            "fallbacks": [{
                "name": "备用", "provider": "openai",
                "base_url": "https://backup.test/v1",
                "api_key": BACKUP_KEY, "model": "m-backup",
            }],
        },
        "subtitle_reconstruction": {"max_clause_chars": 84},
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(config_module, "CONFIG_PATH", cfg_file)
    manager = config_module.ConfigManager.__new__(config_module.ConfigManager)
    manager._load()
    monkeypatch.setattr(config_api, "config_manager", manager)

    app = FastAPI()
    app.include_router(config_api.router, prefix="/api")
    return TestClient(app)


def saved_config():
    """读取当前用例那份临时配置文件的真实落盘内容。"""
    return json.loads(config_module.CONFIG_PATH.read_text(encoding="utf-8"))


def test_get_config_never_returns_plaintext_keys(client):
    body = client.get("/api/config").json()
    assert body["online_api"]["api_key"] == "****1234"
    assert body["online_api"]["fallbacks"][0]["api_key"] == "****9999"
    raw = client.get("/api/config").text
    assert PRIMARY_KEY not in raw and BACKUP_KEY not in raw, "明文密钥仍会下发到局域网上的任意客户端"


def test_submitting_untouched_masked_keys_keeps_real_secrets(client):
    """用户没动密钥栏时，前端会把掩码原样提交回来——必须保留真值而不是写进掩码。"""
    masked = client.get("/api/config").json()
    res = client.post("/api/config", json={"online_api": masked["online_api"]})
    assert res.status_code == 200, res.text

    saved = saved_config()["online_api"]
    assert saved["api_key"] == PRIMARY_KEY, "掩码被当成新密钥写进了配置"
    assert saved["fallbacks"][0]["api_key"] == BACKUP_KEY


def test_submitting_a_real_key_still_overwrites(client):
    res = client.post("/api/config", json={
        "online_api": {"provider": "openai", "base_url": "https://primary.test/v1",
                       "api_key": "sk-brand-new-value", "model": "m-primary"}
    })
    assert res.status_code == 200, res.text
    assert saved_config()["online_api"]["api_key"] == "sk-brand-new-value"


def test_unknown_section_is_rejected_instead_of_fake_ok(client):
    """拼错段名不得返回 200：这正是"整节调参静默失效"的写入侧形态。"""
    before = config_module.CONFIG_PATH.read_text(encoding="utf-8")
    res = client.post("/api/config", json={"subtitle": {"max_clause_chars": 60}})
    assert res.status_code == 422, f"未知段名被静默接受，返回 {res.status_code}"
    assert config_module.CONFIG_PATH.read_text(encoding="utf-8") == before


def test_masked_key_for_a_new_fallback_is_rejected(client):
    """新端点没有可还原的真值，必须要求用户填真实密钥。"""
    res = client.post("/api/config", json={"online_api": {
        "provider": "openai", "base_url": "https://primary.test/v1",
        "api_key": "****1234", "model": "m-primary",
        "fallbacks": [{"name": "新备用", "provider": "openai",
                       "base_url": "https://brand-new.test/v1",
                       "api_key": "****9999", "model": "m-new"}],
    }})
    assert res.status_code == 422, "新端点接受了掩码密钥，会让备用 API 直接不可用"


def test_removing_all_fallbacks_is_still_possible(client):
    """守卫不能变成"什么都删不掉"：显式清空备用列表要真的生效。"""
    res = client.post("/api/config", json={"online_api": {
        "provider": "openai", "base_url": "https://primary.test/v1",
        "api_key": "****1234", "model": "m-primary", "fallbacks": [],
    }})
    assert res.status_code == 200, res.text
    saved = saved_config()["online_api"]
    assert saved["fallbacks"] == []
    assert saved["api_key"] == PRIMARY_KEY
