"""回归：注册后把网关默认令牌改名为纯用户名（2026-12-07）。

关注点：
- 只改默认令牌（名字含「初始令牌」/「initial token」），不动其他 token；
- PUT 是整条覆盖语义 → 原字段必须原样回填（额度/白名单/分组不能被清空）；
- 上游失败返回 False 不抛异常 → 注册主流程不阻塞；
- 只在注册路径调用 → 存量账号不受影响。

仓库没装 pytest-asyncio，异步统一用 asyncio.run（沿用 test_admin_cred_selfheal.py 惯例）。
"""
import asyncio
import pathlib


def _run(coro):
    return asyncio.run(coro)


def test_rename_default_token_zh_name(monkeypatch):
    """中文默认令牌名命中 → PUT 改名，原字段原样回填。"""
    from app import newapi_client as na

    listed = {"items": [
        {"id": 11, "name": "zhangsan的初始令牌", "expired_time": -1,
         "remain_quota": 500000, "unlimited_quota": True,
         "model_limits_enabled": False, "model_limits": "",
         "allow_ips": "1.2.3.4", "group": "vip"},
        {"id": 12, "name": "我的常用key", "expired_time": -1,
         "remain_quota": 0, "unlimited_quota": False,
         "model_limits_enabled": False, "model_limits": "",
         "allow_ips": "", "group": "default"},
    ]}
    calls = []

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        calls.append((method, path, uid, json))
        if method == "GET" and path == "/api/token/":
            return listed
        if method == "PUT" and path == "/api/token/":
            return {"success": True}
        raise AssertionError(f"unexpected call: {method} {path}")

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(7, "zhangsan")) is True

    puts = [c for c in calls if c[0] == "PUT"]
    assert len(puts) == 1, "只改默认令牌那一把"
    _, _, uid, payload = puts[0]
    assert uid == 7
    assert payload["id"] == 11
    assert payload["name"] == "zhangsan"
    assert payload["allow_ips"] == "1.2.3.4"   # 白名单不能被整条覆盖清空
    assert payload["group"] == "vip"
    assert payload["unlimited_quota"] is True
    assert payload["remain_quota"] == 500000


def test_rename_default_token_en_name(monkeypatch):
    """英文默认令牌名（'s initial token）同样命中。"""
    from app import newapi_client as na

    listed = {"items": [{"id": 21, "name": "alice's initial token",
                         "expired_time": -1, "remain_quota": 500000,
                         "unlimited_quota": True, "model_limits_enabled": False,
                         "model_limits": "", "allow_ips": "", "group": ""}]}
    captured = {}

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        if method == "GET":
            return listed
        captured.update(json or {})
        return {"success": True}

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(9, "alice")) is True
    assert captured.get("name") == "alice"


def test_rename_default_token_single_fallback(monkeypatch):
    """语言包/版本差异导致名字不匹配时，新账号只有一把 token → 兜底改它。"""
    from app import newapi_client as na

    listed = {"items": [{"id": 31, "name": "奇怪的默认名",
                         "expired_time": -1, "remain_quota": 1,
                         "unlimited_quota": True, "model_limits_enabled": False,
                         "model_limits": "", "allow_ips": "", "group": ""}]}
    captured = {}

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        if method == "GET":
            return listed
        captured.update(json or {})
        return {"success": True}

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(3, "bob")) is True
    assert captured.get("name") == "bob"


def test_rename_default_token_skips_ambiguous(monkeypatch):
    """多把 token 且无默认令牌特征 → 不猜，直接跳过。"""
    from app import newapi_client as na

    listed = {"items": [
        {"id": 41, "name": "工作 key", "allow_ips": "", "group": ""},
        {"id": 42, "name": "备用 key", "allow_ips": "", "group": ""},
    ]}
    put_calls = []

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        if method == "GET":
            return listed
        put_calls.append(json)
        return {"success": True}

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(4, "carol")) is False
    assert put_calls == []


def test_rename_default_token_idempotent(monkeypatch):
    """已经是目标名字 → 不再 PUT（避免无谓整条覆盖）。"""
    from app import newapi_client as na

    listed = {"items": [{"id": 51, "name": "dave", "allow_ips": "", "group": ""}]}
    put_calls = []

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        if method == "GET":
            return listed
        put_calls.append(json)
        return {"success": True}

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(5, "dave")) is True
    assert put_calls == []


def test_rename_default_token_error_returns_false(monkeypatch):
    """网关 GET 失败 → 返回 False 不抛，注册链路可安全忽略。"""
    from app import newapi_client as na

    async def fake(method, path, uid, *, json=None, params=None, client=None):
        raise na.NewApiError("上游不可用", 502)

    monkeypatch.setattr(na, "request_as_user", fake)
    assert _run(na.rename_user_default_token(6, "eve")) is False


def test_register_calls_rename_after_create():
    """注册流程：建号成功后调用改名；改名抛异常也不阻塞注册。"""
    from app.routers import auth

    src = pathlib.Path(auth.__file__).read_text(encoding="utf-8")
    register_body = src[src.index("async def register("):src.index("async def logout(")]
    create_at = register_body.index("uid = await na.admin_create_user(")
    rename_at = register_body.index("await na.rename_user_default_token(")
    login_at = register_body.index("info = await na.login(")
    assert create_at < rename_at < login_at, "改名必须在建号后、登录前"
    assert "except Exception:" in register_body[rename_at:rename_at + 300], "改名异常必须被吞掉"

    # 名字取自注册提交的用户名（不是 display_name）
    assert "await na.rename_user_default_token(uid, username)" in src
