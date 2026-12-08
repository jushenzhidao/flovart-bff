"""产物落盘失败不得把「已生成成功」的任务判失败（2026-12-08 线上血案）。

现场：用户生图成功、已扣费，画布节点却弹 `An error occurred (SignatureDoesNotMa...`)。
根因：`_persist_outputs` 只兜 `ValueError`，OSS 写失败抛的 `ClientError`
（`SignatureDoesNotMatch`）一路冒泡到 `_run_sync` 的 `except` → 任务标 failed。

存储只是归档层：写失败应保留上游 URL、让用户照常看图，并在 result 上留痕。
"""
import asyncio
import inspect

from botocore.exceptions import ClientError

from app import cloudstore, tasks


def _signature_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "SignatureDoesNotMatch",
                   "Message": "The request signature we calculated does not match "
                              "the signature you provided."}},
        "PutObject",
    )


def _png_bytes() -> bytes:
    # 真实 PNG 魔数 + 填充，_image_dimensions 读不到 IHDR 会返回 None，不影响断言
    return b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _patch(monkeypatch, put_behaviour):
    async def fake_resolve(obj, uid):  # noqa: ANN001
        return _png_bytes(), "image/png"

    async def fake_put(*args, **kwargs):  # noqa: ANN002
        out = put_behaviour(*args, **kwargs)
        if inspect.isawaitable(out):
            out = await out
        return out

    monkeypatch.setattr(tasks, "_resolve_blob", fake_resolve)
    monkeypatch.setattr(cloudstore, "media_put", fake_put)
    tasks._PERSISTED.clear()


def _run(task: dict, task_id: str = "req-1") -> dict:
    return asyncio.run(
        tasks._persist_outputs(task, task_id, 7, "image-gen", request_id=task_id))


def test_oss_signature_error_keeps_task_successful(monkeypatch):
    """OSS 签名失败 → 不抛异常，保留上游 URL，任务仍算有产物。"""
    def boom(*args, **kwargs):  # noqa: ANN002
        raise _signature_error()

    _patch(monkeypatch, boom)
    task = {"result": {"data": [{"url": "https://upstream.example/a.png"}]}}

    out = _run(task)
    result = out["result"]

    assert result["data"][0]["url"] == "https://upstream.example/a.png"
    assert "bffMedia" not in result
    assert "SignatureDoesNotMatch" in result["_persistError"]
    assert result["_persistFailed"] == 1
    assert tasks._iter_outputs(result), "上游 URL 还在，任务不能被判成无产物"


def test_partial_failure_keeps_successful_items(monkeypatch):
    """两张图一张落盘成功一张失败：成功项改写为 BFF media，失败项保留上游 URL。"""
    calls = {"n": 0}

    async def sometimes(*args, **kwargs):  # noqa: ANN002
        calls["n"] += 1
        if calls["n"] == 2:
            raise _signature_error()
        return {"media_key": "abc123", "mime": "image/png", "url": "/api/me/media/abc123"}

    _patch(monkeypatch, sometimes)
    task = {"result": {"data": [
        {"url": "https://upstream.example/a.png"},
        {"url": "https://upstream.example/b.png"},
    ]}}

    out = _run(task)
    result = out["result"]

    assert result["data"][0]["url"] == "/api/me/media/abc123"
    assert result["data"][1]["url"] == "https://upstream.example/b.png"
    assert len(result["bffMedia"]) == 1
    assert result["_persistFailed"] == 1


def test_quota_value_error_still_skips_silently(monkeypatch):
    """配额/超大（ValueError）保持原语义：跳过且不算存储故障。"""
    def quota(*args, **kwargs):  # noqa: ANN002
        raise ValueError("云存储配额不足，请联系管理员扩容")

    _patch(monkeypatch, quota)
    task = {"result": {"data": [{"url": "https://upstream.example/a.png"}]}}

    out = _run(task)
    result = out["result"]

    assert result["data"][0]["url"] == "https://upstream.example/a.png"
    assert "_persistError" not in result


def test_all_success_unchanged(monkeypatch):
    """全成功路径不回归：bffMedia 写入、上游 URL 被本地 key 覆盖、无 _persistError。"""
    async def fine(*args, **kwargs):  # noqa: ANN002
        return {"media_key": "k1", "mime": "image/png", "url": "/api/me/media/k1"}

    _patch(monkeypatch, fine)
    task = {"result": {"data": [{"url": "https://upstream.example/a.png"}]}}

    out = _run(task)
    result = out["result"]

    assert result["data"][0]["url"] == "/api/me/media/k1"
    assert result["bffMedia"][0]["mediaKey"] == "k1"
    assert "_persistError" not in result
    assert tasks._PERSISTED["req-1"] is result
