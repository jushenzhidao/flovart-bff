"""换发 PAT 的三代网关契约（rc.37 / 新版 scoped access_token / 更早）。

new-api v1.0.0-rc.37 起 `GET /api/user/token` 无条件要求 X-Security-Proof
（scope=access_token.generate，无 2FA/Passkey 账号唯一方式是 password）。
2026-12 再升级：proof 必须绑定 `{scopes, expires_at}` 上下文，否则 400
「The action details are invalid.」；换令牌改走 `POST /api/user/access_tokens`，
旧端点下线 —— 这一步漏改导致线上所有用户登录失败（2026-12-08 修复）。

本文件按「网关版本」分三组守护，外加 proof 失败不重试、会话必须归还。
"""

import asyncio
import json

import pytest

from app import config
from app import newapi_client as nc


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _login_payload():
    return {"data": {"access_token": "sess-jwt",
                     "user": {"id": 64, "username": "adam"},
                     "session": {"sid": "s1"}}}


def _catalog_payload():
    """新版网关的可授予 scope 目录（形状取自 /api/user/access_tokens/catalog）。"""
    return {"data": {"groups": [
        {"resources": [
            {"resource": "api_key", "actions": [{"action": "read"}, {"action": "write"}]},
            {"resource": "profile", "actions": [{"action": "read"}]},
        ]},
    ]}}


