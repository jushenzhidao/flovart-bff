"""一次性探针：验证 OSS 写入签名（本地 s3v4 + path 风格）是否正常。

留痕：build/probes/YYYY-MM-DD-oss-put.json
只写 flovart-local/probe/ 下的临时对象，测完立即删除，不触碰用户数据。
"""
import json
import pathlib
import time
import traceback
import uuid

from app import config, oss

report = {
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "endpoint": config.OSS_ENDPOINT,
    "bucket": config.OSS_BUCKET,
    "addressing_style": config.OSS_ADDRESSING_STYLE,
    "region": config.OSS_REGION,
    "prefix": config.OSS_PREFIX,
}

key = f"{(config.OSS_PREFIX or 'probe').strip('/')}/probe/{uuid.uuid4().hex}.txt"
body = b"flovart oss probe"
report["key"] = key
report["bytes"] = len(body)

try:
    oss.put_object(key, body, content_type="text/plain")
    report["put"] = "ok"
except Exception as e:  # noqa: BLE001
    report["put"] = "failed"
    report["error"] = str(e)
    report["traceback"] = traceback.format_exc()[-1500:]

try:
    got, _ = oss.get_object_bytes(key)
    report["get"] = "ok" if got == body else f"mismatch({len(got)}B)"
except Exception as e:  # noqa: BLE001
    report["get"] = f"failed: {e}"

try:
    report["presign"] = oss.presign_get(key, 60)[:180]
except Exception as e:  # noqa: BLE001
    report["presign"] = f"failed: {e}"

try:
    report["delete"] = oss.delete_object(key)
except Exception as e:  # noqa: BLE001
    report["delete"] = f"failed: {e}"

out = pathlib.Path("build/probes")
out.mkdir(parents=True, exist_ok=True)
path = out / f"{time.strftime('%Y-%m-%d')}-oss-put.json"
path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
print("saved:", path)
