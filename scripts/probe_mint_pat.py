"""一次性探针：验证新版网关的 access_token 换发链路（登录 → scopes → proof → 建 PAT）。

用途：上游安全验证契约变更时（如 2026-12 的 access_token.generate 需要
{scopes, expires_at} 上下文），用它打印每一步的真实请求/响应并落盘留痕。

用法（在 BFF 仓根目录）：
    python scripts/probe_mint_pat.py

⚠️ 只跑一次、失败即停（不重试）：/api/verify 有失败计数，重试会锁号。
⚠️ 仅用于管理员账号自测，不接收任意用户密码。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config, newapi_client as na  # noqa: E402


def _redact(value: str, keep: int = 8) -> str:
    if not value:
        return ""
    return f"{value[:keep]}...<len={len(value)}>"


async def main() -> int:
    record: dict = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "steps": []}

    def step(name: str, **kw):
        record["steps"].append({"step": name, **kw})

    if not (config.NEWAPI_ADMIN_USERNAME and config.NEWAPI_ADMIN_PASSWORD):
        print("缺少 NEWAPI_ADMIN_USERNAME / NEWAPI_ADMIN_PASSWORD")
        return 2

    username = config.NEWAPI_ADMIN_USERNAME
    password = config.NEWAPI_ADMIN_PASSWORD

    # 1) 登录 → 顺带走完整换 PAT 链路
    try:
        info = await na.login(username, password)
    except na.NewApiError as e:
        step("login", ok=False, status=e.status_code, message=e.message)
        _dump(record)
        print(f"登录失败 {e.status_code}: {e.message}")
        return 1
    pat = info["pat"]
    step("login", ok=True, uid=info["uid"], username=info["username"],
         pat_prefix=_redact(pat), role=(info.get("user") or {}).get("role"))

    uid = info["uid"]
    headers = na.user_headers(pat, uid)

    # 2) 用这把 PAT 打 BFF 实际依赖的用户态端点，确认 scope 够用
    probes = [
        ("GET", "/api/user/self", None),
        ("GET", "/api/token/", {"p": 1, "page_size": 1}),
        ("GET", "/api/log/self", {"p": 1, "page_size": 1}),
    ]
    for method, path, params in probes:
        try:
            body = await na.request(method, path, headers=headers, params=params)
            step(f"probe {path}", ok=True, body_preview=_preview(body))
        except na.NewApiError as e:
            step(f"probe {path}", ok=False, status=e.status_code, message=e.message)

    # 3) 列一把现有令牌，确认命名与结构
    try:
        body = await na.request("GET", na._ACCESS_TOKEN_LIST, headers=headers)
        items = ((body.get("data") or {}).get("items")) or []
        step("list access_tokens", ok=True, count=len(items),
             items=[{"id": it.get("id"), "name": it.get("name"),
                     "expires_at": it.get("expires_at"),
                     "created_at": it.get("created_at")} for it in items[:8]])
    except na.NewApiError as e:
        step("list access_tokens", ok=False, status=e.status_code, message=e.message)

    _dump(record)
    ok = all(s.get("ok") for s in record["steps"])
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def _preview(body) -> str:
    try:
        text = json.dumps(body, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        text = str(body)
    return text[:400]


def _dump(record: dict) -> None:
    out_dir = ROOT / "build" / "probes"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{time.strftime('%Y-%m-%d')}-access-token-mint.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[留痕] {out}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