# ---------------------------------------------------------------------------
# ① 新版网关：catalog → proof(context) → POST /api/user/access_tokens
# ---------------------------------------------------------------------------
def test_new_gateway_mints_scoped_token_with_bound_context(monkeypatch):
    """新版：proof 必须带 context={scopes, expires_at}，创建请求 context 与之一致。"""
    seen = {}

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        seen.setdefault("calls", []).append((method, path))
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            return _catalog_payload()
        if path == "/api/verify":
            assert json == {
                "method": "password",
                "scope": "access_token.generate",
                "password": "pw-123",
                "context": {"scopes": ["api_key:read", "api_key:write", "profile:read"],
                            "expires_at": 0},
            }
            assert headers.get("Authorization") == "Bearer sess-jwt"
            assert headers.get("New-Api-User") == "64"
            return {"data": {"proof_token": "proof-tok"}}
        if path == "/api/user/access_tokens" and method == "POST":
            assert headers.get("X-Security-Proof") == "proof-tok"
            assert json == {"name": "flovart-bff",
                            "scopes": ["api_key:read", "api_key:write", "profile:read"],
                            "expires_at": 0}
            return {"data": {"token": "nap_new"}}
        if path == "/api/user/access_tokens" and method == "GET":
            return {"data": {"items": []}}  # 回收巡检：没有堆积就什么都不做
        if path == "/api/user/sessions/s1":
            return {}
        raise nc.NewApiError(f"unexpected {method} {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    out = asyncio.run(nc.login("adam", "pw-123"))

    assert out["pat"] == "nap_new"
    assert out["uid"] == 64
    # 旧端点绝不能再被打（已下线）
    assert ("GET", "/api/user/token") not in seen["calls"]


def test_new_gateway_without_proof_fails_loudly(monkeypatch):
    """新版网关 verify 不返回 proof_token → 明确报错，不拿空 proof 硬创建。"""

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            return _catalog_payload()
        if path == "/api/verify":
            return {"data": {}}
        if path == "/api/user/access_tokens":
            raise AssertionError("没有 proof 就不该创建令牌")
        raise nc.NewApiError(f"unexpected {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    with pytest.raises(nc.NewApiError) as ei:
        asyncio.run(nc.login("adam", "pw-123"))
    assert ei.value.status_code == 502


def test_new_gateway_prunes_overflow_tokens(monkeypatch):
    """同名令牌超过 5 把时回收最旧的（上游上限 20 把）。"""
    deleted = []

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            return _catalog_payload()
        if path == "/api/verify":
            assert "context" in json
            return {"data": {"proof_token": "proof-tok"}}
        if path == "/api/user/access_tokens" and method == "POST":
            return {"data": {"token": "nap_new"}}
        if path == "/api/user/access_tokens" and method == "GET":
            return {"data": {"items": [
                {"id": 1, "name": "flovart-bff", "created_at": 100},
                {"id": 2, "name": "flovart-bff", "created_at": 200},
                {"id": 3, "name": "flovart-bff", "created_at": 300},
                {"id": 4, "name": "flovart-bff", "created_at": 400},
                {"id": 5, "name": "flovart-bff", "created_at": 500},
                {"id": 6, "name": "flovart-bff", "created_at": 600},
                {"id": 7, "name": "flovart-bff", "created_at": 700},
                {"id": 9, "name": "别人的令牌", "created_at": 800},
            ]}}
        if method == "DELETE" and path.startswith("/api/user/access_tokens/"):
            deleted.append(path.rsplit("/", 1)[-1])
            return {}
        if path == "/api/user/sessions/s1":
            return {}
        raise nc.NewApiError(f"unexpected {method} {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    asyncio.run(nc.login("adam", "pw-123"))

    # 7 把同名 → 保留最新 5 把，删最旧的 1、2
    assert deleted == ["1", "2"]


# ---------------------------------------------------------------------------
# ② rc.37：/api/verify（无 context）→ GET /api/user/token
# ---------------------------------------------------------------------------
def test_rc37_gateway_falls_back_to_legacy_mint(monkeypatch):
    """catalog 返回 404（旧网关）→ 走 rc.37 的 verify + GET /api/user/token。"""
    seen = {}

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            raise nc.NewApiError("not found", 404)
        if path == "/api/verify":
            assert json == {"method": "password",
                            "scope": "access_token.generate",
                            "password": "pw-123"}
            return {"data": {"proof_token": "proof-tok"}}
        if path == "/api/user/token":
            seen["proof"] = headers.get("X-Security-Proof", "")
            return {"data": "minted-pat"}
        if path == "/api/user/sessions/s1":
            return {}
        raise nc.NewApiError(f"unexpected {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    out = asyncio.run(nc.login("adam", "pw-123"))

    assert out["pat"] == "minted-pat"
    assert seen["proof"] == "proof-tok"


# ---------------------------------------------------------------------------
# ③ 更早网关：连 /api/verify 都没有
# ---------------------------------------------------------------------------
def test_pre_rc37_gateway_skips_proof(monkeypatch):
    """catalog 502 + verify 502（SPA 兜底）→ 不带 proof 直接换 PAT。"""

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path in ("/api/user/access_tokens/catalog", "/api/verify"):
            raise nc.NewApiError("网关未实现该端点", 502)
        if path == "/api/user/token":
            assert "X-Security-Proof" not in headers
            return {"data": "legacy-pat"}
        if path == "/api/user/sessions/s1":
            return {}
        raise nc.NewApiError(f"unexpected {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    out = asyncio.run(nc.login("adam", "pw-123"))
    assert out["pat"] == "legacy-pat"


# ---------------------------------------------------------------------------
# ④ 硬失败绝不重试（verify 有失败计数，重试会锁号）
# ---------------------------------------------------------------------------
def test_verify_hard_failure_no_retry(monkeypatch):
    calls = {"verify": 0}

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            raise nc.NewApiError("not found", 404)
        if path == "/api/verify":
            calls["verify"] += 1
            raise nc.NewApiError("验证失败", 400)
        raise nc.NewApiError(f"unexpected {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    with pytest.raises(nc.NewApiError) as ei:
        asyncio.run(nc.login("adam", "wrong-pw"))

    assert calls["verify"] == 1
    assert ei.value.status_code == 400


# ---------------------------------------------------------------------------
# ⑤ 会话必须归还（会话是稀缺资源，50 个不还就永久 409）
# ---------------------------------------------------------------------------
def test_login_releases_session_after_mint(monkeypatch):
    released = []

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return _login_payload()
        if path == "/api/user/access_tokens/catalog":
            return _catalog_payload()
        if path == "/api/verify":
            return {"data": {"proof_token": "proof-tok"}}
        if path == "/api/user/access_tokens" and method == "POST":
            return {"data": {"token": "nap_new"}}
        if path == "/api/user/access_tokens" and method == "GET":
            return {"data": {"items": []}}
        if path == "/api/user/sessions/s1":
            released.append(1)
            return {}
        raise nc.NewApiError(f"unexpected {method} {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    asyncio.run(nc.login("adam", "pw-123"))
    assert released == [1]


# ---------------------------------------------------------------------------
# ⑥ 管理员轮换链路同样走新版
# ---------------------------------------------------------------------------
def test_admin_login_uses_new_gateway_flow(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "NEWAPI_ADMIN_USERNAME", "admin")
    monkeypatch.setattr(config, "NEWAPI_ADMIN_PASSWORD", "admin-pw")
    monkeypatch.setattr(config, "ADMIN_CRED_FILE", str(tmp_path / "cred.json"))
    proof_headers = {}

    async def fake_request(method, path, *, headers, json=None, params=None,
                           client=None, client_ip=None):
        if path == "/api/user/login":
            return {"data": {"user": {"id": 1}, "access_token": "sess-jwt",
                             "session": {"sid": "s1"}}}
        if path == "/api/user/access_tokens/catalog":
            return _catalog_payload()
        if path == "/api/verify":
            assert json["password"] == "admin-pw"
            assert json["context"]["expires_at"] == 0
            return {"data": {"proof_token": "proof-tok"}}
        if path == "/api/user/access_tokens" and method == "POST":
            proof_headers.update(headers)
            return {"data": {"token": "new-admin-pat"}}
        if path == "/api/user/access_tokens" and method == "GET":
            return {"data": {"items": []}}
        if path == "/api/user/sessions/s1":
            return {}
        raise nc.NewApiError(f"unexpected {method} {path}", 500)

    monkeypatch.setattr(nc, "request", fake_request)
    asyncio.run(nc._admin_login())

    assert nc._admin_cache["pat"] == "new-admin-pat"
    assert proof_headers.get("X-Security-Proof") == "proof-tok"
    with open(config.ADMIN_CRED_FILE, encoding="utf-8") as f:
        assert json.load(f)["pat"] == "new-admin-pat"
