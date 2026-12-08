"""图片任务：BFF 同时兼容「同步 / 异步」，并在每次提交时落一条请求日志。

设计（契约见 IMAGE-ASYNC-TASKS-CONTRACT.md §1、§4）：
- 各 task type 由 TASK_TYPES 指定 mode 与网关端点：
    * async：真正执行方是网关侧（new-api 兼容）。BFF 透传「提交→轮询→取消」，
             任务状态由网关持有；BFF 不跑 worker、不存任务表。
    * sync ：网关部分模型更适合同步直出（转异步成本高）。BFF 阻塞调用网关同步
             接口、拿到结果后立即把产物落 BFF 云盘，并把 result 回写请求日志。
- 请求日志（按用户 request_id 落 PG/本地兜底）：记录「用户调用模型时的请求结构+参数」
  （payload_json）、task_id、网关 request_id（对齐网关 /api/log 全站日志）、状态、结果。
  供后续「拉日志对齐」——前端可经 GET /api/me/requests 拉取，BFF 与网关日志用
  gateway_request_id 串联。

## 产物统一归 BFF 盘（2026-09-07 拍板）
任务成功（async 轮询到 succeeded / sync 直出）时，BFF 把 result 内的图片产物
（url 下载 / base64 解码）落进 cloud_media（与画布 projects / 上传素材 / 生成历史
共用同一套 BFF 存储），并把 result 改写为指向 BFF media 地址（附 _bffMediaKey）。
换设备恢复画布时，图不再依赖网关有效期，全部自 BFF 盘取回。
- 视频产物现已接入 BFF 代理（video-gen，与 image-gen 同构走 new-api 平台透传）；
  仅「非 new-api 平台的第三方视频网关 BYOK 直连」仍由前端拿 blob 后 POST /api/me/media 回存 BFF。
- 落盘为异步 `await cloudstore.media_put`（BFF→OSS put_object + PG 索引 upsert）。
- 进程内 _PERSISTED 做幂等：同进程重复 GET 不重复落盘；重启重落无害（多一份相同字节）。
"""
import asyncio
import base64
import json
import logging
import re
import uuid
from typing import Any

import httpx
from io import BytesIO
from PIL import Image

from . import config, cloudstore, image_model_modes, newapi_client as na, upstream_profiles, user_keys
from .newapi_client import NewApiError

# gemini sync 内联图片的服务端压缩阈值（见 _shrink_gemini_inline）
_GEMINI_INLINE_MAX_BYTES = 4 * 1024 * 1024
_GEMINI_INLINE_MAX_SIDE = 2048

logger = logging.getLogger("bff.tasks")


# ---------------------------------------------------------------------------
# 用户 sk- 取用（2026-09-15 关键修复；2026-09-24 计费错账修复，飞哥拍板方案 B）
# ---------------------------------------------------------------------------
# 🔴 为什么不能用 request_as_user（管理员 PAT）打任务端点：
#   new-api 的 **`/v1/*` 只认 API Key(`sk-`)，不认 PAT**（PAT 仅适用于管理类 `/api/*`）。
#   用 PAT 打 `v1/video/generations` / `v1/images/generations` 一律 **401 Invalid token**，
#   前端表现为「生成失败（凭证已失效）」——即使登录态完全正常。
#   ⚠️ 这是架构层约束，与登录状态无关；chat.py 早已用同一机制规避（按需发放用户 sk-）。
#
# 🔴 2026-09-24 实锤（探针验证）：new-api 对 role-10 管理员 `POST /api/token/`
#   **忽略 body 里的 user_id**（带 user_id:116 建出来 user_id:183）——管理员代建
#   的 sk- 永远归属管理员账号，计费跟着落管理员（本案：全部落在 root uid=1）。
#   ⇒ 发放顺序必须是（与 chat.py resolve_user_key / keys.py ensure-key 同范式）：
#     ① 复用 user_keys 已存的 sk-（不区分当初谁建的）；
#     ② 用户 PAT 自建（token 归属用户本人，计费正确）；
#     ③ 管理员代建兜底（PAT 缺失/失效时，**计费将落管理员账号**，warning 留痕）。
# 轮换：请求遇 401 时删除旧 key、重新发放并重试一次（与 chat.py 同款自愈）。
async def _user_api_key(uid: int, *, rotate: bool = False, pat: "str | None" = None) -> str:
    """拿到该用户用于 `/v1` 的 sk-。

    pat=会话里的用户 PAT（routers 层透传）；None 时直接走管理员代建（历史路径，
    计费落管理员账号）——尽量传 pat，让 token 建在用户自己名下。
    """
    if rotate:
        user_keys.delete_key(uid)
    key = user_keys.get_key(uid)
    if key:
        return key
    if pat:
        try:
            key = await na.mint_user_api_key(pat, uid)  # 用户自己的 token，归属正确
            user_keys.set_key(uid, key)
            return key
        except NewApiError as e:
            logger.warning("用户态自建 sk- 失败，回落管理员代建（本次计费将落管理员账号）"
                           "uid=%s: %s", uid, e.message)
    else:
        logger.warning("无用户 PAT 可用，管理员代建 sk-（本次计费将落管理员账号）uid=%s", uid)
    key = await na.admin_mint_user_api_key(uid)  # 失败抛 NewApiError，由上层转 502
    user_keys.set_key(uid, key)
    return key


async def _gw_call(method: str, path: str, uid: int, *,
                   json: Any = None, params: dict | None = None,
                   client: "httpx.AsyncClient | None" = None,
                   pat: "str | None" = None) -> Any:
    """以该用户自己的 sk- 调网关 `/v1` 端点（计费/隔离落到该 uid）。

    401 时自动轮换 sk- 重试一次（key 被用户在网关撤销 / 换账号等场景自愈）。
    """
    key = await _user_api_key(uid, pat=pat)
    headers = {"Authorization": f"Bearer {key}"}
    try:
        return await na.request(method, path, headers=headers, json=json,
                                params=params, client=client)
    except NewApiError as e:
        if e.status_code != 401:
            raise
        logger.warning("用户 sk- 被拒(401)，轮换后重试 uid=%s path=%s", uid, path)
        key = await _user_api_key(uid, rotate=True, pat=pat)
        return await na.request(method, path, headers={"Authorization": f"Bearer {key}"},
                                json=json, params=params, client=client)

# 任务类型 → 执行模式 + 网关端点 / 第三方 Provider。
# provider:
#   "gateway"     → 走 new-api 网关（image-gen/upscale/remove-background/split-layers/video-gen）
#   "thirdparty"  → 直连第三方 API（multi-angle 等网关未接入的能力），tp 指定服务商
# mode=async 走异步（网关 tasks / 第三方 prediction 轮询）；mode=sync 走同步直出。
# image-gen 的 mode 由 GATEWAY_IMAGE_GEN_MODE 决定（默认 async），可 env 切 sync。
TASK_TYPES: "dict[str, dict]" = {
    "image-gen": {
        "provider": "gateway",
        "mode": config.GATEWAY_IMAGE_GEN_MODE,  # "async" | "sync"
        "async_path": config.GATEWAY_IMAGE_TASKS_PATH,
        "sync_path": config.GATEWAY_SYNC_IMAGE_PATH,
    },
    # 高清放大（2026-10-21 改道 wavespeed 直连）：网关 images 通道对 gemini 系模型
    # （渠道 type=24 Gemini 原生）的 images/generations 转换只支持 imagen，
    # 平台链路一律 convert_request_failed；gpt-image 渠道上游也时好时坏。
    # 自配 BYOK 网关（_gateway）同样不认识 task='upscale' 非标语义 → 也是必死路，
    # 故 submit() 内对 upscale **一律**拦截改道（含 _gateway），见 _reroute_upscale_to_wavespeed。
    "upscale": {"provider": "thirdparty", "tp": "wavespeed", "mode": "async"},
    "remove-background": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_REMOVE_BG_PATH},
    # 图片编辑类（原纯 BYOK 直连，现走 BFF→网关，用户免 Key）：
    # 扩展画面 / 编辑蒙版 / 标注涂鸦 / 打光面板 / 通用编辑（换装等）。
    # 均为 gateway sync 直出；参数（image/prompt/mask/variant）原样透传网关同步端点。
    "outpaint": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_OUTPAINT_PATH},
    "mask": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_MASK_PATH},
    "annotate": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_ANNOTATE_PATH},
    "relight": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_RELIGHT_PATH},
    "edit": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_EDIT_PATH},
    "split-layers": {"provider": "thirdparty", "tp": "wavespeed", "mode": "async"},
    # 直连第三方：多角度（wave speed，FLUX Kontext Max Multi 保主体一致性）
    "multi-angle": {"provider": "thirdparty", "tp": "wavespeed", "mode": "async"},
    # 视频生成：与 image-gen 同构，走 new-api 平台透传（异步）。new-api 用「统一 tasks 端点」
    # 按 type 分流（视频/图片同端点，BFF 不感知具体端点）。默认 async；产物为 mp4，落 BFF 盘
    # 时 kind="video"。端点路径用 GATEWAY_VIDEO_TASKS_PATH（默认与图片 tasks 端点一致）。
    "video-gen": {"provider": "gateway", "mode": "async", "async_path": config.GATEWAY_VIDEO_TASKS_PATH},
    # ── baidu wenxin 新增独立能力入口（2026-09-24 接入，规格书 §4.2/§5.5）──
    # 全部 gateway sync 直出 v1/images/generations；真实 wenxin:* 模型由
    # upstream_profiles.PROFILES 映射（唯一映射点），开关 PROFILE_<KIND>=baidu 控制。
    # ⚠️ 未开开关时这些 type 无人调用（前端入口未发布），注册本身零影响。
    "dewatermark": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_DEWATERMARK_PATH},
    "removetext": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_REMOVETEXT_PATH},
    "erase": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_ERASE_PATH},
    "beauty": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_BEAUTY_PATH},
    "filter": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_FILTER_PATH},
    "restore": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_RESTORE_PATH},
    "sketch": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_SKETCH_PATH},
    "textreplace": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_TEXTREPLACE_PATH},
    "bgreplace": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_BGREPLACE_PATH},
    "restyle": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_RESTYLE_PATH},
    "redraw": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_REDRAW_PATH},
    "similar": {"provider": "gateway", "mode": "sync", "sync_path": config.GATEWAY_SYNC_SIMILAR_PATH},
    # ── SenseAudio TTS 直连（2026-10-20 接入，thirdparty sync 形态）──
    # MiniMax t2a_v2 私有协议，网关渠道接不了 → 照抄 wavespeed 范式 BFF 直连。
    # 唯一区别：合成是**同步秒级**返回，不走 prediction 轮询 —— provider=thirdparty
    # 且 mode=sync 时走 _submit_thirdparty_sync（后台直调 + 结果落 BFF media）。
    # 前端产物契约：result.audio = {url(_bffMediaKey 同款), mime, voiceId, model, durationMs}。
    "tts": {"provider": "thirdparty", "tp": "senseaudio", "mode": "sync"},
}


def resolve_split_model(params: dict) -> str:
    """split-layers 的模型语义值 → 真实模型 id。

    前端只发 model:'pro'（语义值），真实模型名永远不进前端、由 BFF 在此映射。
    本函数是**唯一映射点**：router 的管理员闸门与 _submit_thirdparty 提交共用，
    防止两处判断漂移。其余/缺省值一律回默认 qwen 模型（普通用户通道）。
    """
    raw = str(params.get("model") or "").strip().lower()
    if raw in ("pro", "seedream", "seedream-pro"):
        return config.WAVESPEED_SPLIT_MODEL_PRO
    return config.WAVESPEED_SPLIT_MODEL

# 代理只需快速转发（提交/查询/取消都应立即返回），用较长但非无限的超时。
_PROXY_CLIENT: "httpx.AsyncClient | None" = None
# 同步调用网关（可能较长）的独立 client，超时更长。
_SYNC_CLIENT: "httpx.AsyncClient | None" = None
# 下载网关产物（绝对 url）用的独立 client，无 base_url。
# 超时给足余量：图片通常秒级，但视频产物（mp4）可能数 MB~数十 MB，下载需更久。
_DL_CLIENT: "httpx.AsyncClient | None" = None
# 进程内幂等：task_id -> 已改写的 result（避免重复落盘）。
_PERSISTED: "dict[str, dict]" = {}
# 后台外部网关调用的强引用（asyncio 只持弱引用，不留引用会被 GC 掉，任务静默消失）。
_BACKGROUND_TASKS: "set[asyncio.Task]" = set()


def _proxy_client() -> httpx.AsyncClient:
    global _PROXY_CLIENT
    if _PROXY_CLIENT is None:
        _PROXY_CLIENT = httpx.AsyncClient(
            base_url=config.NEWAPI_BASE_URL,
            timeout=httpx.Timeout(config.GATEWAY_PROXY_TIMEOUT, connect=10.0),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
            trust_env=False,  # 不走本机代理
        )
    return _PROXY_CLIENT


def _sync_client() -> httpx.AsyncClient:
    global _SYNC_CLIENT
    if _SYNC_CLIENT is None:
        _SYNC_CLIENT = httpx.AsyncClient(
            base_url=config.NEWAPI_BASE_URL,
            timeout=httpx.Timeout(config.GATEWAY_SYNC_TIMEOUT, connect=10.0),
            # ⭐ keepalive_expiry=90s：同 newapi_client.get_client——BFF 机链路丢包下
            # 复用连接躲开建连重传惩罚（90s < 网关 nginx keepalive 101s）。
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10,
                                keepalive_expiry=90.0),
            trust_env=False,
        )
    return _SYNC_CLIENT


def _dl_client() -> httpx.AsyncClient:
    global _DL_CLIENT
    if _DL_CLIENT is None:
        _DL_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(180.0, connect=10.0),
            follow_redirects=True,
            trust_env=False,
        )
    return _DL_CLIENT


async def close() -> None:
    """lifespan 关闭时归还连接池。"""
    global _PROXY_CLIENT, _SYNC_CLIENT, _DL_CLIENT
    for c in (_PROXY_CLIENT, _SYNC_CLIENT, _DL_CLIENT):
        if c is not None:
            await c.aclose()
    _PROXY_CLIENT = _SYNC_CLIENT = _DL_CLIENT = None


def _unwrap(body: Any) -> Any:
    """容忍网关 new-api 风格 {success,data} 与裸 Task 两种返回，恒返回内层对象。"""
    if isinstance(body, dict) and "data" in body and isinstance(body["data"], (dict, list)):
        return body["data"]
    return body


def _normalize_task(task: Any) -> Any:
    """轻量对齐：确保 task_id 字段存在（网关若返 id 也认）。"""
    if isinstance(task, dict) and "task_id" not in task and "id" in task:
        task = {**task, "task_id": task["id"]}
    return task


def _normalize_sync_result(raw: Any) -> "dict | None":
    """把网关同步直出响应归一化成 _iter_outputs 可识别的 result 形状。

    兼容常见网关返回：
      - OpenAI 图片风 {data:[{url|b64_json}, ...]}
      - {image:{...}} / {url|...} 单图
      - 分层 {layers:[{...}, ...], image:{...}}
    返回 result dict（含 data/image/layers/url 之一），或 None。
    """
    raw = _unwrap(raw)
    if isinstance(raw, list):
        return {"images": raw}
    if not isinstance(raw, dict):
        return None
    if "data" in raw and isinstance(raw["data"], list):
        # OpenAI 风格 {data:[...]} → 统一成 {images:[...]}
        # 前端 extractImageOutputs 只扫描 image/images/layers，不认 data，
        # 不转换会导致「任务未返回媒体」、画面无图（chatfire 等网关实测返回 data）。
        return {"images": raw["data"], **({k: v for k, v in raw.items() if k != "data"})}
    if "layers" in raw:
        return {"layers": raw["layers"], **({"image": raw["image"]} if "image" in raw else {})}
    if "image" in raw:
        return {"image": raw["image"]}
    if "url" in raw or "b64_json" in raw or "base64" in raw:
        return raw
    # 兜底：原样当作 result（_iter_outputs 顶层 take 仍可能命中）
    return raw


def _extract_gw_request_id(raw: Any) -> "str | None":
    """从网关响应里取 request_id（对齐网关全站日志 /api/log 的 request_id 字段）。"""
    if isinstance(raw, dict):
        for k in ("request_id", "requestId", "requestID", "id"):
            v = raw.get(k)
            if isinstance(v, str) and v:
                return v
    return None


# ---------------------------------------------------------------------------
# 产物落盘：把 result 内的图片落 BFF cloud_media，改写 result 指向 BFF media
# ---------------------------------------------------------------------------
def _iter_outputs(result: dict) -> "list[dict]":
    """收集 result 内所有可作为产物的对象（原地引用，便于改写 url）。"""
    outs: "list[dict]" = []

    def take(o: Any) -> None:
        if isinstance(o, dict) and (
            o.get("url") or o.get("b64_json") or o.get("base64")
            or o.get("dataUrl") or o.get("data_url")
        ):
            outs.append(o)

    take(result)  # 顶层可能直接带 url / b64
    for k in ("data", "image", "images", "layers", "video", "videos"):
        v = result.get(k)
        if isinstance(v, list):
            for it in v:
                take(it)
        elif isinstance(v, dict):
            take(v)
    if isinstance(result.get("outputs"), list):  # string[] url 列表
        for u in result["outputs"]:
            if isinstance(u, str):
                outs.append({"url": u})
    return outs


def _upstream_usage(raw: Any) -> Any:
    """取上游 usage，用于诊断「200 但无产物」（completion_tokens=0 ⇒ 模型侧未产出）。"""
    if isinstance(raw, dict):
        return raw.get("usage")
    return None


def _no_media_error(raw: Any) -> dict:
    """上游 HTTP 200 但归一化后无任何产物 → 生成可诊断的失败记录。

    实测（2026-09-16，chatfire /v1/images/generations）：
    gemini 系列图片模型会以 **HTTP 200** 返回
    `{"created":…,"usage":{"prompt_tokens":5,"completion_tokens":0,…}}`，
    **完全不带 data** —— 即模型侧确实没出图（直连同一把 key 可复现，
    非 BFF 解析问题；实测偶发率约 1/4）。

    ⚠️ 此前该响应被归一化成 `{"created","usage"}` 并按 `status=succeeded` 落库，
    前端拿不到任何产物 → 只能显示兜底文案「任务未返回媒体」，
    上游「空产出」这个真实原因彻底丢失，排查时无从下手。
    故此处必须记 failed，并把 usage / 上游顶层键一并留痕。

    2026-09-26 补充（测试环境 uid=188 实锤）：`upstream_keys=['error']` —— 上游
    HTTP 200 但 body 是 `{error:{code,message,...}}`（限流/内容审核/额度等明确拒绝）。
    此前只报「偶发空结果」，真实原因被埋掉。有明确 error 体时必须透传。
    """
    upstream_error = raw.get("error") if isinstance(raw, dict) else None
    if isinstance(upstream_error, dict) and (upstream_error.get("message") or upstream_error.get("code")):
        inner = dict(upstream_error)
        inner.setdefault("type", "upstream_error")
        inner.setdefault("stage", "normalize")
        inner["usage"] = _upstream_usage(raw)
        return {"error": inner}
    return {
        "error": {
            "message": "上游返回成功但未产出图片（模型侧空结果，属上游偶发失败，请重试）",
            "type": "upstream_empty_result",
            "stage": "normalize",
            "usage": _upstream_usage(raw),
            "upstream_keys": sorted(raw.keys()) if isinstance(raw, dict) else None,
        }
    }


def _decode_b64(s: str) -> "tuple[bytes | None, str | None]":
    s = (s or "").strip()
    mime: "str | None" = None
    if s.startswith("data:"):
        m = re.match(r"data:([^;]+);base64,(.*)", s, re.S)
        if m:
            mime, s = m.group(1), m.group(2)
    try:
        return base64.b64decode(s, validate=False), mime
    except Exception:
        return None, None


async def _resolve_blob(obj: dict, uid: int) -> "tuple[bytes | None, str | None]":
    """从产物对象解析出二进制 blob + mime；无法解析返回 (None, None)。"""
    url = obj.get("url") or obj.get("href") or obj.get("image_url") or obj.get("imageUrl")
    if url and isinstance(url, str):
        try:
            async with _dl_client().stream(
                "GET", url, headers={"New-Api-User": str(uid)}
            ) as r:
                if r.status_code != 200:
                    logger.warning("下载网关产物失败(http=%s)，跳过落盘: %s", r.status_code, url)
                    return None, None
                data = await r.aread()
                mime = (r.headers.get("content-type") or "").split(";")[0] or None
                return data, mime
        except Exception as e:
            logger.warning("下载网关产物异常，跳过落盘: %s (%s)", url, e)
            return None, None
    for key in ("b64_json", "base64", "dataUrl", "data_url"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            blob, mime = _decode_b64(val)
            if blob:
                return blob, mime
    return None, None


def _image_dimensions(blob: bytes) -> "tuple[int, int] | None":
    """读图片像素宽高（Image.open 惰性解析文件头，不 load 像素）。

    为什么补这个：bffMedia 此前只有 url/mime/mediaKey，上游把 1536x1024 偷偷
    改成 1254x1254 这种「尺寸漂移」在库里完全看不出来（2026-11-27 排查透明底
    时才靠人肉下载才发现）。补宽高 + 字节数后，一条 SQL 就能发现交付被降规格。
    非图片（视频）或损坏字节 → 返回 None，不写这两个字段。
    """
    try:
        with Image.open(BytesIO(blob)) as im:
            return im.size
    except Exception:  # noqa: BLE001  解析不了就不写，绝不影响落盘
        return None


async def _persist_outputs(task: dict, task_id: str, uid: int, kind: str = "image",
                           request_id: "str | None" = None) -> dict:
    """任务成功：把 result 内图片/视频落 BFF cloud_media，改写 result 指向 BFF media。

    幂等：同进程已落过直接复用缓存的改写 result，不重复落盘。
    kind 用于决定落盘媒体类型：video-gen → "video"，其余（含分层透明 png）→ "image"。
    request_id 用于血缘：产物 media 行记 source_request_id，关联 cloud_request_log。
    """
    if task_id in _PERSISTED:
        task["result"] = _PERSISTED[task_id]
        return task
    result = task.get("result")
    if not isinstance(result, dict):
        return task
    outs = _iter_outputs(result)
    if not outs:
        return task

    media_kind = "video" if kind == "video-gen" else "image"
    bff: "list[dict]" = []
    changed = False
    persist_error = ""
    for obj in outs:
        blob, mime = await _resolve_blob(obj, uid)
        if not blob:
            continue
        if not mime:
            mime = obj.get("mime") or obj.get("mimeType") or (
                "video/mp4" if media_kind == "video" else "image/png")
        try:
            info = await cloudstore.media_put(uid, media_kind, mime, blob)
        except ValueError as e:
            logger.warning("落盘产物失败(配额/大小)，跳过: %s", e)
            continue
        except Exception as e:  # noqa: BLE001
            # ⭐ 2026-12-08 线上血案：OSS 写失败（`SignatureDoesNotMatch`）会让这里
            #    抛异常 → 被 _run_sync / 异步分支的 except 捕获 → 整个任务标 failed，
            #    用户看到「An error occurred (SignatureDoesNotMa...)」而**图其实已经
            #    生成并扣过费**。
            #    存储只是归档层：落盘失败绝不能推翻「生成成功」这个事实。这里吞掉
            #    并保留上游 URL（obj["url"] 不动，前端照常能显示），同时在 result 上
            #    留 _persistError 供管理台排障，日志按 error 级别打出来曝光凭证问题。
            persist_error = f"{e.__class__.__name__}: {e}"
            logger.error("落盘产物失败(存储异常)，已保留上游 URL uid=%s req=%s err=%s",
                         uid, request_id, persist_error)
            continue
        obj["url"] = info["url"]
        obj["_bffMediaKey"] = info["media_key"]
        entry = {"mediaKey": info["media_key"], "mime": info["mime"],
                 "url": info["url"], "bytes": len(blob)}
        if media_kind == "image":
            wh = _image_dimensions(blob)
            if wh:
                entry["width"], entry["height"] = wh
        bff.append(entry)
        changed = True

    if changed:
        result["bffMedia"] = bff
        _PERSISTED[task_id] = result
    if persist_error:
        # 全部产物都没进云（或部分失败）：不写 _PERSISTED 缓存，标记留给管理台/日志；
        # 前端仍按上游 URL 渲染，用户不会看到一条"生成失败"。
        result["_persistError"] = persist_error
        result["_persistFailed"] = len(outs) if not changed else len(outs) - len(bff)
    return task


# ---------------------------------------------------------------------------
# 视图 + 日志
# ---------------------------------------------------------------------------
def _task_view(request_id: str, task_id: "str | None", kind: str, mode: str,
               status: str, gw: Any) -> dict:
    gw = gw if isinstance(gw, dict) else {}
    return {
        "id": request_id,
        "taskId": task_id,
        "kind": kind,
        "mode": mode,
        "status": status,
        "result": gw.get("result"),
        "gatewayTask": gw,  # 透传网关原始对象（含 progress 等字段）
    }


async def _log_submitted(uid: int, request_id: str, kind: str, mode: str,
                         params: dict, task_id: "str | None" = None, source: str = "web") -> None:
    provider = params.get("provider")
    model = params.get("model") or params.get("model_name")
    await cloudstore.request_log_put(
        uid, request_id, kind, provider, model, params, status="submitted", mode=mode, source=source)
    if task_id:
        await cloudstore.request_log_update(request_id, status="processing", task_id=task_id)


# ---------------------------------------------------------------------------
# 对外 API 辅助（被 routers/tasks.py 调用）
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 服务端 dataURL MIME 嗅探兜底（2026-09-26）
# 云同步重建的旧素材可能「JPEG 内容标 PNG 前缀」；上游按前缀解码，前缀错=失败。
# 前端已有 normalizeDataUrlMime（aiGateway 7 处提交点），此处兜底不依赖前端版本。
# ---------------------------------------------------------------------------
_IMAGE_MAGIC_PREFIXES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF8", "image/gif"),
)


def _fix_data_url_mime(href: str) -> str:
    """dataURL 前缀 MIME 与魔数不符时按真实内容重建前缀；非 dataURL/解码失败原样返回。"""
    if not isinstance(href, str):
        return href
    m = re.match(r"^data:([^;,]+);base64,(.*)$", href, re.S)
    if not m:
        return href
    try:
        # 只解前 1024 个 base64 字符（≈768 字节）判魔数，避免大图全量解码开销。
        raw = base64.b64decode(m.group(2)[:1024], validate=False)
    except Exception:
        return href
    actual = None
    for magic, mime in _IMAGE_MAGIC_PREFIXES:
        if raw.startswith(magic):
            actual = mime
            break
    if actual is None and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        actual = "image/webp"
    if actual and actual != m.group(1):
        return f"data:{actual};base64,{m.group(2)}"
    return href


def _fix_params_image_mime(params: dict) -> dict:
    """修正 params 里 image（str|list）与 mask 的 dataURL MIME 前缀，返回新 dict。"""
    fixed = dict(params)
    imgs = fixed.get("image")
    if isinstance(imgs, list):
        fixed["image"] = [_fix_data_url_mime(x) if isinstance(x, str) else x for x in imgs]
    elif isinstance(imgs, str):
        fixed["image"] = _fix_data_url_mime(imgs)
    if isinstance(fixed.get("mask"), str):
        fixed["mask"] = _fix_data_url_mime(fixed["mask"])
    return fixed


async def _reroute_upscale_to_wavespeed(uid: int, params: dict) -> dict:
    """把前端 image-gen 形态的 upscale 入参改写成第三方形态。

    前端契约：image = dataURL 字符串数组（data:<mime>;base64,<payload>）。
    取首图解码 → 落 BFF 盘换 media key → 第三方分支用它上传 wavespeed 换公网 URL。
    """
    imgs = params.get("image")
    first = imgs[0] if isinstance(imgs, list) and imgs else None
    if not isinstance(first, str) or not first.startswith("data:"):
        raise ValueError("upscale 需要 dataURL 图像入参")
    header, _, b64 = first.partition(",")
    mime = header[5:].split(";")[0] or "image/png"
    try:
        blob = base64.b64decode(b64)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"upscale 图像 base64 解码失败: {e}") from e
    if not blob:
        raise ValueError("upscale 图像内容为空")
    media = await cloudstore.media_put(uid, "image", mime, blob)
    return {"source_media_key": media["media_key"],
            "options": params.get("options") or {}}


async def submit(uid: int, kind: str, params: dict, pat: "str | None" = None,
                 source: str = "web") -> dict:
    """提交任务：按 TASK_TYPES[kind] 分流。

    - provider="gateway"：async 透传网关 tasks / sync 阻塞直出。
    - provider="thirdparty"：直连第三方 API（提交→轮询→落 BFF 盘）。
    - pat：会话用户 PAT，透传给 _gw_call 用于「用户 PAT 优先自建 sk-」
      （计费错账修复，2026-09-24）；None 时 sk- 走管理员代建兜底。
    - source：请求来源标记（web / agent），落 cloud_request_log.source，
      用于区分浏览器与外部接入（MCP）流量。

    返回统一视图 {id, taskId, kind, mode, status, result?, gatewayTask}；
    前端用 id 轮询 GET /api/tasks/{id}。
    """
    # 高清放大改道 wavespeed 直连（2026-10-21，两轮迭代）：
    # 前端把 upscale 收敛成 image-gen + task='upscale' 打 images 通道，但
    # ① 平台网关对 gemini 系模型的 images 转换只支持 imagen → convert_request_failed；
    # ② 自配 BYOK 网关（_gateway，如 oneapis workbuddy）同样是 new-api 兼容层，
    #    根本不认识 task='upscale' 这个非标语义 → 同样 convert_request_failed
    #    （2026-10-21 14:45 实测，首轮修复漏了这条路径：守卫只豁免了 _gateway）。
    # 结论：images/generations 通道对 upscale 是**必死路**，无论平台还是 BYOK，
    # 一律改道 wavespeed 直连（平台 key 计费）；仅当入参已是第三方形态
    # （source_media_key）或 wavespeed 未配置时放行原路径。
    if (config.WAVESPEED_ENABLED
            and not params.get("source_media_key")
            and (kind == "upscale"
                 or (kind == "image-gen" and str(params.get("task") or "") == "upscale"))):
        params = await _reroute_upscale_to_wavespeed(uid, params)
        kind = "upscale"
        logger.info("upscale rerouted to wavespeed uid=%s", uid)
    spec = TASK_TYPES.get(kind)
    if spec is None:
        raise ValueError(f"unsupported task type: {kind}")
    # 服务端 MIME 嗅探兜底（2026-09-26）：云同步重建的旧素材可能「JPEG 内容标 PNG 前缀」，
    # 旧版前端无魔数嗅探时原样提交 → gpt-image / gemini 均按前缀解码失败。
    # 在所有通道分流之前统一修正，不依赖前端版本。
    params = _fix_params_image_mime(params)
    # ⭐ 能力开关适配（2026-09-29 接通——此前 adapt() 写了但从没被调用，管理台开关翻了也不生效）：
    # 开关关闭 → adapt 原样返回 params（逐字节等价，回归红线）；开关打开 → model 换 wenxin:*。
    # 两条命中路径：① kind 本身是能力名（dewatermark/upscale/…）；② 前端编辑类收敛到
    # image-gen 时以 variant 携带能力语义（mask/outpaint/edit…），variant 命中档案同样适配。
    adapt_kind = kind if kind in upstream_profiles.PROFILES else str(params.get("variant") or "")
    # ⚠️ 仅网关任务参与档案适配（2026-10-21）：upscale 已改道第三方直连，
    # 开关打开时 build() 会改写/丢弃 source_media_key → 第三方分支必炸，故跳过。
    if adapt_kind and spec.get("provider", "gateway") == "gateway":
        params = upstream_profiles.adapt(adapt_kind, params)
    request_id = uuid.uuid4().hex
    provider = spec.get("provider", "gateway")

    if provider == "thirdparty":
        if spec.get("mode") == "sync":
            return await _submit_thirdparty_sync(uid, request_id, kind, spec, params)
        return await _submit_thirdparty(uid, request_id, kind, spec, params)

    mode = spec["mode"]
    # 所有网关 task 均支持按请求参数覆盖模式（与 image-gen 一致）：
    # 1) 前端 AI 服务弹窗显式指定了 params.mode（最优先）—— 用户在每个 AI 服务里配置的
    #    同步/异步随 params.mode 带来，调用该模型时完全按此配置来。
    # 2) 否则按模型名查 BFF 全局 image_model_modes（管理台兜底，兼容旧配置）
    # 3) 否则回退 TASK_TYPES 里的全局默认。
    model_name = params.get("model") or params.get("model_name") or ""
    # 2026-11-25 撤销此前的 nano-banana 强制同步补丁：实测定论是网关侧
    # 「advanced custom async」渠道 distributor 不可达（async 端点提交 202 后查询
    # 即 503「无可用渠道」，同步端点亦 503；同类型 nano-banana-pro 同症状，
    # 而普通模型 gpt-image-1 正常）。非 BFF 端点/载荷问题，强制改 sync 只会掩盖真因。
    if params.get("mode") in ("sync", "async"):
        mode = params["mode"]
    else:
        model = params.get("model") or params.get("model_name")
        if model:
            override = image_model_modes.get_mode(model)
            if override in ("sync", "async"):
                mode = override
    # 诊断日志：先看清 mode 到底是怎么定的
    logger.info("tasks.submit kind=%s model=%s params.mode=%s resolved_mode=%s", kind, params.get("model"), params.get("mode"), mode)
    # 外部 OpenAI 兼容网关（按服务路由）：前端带 _gateway，BFF 直连该服务、用其自有 key。
    # mode 需透传：BYOK 也可能指向「高级异步渠道」（如 jieapi 8001），必须走异步提交+轮询。
    if params.get("_gateway"):
        return await _run_external(uid, request_id, kind, spec, params, mode=mode)
    if mode == "async":
        # Chatfire 风格真异步生图（doubao-seedream 等）：独立分支，路径/载荷/终态判定都不同。
        if kind == "image-gen" and _is_chatfire_async_image_model(
                params.get("model") or params.get("model_name") or ""):
            return await _submit_chatfire_async_image(uid, request_id, params, pat=pat)
        try:
            # 网关异步分支此前缺 request_log_put，导致外部/异步请求无留痕；此处补上（无 _gateway，无需掩码）。
            await cloudstore.request_log_put(
                uid, request_id, kind, "gateway",
                params.get("model") or params.get("model_name") or "",
                {**params}, status="submitted", mode="async", source=source)
            body = {"type": kind, "params": params}
            # ⚠️ 必须用用户 sk- 打 /v1（PAT 不被 /v1 接受，会 401）—— 见 _gw_call 注释。
            raw = await _gw_call(
                "POST", spec["async_path"], uid, json=body, client=_proxy_client(),
                pat=pat)
        except NewApiError:
            await cloudstore.request_log_update(request_id, status="failed")
            raise
        task = _normalize_task(_unwrap(raw))
        task_id = task.get("task_id") or task.get("id")
        if not task_id:
            # 同 chatfire 分支防线：202 无任务号无法轮询，立即判 failed 防止永远 processing。
            try:
                snippet = json.dumps(raw, ensure_ascii=False)[:300]
            except Exception:
                snippet = str(raw)[:300]
            err = {"error": {
                "message": "上游已受理任务但未返回任务号（task_id），无法跟踪进度，请重试",
                "type": "gateway_async_no_task_id",
                "detail": snippet,
            }}
            await cloudstore.request_log_update(request_id, status="failed", result=err)
            return _task_view(request_id, None, kind, "async", "failed", {"result": err})
        await cloudstore.request_log_update(request_id, status="processing", task_id=task_id)
        return _task_view(request_id, task_id, kind, "async",
                          task.get("status", "processing"), task)

    # sync：调用网关同步接口。
    # ⚠️ 2026-09-15 两处修复：
    #  ① 必须**先 request_log_put 落一条 submitted 记录**，否则 _run_sync 内部的
    #     request_log_update（UPDATE）打在不存在的行上 → 静默 0 行 → 表现为
    #     「提交返回 succeeded，但轮询 GET /api/tasks/{id} 恒 404 / status=None」。
    #     （async 分支一直有这次 put，sync 分支此前漏了。）
    #  ② 改为**非阻塞**（与 _run_external 同款）：网关同步出图常 60s+，
    #     若在此 await 到底，nginx `proxy_read_timeout`（默认 60s）会先掐断连接，
    #     前端收到裸 Network Error 而**上游其实已出图**（用户白扣费看不到图）。
    #     故此处只落日志 + 起后台任务后立即返回 `processing`，
    #     前端拿 request_id 走既有 GET /api/tasks/{id} 轮询（mode=sync 分支直接读结果）。
    await cloudstore.request_log_put(
        uid, request_id, kind, "gateway",
        params.get("model") or params.get("model_name") or "",
        {**params}, status="submitted", mode="sync", source=source)
    _spawn_sync_call(uid, request_id, kind, spec["sync_path"], params, pat=pat)
    return _task_view(request_id, request_id, kind, "sync", "processing", {})


def _spawn_sync_call(uid: int, request_id: str, kind: str, path: str, params: dict,
                     pat: "str | None" = None) -> None:
    """把网关同步调用丢到后台跑，跑完/失败都回写请求日志（进程内，不依赖 worker）。

    与 `_spawn_external_call` 同款：POST 立即返回，后台协程继续 await 网关长耗时。
    ⚠️ 进程重启会丢在途后台任务；此时日志停在 processing，前端轮询超时后重试即可。
    """
    task = asyncio.create_task(_run_sync_safe(uid, request_id, kind, path, params, pat=pat))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def _run_sync_safe(uid: int, request_id: str, kind: str, path: str, params: dict,
                         pat: "str | None" = None) -> None:
    """后台包装：吞掉一切异常（_run_sync 内部已留痕），避免 create_task 抛未捕获异常。"""
    try:
        await _run_sync(uid, request_id, kind, path, params, pat=pat)
    except Exception:  # noqa: BLE001 —— 内部已写 failed 状态与原因，此处仅防未捕获告警
        logger.exception("同步任务后台执行异常 uid=%s req=%s path=%s", uid, request_id, path)


# Chatfire 异步任务的失败态（文档未穷举，按常见命名 + 实测保守覆盖）。
_CHATFIRE_ASYNC_FAILED = {"FAILED", "ERROR", "CANCELLED", "CANCELED", "TIMEOUT", "DELETED", "EXPIRED"}

# ⭐ 参数型工具的语义提示词（2026-09-28 实锤）：前端 provider-image-tool 类工具
# （remove-background/upscale/split-layers…）不带 prompt，只有 task 标识。
# ① chatfire 异步分支此前对未知 task 用弱指令「保持原样编辑」→ gpt-image 移除背景
#    「没有效果」（指令没说要干嘛）；② gemini 同步分支空 prompt 直接纯图零指令 →
#    模型原样重绘。→ 两分支统一：空 prompt + 已知 task → 注入专属语义提示词。
_TOOL_TASK_PROMPTS = {
    "upscale": "将这张图片超分辨率放大，保持原有内容、构图与细节完全不变，仅提升清晰度与分辨率",
    "remove-background": "移除这张图片的背景，只保留画面主体；主体必须完整、边缘干净，"
                         "被移除的背景区域输出为透明。请输出透明背景 PNG。",
    "split-layers": "将这张图片拆分为多个图层：前景主体与背景分离，分别输出各图层",
    "outpaint": "向四周扩展这张图片的画面，新生成区域与原图风格、光照、透视自然衔接",
    "enhance": "增强这张图片的画质：提升清晰度、修复噪点与压缩痕迹，内容保持不变",
    # 2026-09-29 对齐竞品「智能图像处理」三件套（水印去除/切边矫正/去屏幕纹）
    "dewatermark": "去除这张图片中的水印、logo 与文字痕迹，根据周围画面内容自然修复被覆盖区域，不留残影",
    "deskew": "矫正这张图片的拍摄透视与倾斜（如文档、屏幕、纸质的边缘变形），自动裁齐边缘并增强清晰度，内容保持不变",
    "demoire": "去除这张图片中翻拍屏幕产生的摩尔纹与波纹条纹干扰，恢复干净自然的图像细节，色彩与内容保持不变",
    # 2026-10-08 竞品对标 P0 三件套（背景替换/文字去除/人像美颜）
    "bgreplace": "保持画面主体完全不变，将背景替换为干净自然的实体场景背景，主体边缘自然融合，光照、阴影、透视与色调匹配新背景",
    "removetext": "去除这张图片中的所有文字、标语、字幕与日期戳，根据周围画面内容自然填补被覆盖区域，不留残影，其余内容保持完全不变",
    "beauty": "对这张人像进行自然的美颜处理：淡化皮肤瑕疵、均匀肤色、适度提升气色与质感，严禁改变五官形态、脸型与个人特征，不过度磨皮",
    # 2026-10-08 竞品对标 P1：换天空 / 黑白上色
    "sky": "将这张图片中的天空区域替换为晴朗自然的天空效果，天空与地面交界边缘自然过渡，画面整体光照与色调和新天空协调匹配，地面主体与前景内容保持完全不变",
    "colorize": "为这张黑白照片智能上色：还原自然真实的色彩，符合真实材质与光照，色调自然不过度鲜艳，照片内容、构图与细节保持完全不变",
}


def _tool_semantic_prompt(params: dict, prompt: str) -> str:
    """空 prompt + 已知 task → 注入专属语义提示词；否则原样返回。"""
    if str(prompt or "").strip():
        return prompt
    task_hint = str(params.get("task") or "").strip()
    return _TOOL_TASK_PROMPTS.get(task_hint, "")


def _is_chatfire_async_image_model(model: str) -> bool:
    """Chatfire 风格「真异步」生图模型（2026-09-20 接入，doubao-seedream 等）。

    与 new-api 统一 tasks 端点的 async 不同：POST/GET 同路径 `async/v1/images/generations`、
    裸 {model,prompt,image[]} 体、完成响应以 data[] 出现为终态（无 succeeded 状态字段）。
    """
    m = (model or "").strip().lower()
    return any(m.startswith(p) for p in config.GATEWAY_ASYNC_IMAGE_MODELS)


# 图片异步协议里允许透传给上游的扩展字段（OpenAI Images 标准形状）。
# 674（jieapi 8001）实测接受：2026-11-25 带 size/quality/output_format 提交照常受理。
_ASYNC_IMAGE_EXTRA_FIELDS = (
    "size", "quality", "background", "output_format", "moderation", "n",
)

# gpt-image 系交付格式：未显式指定时一律要求 PNG（2026-11-27）。
# 为什么必须显式：alpha（透明底）只有 PNG 能承载——JPEG 没有 alpha 位，一旦上游
# 把默认输出切成 JPEG，用户写的「透明底」只能被画成棋盘格（2026-11-25 17:17 生产
# 整站 PNG→JPEG，用户观感「模型变笨 + 格子底」，排查一整天，根因就是吃上游默认）。
# 显式声明后：上游改默认值不再影响我们，从库里 mime 也能第一时间发现被无视。
# 调用方仍可覆盖（前端能力开关 / 用户自带 Key 的 extraConfig）。
_DEFAULT_OUTPUT_FORMAT = "png"
_OUTPUT_FORMAT_MODELS = ("gpt-image",)


def _apply_default_output_format(params: dict) -> dict:
    """gpt-image 系未显式指定 output_format 时补 png（返回新 dict，不改入参）。"""
    model = str(params.get("model") or params.get("model_name") or "").strip().lower()
    if not model.startswith(_OUTPUT_FORMAT_MODELS) or params.get("output_format"):
        return params
    return {**params, "output_format": _DEFAULT_OUTPUT_FORMAT}


def _async_image_extra_fields(params: dict) -> dict:
    """gpt-image 系（gen1 之后）异步提交时透传尺寸/质量等扩展字段。

    为什么只给 gpt-image：该协议分支同时服务 doubao-seedream 等国产上游，
    它们的提交体只认 {model,prompt,image[]}，多塞字段可能被直接 400。
    """
    model = str(params.get("model") or params.get("model_name") or "").strip().lower()
    if not model.startswith("gpt-image"):
        return {}
    merged = _apply_default_output_format(params)
    return {f: merged[f] for f in _ASYNC_IMAGE_EXTRA_FIELDS
            if merged.get(f) not in (None, "")}


async def _submit_chatfire_async_image(uid: int, request_id: str, params: dict,
                                       pat: "str | None" = None) -> dict:
    """Chatfire 异步生图提交：POST {model,prompt,image[]} → 202 {task_id,status=QUEUED}。

    ⚠️ 网关对该路径盲透传（不校验模型/渠道），提交 202 ≠ 模型可用；
    真正的渠道路由校验发生在查询阶段（503 model_not_found → 前端轮询可见失败）。
    只透传文档三字段；size 等扩展参数留存在 request_log.params 里不外发，避免上游拒收。
    """
    model = params.get("model") or params.get("model_name") or ""
    await cloudstore.request_log_put(
        uid, request_id, "image-gen", "gateway-async-image",
        model, {**params}, status="submitted", mode="async")
    # 2026-09-24 实测：图进图出的编辑类任务（upscale/remove-background 等纯图操作）
    # 前端不带 prompt，而上游对 prompt 必填（400 "prompt is required"）——按 task 语义补兜底。
    # 2026-09-28 升级：弱指令「保持原样编辑」导致 gpt-image 移除背景没效果 →
    # 换 _TOOL_TASK_PROMPTS 专属语义（与 gemini 同步分支共享）。
    prompt = _tool_semantic_prompt(params, str(params.get("prompt") or "").strip()) \
        or "Edit this image as intended, keep original content unchanged"
    body = {
        "model": model,
        "prompt": prompt,
        "image": params.get("image") if isinstance(params.get("image"), list) else [],
    }
    # 尺寸/质量/输出格式透传（2026-11-25）：旧实现只发三字段，gpt-image 的
    # size/quality 全部丢失 —— 用户选 4K 也按上游默认出图。仅 gpt-image 系透传。
    body.update(_async_image_extra_fields(params))
    # ⭐ 蒙版编辑（2026-09-28）：异步分支此前同样丢弃 mask → gpt-image 蒙版编辑
    # 涂了也白涂。mask 作为第二张图并入 image[]，并在 prompt 里补蒙版语义说明
    # （该端点无独立 mask 参数，多图 + 文字说明是唯一可行形态）。
    mask = params.get("mask")
    if isinstance(mask, str) and mask.strip():
        body["image"] = [*body["image"], mask]
        if "蒙版" not in prompt and "遮罩" not in prompt and "mask" not in prompt.lower():
            body["prompt"] = prompt.rstrip() + \
                "\n第二张图是编辑蒙版：涂色区域为需要编辑的区域，其余区域保持原样。"
    try:
        raw = await _gw_call(
            "POST", config.GATEWAY_ASYNC_IMAGE_SUBMIT_PATH, uid,
            json=body, client=_proxy_client(), pat=pat)
    except NewApiError:
        await cloudstore.request_log_update(request_id, status="failed")
        raise
    task = _unwrap(raw)
    if not isinstance(task, dict):
        task = {}
    task = _normalize_task(task)
    # 2026-09-23 实测：请求体超 2MB 时上游返回 {"error":{"message":"request body
    # exceeds 2097152 bytes",...}}——不是受理成功，是**被拒**。直接透传上游错误，
    # 不落「无任务号」的误导文案。
    upstream_error = task.get("error") if isinstance(task.get("error"), dict) else None
    task_id = task.get("task_id") or task.get("id")
    if upstream_error:
        await cloudstore.request_log_update(
            request_id, status="failed", result={"error": upstream_error})
        return _task_view(request_id, None, "image-gen", "async", "failed",
                          {"result": {"error": upstream_error}})
    if not task_id:
        # 上游 202 但响应体没有 task_id（历史记录均正常返回 gpt_image_2_*）。
        # 没有任务号就无法轮询，若照旧存 None，get_task 会永远返回 processing、
        # 前端干等 10 分钟超时 → 立即判 failed 并把上游响应摘要塞进错误详情。
        try:
            snippet = json.dumps(raw, ensure_ascii=False)[:300]
        except Exception:
            snippet = str(raw)[:300]
        err = {"error": {
            "message": "上游已受理生图任务但未返回任务号（task_id），无法跟踪进度，请重试",
            "type": "gateway_async_no_task_id",
            "detail": snippet,
        }}
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return _task_view(request_id, None, "image-gen", "async", "failed", {"result": err})
    await cloudstore.request_log_update(request_id, status="processing", task_id=task_id)
    return _task_view(request_id, task_id, "image-gen", "async",
                      str(task.get("status") or "processing"), task)


async def _poll_chatfire_async_image(request_id: str, log: dict, uid: int,
                                     pat: "str | None" = None) -> dict:
    """Chatfire 异步生图轮询。

    终态判定：响应出现非空 data[] 即完成（chatfire 完成响应**不带** status 字段）；
    处理中为 202 {status:QUEUED|IN_PROGRESS,...}（无 data）；error 体或 FAILED 系状态为失败。
    完成后复用 sync 管线归一化（data→images）+ 落 BFF cloud_media。
    """
    task_id = log["task_id"]
    kind = log["kind"]
    raw = await _gw_call(
        "GET", f"{config.GATEWAY_ASYNC_IMAGE_SUBMIT_PATH}/{task_id}",
        uid, client=_proxy_client(), pat=pat)
    body = raw if isinstance(raw, dict) else {}
    if isinstance(body.get("data"), list):
        # data 键出现即终态（处理中响应无 data 键）；空 data = 无产物失败
        gw_req_id = _extract_gw_request_id(body)
        result = _normalize_sync_result(body) if body["data"] else None
        if result is not None and _iter_outputs(result):
            task = {"result": result}
            task = await _persist_outputs(task, task_id, uid, kind, request_id=request_id)
            await cloudstore.request_log_update(
                request_id, status="succeeded", gateway_request_id=gw_req_id,
                result=task.get("result"))
            return _task_view(request_id, task_id, kind, "async", "succeeded", task)
        # 200 但 data 空/不可解析：绝不记 succeeded（同 _run_sync 的无产物防线）
        err = _no_media_error(body)
        await cloudstore.request_log_update(
            request_id, status="failed", gateway_request_id=gw_req_id, result=err)
        return _task_view(request_id, task_id, kind, "async", "failed", {"result": err})
    gstatus = str(body.get("status") or "").upper()
    if isinstance(body.get("error"), dict) or gstatus in _CHATFIRE_ASYNC_FAILED:
        inner = body["error"] if isinstance(body.get("error"), dict) else {
            "message": f"upstream task status: {gstatus or 'unknown'}",
            "type": "gateway_async_error"}
        # 统一包一层 {"error": ...}，对齐 _error_record 的落库形状（前端按 result.error 展示）
        err = {"error": inner}
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return _task_view(request_id, task_id, kind, "async", "failed", {"result": err})
    await cloudstore.request_log_update(request_id, status="processing")
    return _task_view(request_id, task_id, kind, "async",
                      str(body.get("status") or "processing").lower(), body)


def _is_gemini_image_model(model: str) -> bool:
    """gemini 系图片模型（Nano Banana 等）：走网关 /v1beta 原生端点而非 images 端点。

    2026-09-18 血案：chatfire 的 /v1/images/generations 只认「图片模型分类」，
    gemini-*-image 全部 400（images endpoint requires an image model）；且网关渠道
    （Gemini 类型）只吃原生 generateContent 格式。
    """
    m = (model or "").strip().lower()
    return m.startswith("gemini") and "image" in m


def _guess_url_mime(url: str) -> str:
    """从 URL 路径扩展名猜 mime（presigned URL 的 query 不参与）。"""
    path = (url or "").split("?", 1)[0].lower()
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    return {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "webp": "image/webp", "gif": "image/gif", "bmp": "image/bmp",
            "heic": "image/heic", "heif": "image/heif"}.get(ext, "image/png")


def _shrink_gemini_inline(data: str, mime: str) -> "tuple[str, str]":
    """内联图片超限时的服务端压缩兜底（2026-09-26 测试环境 uid=188 血案）。

    现场：用户 12MB 原图 → base64 ~16MB 内联直打上游 → 200+error 无产物。
    前端预算压缩只覆盖 gpt-image 异步通道，gemini sync 此前裸传。
    策略：原始字节 > 4MB 或长边 > 2048 → 等比缩到长边 2048 + JPEG q88 重编码。
    解码失败（损坏/非图片）→ 原样返回，让上游报真实错误。
    """
    try:
        raw = base64.b64decode(data, validate=False)
        if len(raw) <= _GEMINI_INLINE_MAX_BYTES:
            img = Image.open(BytesIO(raw))
            if max(img.size) <= _GEMINI_INLINE_MAX_SIDE:
                return data, mime  # 尺寸与体积都达标，不动
    except Exception:  # noqa: BLE001 —— 解不开就放行，让上游给出真实错误
        return data, mime
    try:
        img = Image.open(BytesIO(raw))
        img.load()
        if max(img.size) > _GEMINI_INLINE_MAX_SIDE:
            scale = _GEMINI_INLINE_MAX_SIDE / max(img.size)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")  # JPEG 无 alpha（PNG 透明图铺白底由 convert 处理）
        buf = BytesIO()
        img.save(buf, "JPEG", quality=88)
        return base64.b64encode(buf.getvalue()).decode(), "image/jpeg"
    except Exception:  # noqa: BLE001 —— 重编码失败放行原图
        return data, mime


async def _gemini_inline_parts(images: Any) -> list:
    """把 OpenAI 风格 image[]（data URL / http URL）转成 Gemini parts。

    - data URL → inlineData（base64，超 4MB/长边 2048 先服务端压缩，见 _shrink_gemini_inline）
    - 公网 http(s) URL → fileData.fileUri 直传（Google 官方支持 public/signed URL，
      省去 BFF 下载+base64 双重开销；实测前先走 fileData，若上游不支持再兜底下载转 inline）。
    """
    parts: list = []
    for href in images if isinstance(images, list) else []:
        if not isinstance(href, str) or not href.strip():
            continue
        href = href.strip()
        m = re.match(r"^data:([^;,]+)?;base64,(.*)$", href, re.S)
        if m:
            mime = m.group(1) or "image/png"
            data, mime = _shrink_gemini_inline(m.group(2), mime)
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
            continue
        if href.startswith(("http://", "https://")):
            # ⚠️ 2026-09-28 实锤：rix gemini 渠道**不支持 fileData.fileUri**——
            # 400 `parts[0].data: required oneof field 'data' must have one
            # initialized field`，且工作流的图片多为本地/私有 URL，上游根本拉
            # 不到（挂 5 分钟才报错）。回退为 BFF 下载 + inline；体积由
            # _shrink_gemini_inline 兜底（2048px/4MB），不会复现 70MB 血案。
            resp = await _dl_client().get(href)
            resp.raise_for_status()
            mime = (resp.headers.get("content-type") or "").split(";")[0].strip()
            if not mime.startswith("image/"):
                mime = _guess_url_mime(href)
            data, mime = _shrink_gemini_inline(
                base64.b64encode(resp.content).decode(), mime)
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
    return parts


def _gemini_response_to_openai(raw: Any) -> Any:
    """Gemini generateContent 响应 → OpenAI images 风格 {data:[{b64_json}]}。

    非 Gemini 形状（错误体 / 上游兜底返回 OpenAI 格式）原样透传，不影响既有解析。
    """
    if not isinstance(raw, dict) or not raw.get("candidates"):
        return raw
    imgs, text_bits = [], []
    for part in ((raw["candidates"][0].get("content") or {}).get("parts") or []):
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            imgs.append({"b64_json": inline["data"]})
        elif isinstance(part.get("text"), str) and part["text"]:
            text_bits.append(part["text"])
    if not imgs:
        return raw
    out: dict = {"data": imgs}
    if text_bits:
        out["gemini_text"] = "".join(text_bits)
    return out


# ---------- 上游 gemini 带图请求「inline-400」自动重试（2026-09-28）----------
#
# 实锤时间线：上游 rix 的 gemini 图片通道是【多节点】，坏节点对带图请求
# （inlineData）返回 400 `contents[0].parts[0].data: required oneof field
# 'data' must have one initialized field`，好节点正常 —— 表现为间歇性：
# 9/27 全坏；9/28 15:40 连续成功 → 15:54 又 400（uid=1 真实失败）→ 16:1x
# 又成功。负载均衡轮到坏节点就挂，**重试大概率换到好节点**。
#
# 两种出错形态都要拦：
#   a) HTTP 非 200：_gw_call 抛 NewApiError（status=400，message 含签名）；
#   b) HTTP 200 + {error:{...}} 错误体：走过 _gemini_response_to_openai 原样
#      透传 → _no_media_error 才发现（15:54 那条失败就是这种，stage=normalize）。
# 仅对【gemini 原生 + payload 确实带图（inlineData/fileData）】的请求重试（文生图/纯文本
# 400 是真错误，不重试）；每次重试 0.5s/1.0s 退避，最多 2 次，用户无感。
_GEMINI_INLINE_400_MARKERS = (
    "must have one initialized field",
    "oneof field 'data'",
    'oneof field "data"',
)


def _is_gemini_inline_400_message(msg: Any) -> bool:
    m = str(msg or "").lower()
    return any(k in m for k in _GEMINI_INLINE_400_MARKERS)


def _inline_400_exc(e: BaseException) -> bool:
    """形态 a：NewApiError（或任意异常）且 message 命中签名，限 400。"""
    sc = getattr(e, "status_code", None)
    if sc is not None and sc != 400:
        return False
    return _is_gemini_inline_400_message(getattr(e, "message", None) or str(e))


def _inline_400_raw(raw: Any) -> bool:
    """形态 b：HTTP 200 但 body 带 {error:{message 命中签名}}。"""
    if isinstance(raw, dict):
        err = raw.get("error")
        if isinstance(err, dict):
            return _is_gemini_inline_400_message(err.get("message"))
    return False


async def _run_sync(uid: int, request_id: str, kind: str, path: str, params: dict,
                    pat: "str | None" = None) -> dict:
    # 同 _run_external：失败必须留痕（catch 所有异常 + 写 result），否则 status=failed 却查不到原因。
    try:
        # ⚠️ 同异步分支：/v1 只认用户 sk-，不能用管理员 PAT（否则 401）。
        model = (params.get("model") or params.get("model_name") or "")
        use_gemini = _is_gemini_image_model(model)
        if use_gemini:
            # Gemini 原生协议：网关渠道为 Gemini 类型，只吃 generateContent 格式
            # （chatfire 对 gemini 图片模型：images 端点 400「requires an image model」）。
            path = f"v1beta/models/{model}:generateContent"
            # ⚠️ 2026-09-28 实锤：上游 rix 对【空 text part】（{"text": ""}）必挂——
            # 400 parts[0].data must have one initialized field，每次尝试挂 ~2 分钟。
            # 移除背景/高清放大等参数型工具 prompt 为空 → 之前必失败；带非空 prompt
            # 或纯图 parts 均正常（对照实验 380s 全挂 vs 14.5s 成功）。
            # → 空 prompt 时：已知 task 注入专属语义提示词（见 _TOOL_TASK_PROMPTS，
            #   否则纯图零指令模型会原样重绘——「移除背景没效果」血案）；未知/无 task
            #   维持纯图 parts（实测可用）。
            prompt_text = _tool_semantic_prompt(params, str(params.get("prompt") or ""))
            parts: list = await _gemini_inline_parts(params.get("image"))
            # ⭐ 蒙版编辑（2026-09-28 实锤）：此前 gemini 分支只传 image，mask 被
            # 静默丢弃 → 涂了蒙版模型根本不知道要改哪（「小鸟消除不掉」血案）。
            # 把 mask 作为第二张图 inline 传入，并保证 text part 说明蒙版语义
            # （提示词非空，同时规避上面空 text part 必挂的坑）。
            mask = params.get("mask")
            mask_parts = await _gemini_inline_parts(
                [mask] if isinstance(mask, str) else mask)
            if mask_parts:
                parts += mask_parts
                low = prompt_text.lower()
                if "蒙版" not in prompt_text and "遮罩" not in prompt_text \
                        and "mask" not in low:
                    prompt_text = (prompt_text.rstrip() + "\n" if prompt_text.strip() else "") + \
                        "第二张图是编辑蒙版：涂色区域为需要编辑的区域，其余区域保持原样。"
            if prompt_text.strip():
                parts.insert(0, {"text": prompt_text})
            elif not parts:
                parts = [{"text": ""}]  # 无图也无 prompt 的退化请求，维持旧形态
            payload: dict = {"contents": [{"role": "user", "parts": parts}]}
        else:
            # gpt-image 系默认要求 PNG 交付（见 _apply_default_output_format 注释）。
            payload = _apply_default_output_format(params)
        # ⭐ inline-400 自动重试（见 _GEMINI_INLINE_400_MARKERS 注释）：仅 gemini
        # 原生 + 带图请求（inlineData / fileData 形态都算，防再次只认一种漏拦）；
        # 两种错误形态（异常 / 200+error体）都拦。成功或重试耗尽后跳出。
        can_retry = use_gemini and any(
            any(k in p for k in ("inlineData", "inline_data",
                                 "fileData", "file_uri", "fileUri"))
            for p in payload.get("contents", [{}])[0].get("parts", [])
            if isinstance(p, dict))
        for attempt in range(3):
            try:
                raw = await _gw_call("POST", path, uid, json=payload, client=_sync_client(),
                                     pat=pat)
                if use_gemini:
                    raw = _gemini_response_to_openai(raw)
            except Exception as e:  # noqa: BLE001
                if can_retry and attempt < 2 and _inline_400_exc(e):
                    logger.warning(
                        "上游 gemini 带图 inline-400（第 %s 次失败，自动重试）uid=%s req=%s path=%s",
                        attempt + 1, uid, request_id, path)
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise
            if can_retry and attempt < 2 and _inline_400_raw(raw):
                logger.warning(
                    "上游 gemini 带图 inline-400 错误体（第 %s 次，自动重试）uid=%s req=%s path=%s",
                    attempt + 1, uid, request_id, path)
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            break
    except Exception as e:  # noqa: BLE001
        err = _error_record(e, "gateway_sync_error", "request", path=path, uid=uid)
        logger.warning("网关同步调用失败 uid=%s req=%s path=%s err=%s detail=%s",
                       uid, request_id, path, err["error"]["message"],
                       err["error"].get("detail", ""))
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        raise
    gw_req_id = _extract_gw_request_id(raw)
    try:
        result = _normalize_sync_result(raw)
        task = {"result": result} if isinstance(result, dict) else {}
        if result is not None:
            task = await _persist_outputs(task, request_id, uid, kind, request_id=request_id)
    except Exception as e:  # noqa: BLE001
        logger.exception("网关同步结果处理失败 uid=%s req=%s path=%s", uid, request_id, path)
        err = _error_record(e, "gateway_result_error", "normalize/persist", path=path)
        await cloudstore.request_log_update(
            request_id, status="failed", gateway_request_id=gw_req_id, result=err)
        raise
    if not isinstance(result, dict) or not _iter_outputs(result):
        # 200 但无产物：绝不能记 succeeded，否则前端只剩「任务未返回媒体」。
        err = _no_media_error(raw)
        logger.warning("上游同步返回无产物 uid=%s req=%s path=%s usage=%s",
                       uid, request_id, path, err["error"]["usage"])
        await cloudstore.request_log_update(
            request_id, status="failed", gateway_request_id=gw_req_id, result=err)
        return _task_view(request_id, request_id, kind, "sync", "failed", {"result": err})
    await cloudstore.request_log_update(
        request_id, status="succeeded", task_id=request_id,
        gateway_request_id=gw_req_id, result=task.get("result"))
    return _task_view(request_id, request_id, kind, "sync", "succeeded", task)


def _error_record(exc: BaseException, err_type: str, stage: str,
                  *, url: "str | None" = None, path: "str | None" = None,
                  uid: "int | None" = None) -> dict:
    """把异常转成可落库的错误详情（供 request_log.result 与前端展示）。

    ⚠️ 属性名要兼容：NewApiError 用 `.message` / `.status_code`，
    httpx 异常用 `.status`，其它异常只有 `str(e)`。此前手写 getattr 链条时
    误用了 `.detail`（NewApiError 并无该属性），导致 status 丢失 —— 统一收敛到此处。
    """
    msg = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
    status_code = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    detail = getattr(exc, "detail", None) or ""
    err = {
        "error": {
            "message": str(msg),
            "type": err_type,
            "status": status_code,
            "stage": stage,
        }
    }
    if detail:
        # 底层真实原因（httpx 异常类型+原文 / 上游非 JSON 响应预览），排障专用
        err["error"]["detail"] = str(detail)
    if url:
        err["error"]["url"] = url
    if path:
        err["error"]["path"] = path
    if uid is not None:
        err["error"]["uid"] = uid
    return err


async def _run_external(uid: int, request_id: str, kind: str, spec: dict, params: dict,
                        mode: "str | None" = None) -> dict:
    """外部 OpenAI 兼容网关直连（如 chatfire）：用服务自带 sk- key，按 baseUrl 拼端点。

    前端在 params._gateway 里带 {base_url, api_key}；BFF 直连该服务、不走 new-api admin PAT。

    ⚠️ 非阻塞提交（飞哥 2026-09-11 拍板，务必保持）：
    外部网关（chatfire gpt-image 系列）**出图耗时常在 60s+**，若在此 await 到底，
    nginx `proxy_read_timeout`（默认 60s）会先掐断连接 → 前端收到
    `TypeError: Network Error`（不是「网关报错」），而**上游其实已经出图成功**，
    用户白扣费还看不到图。
    故此处只做「落请求日志 + 建后台任务」后立即返回 `processing`，
    真正的网关调用交给 `asyncio.create_task` 在后台跑完并回写请求日志；
    前端拿 request_id 走既有 GET /api/tasks/{id} 轮询（mode=sync 分支直接读日志结果）。
    这样 POST 恒为毫秒级返回，与生图耗时彻底解耦。
    """
    gw = params.get("_gateway") or {}
    base_url = (gw.get("base_url") or "").strip().rstrip("/")
    api_key = gw.get("api_key") or ""
    if not base_url or not api_key:
        raise ValueError("external gateway 需要 base_url 与 api_key")
    # ⭐ video-gen 分支（2026-10-08）：视频是「任务端点提交 + 轮询」语义，与同步图片
    #    完全不同（此前误入下方 sync_path 兜底 → 拼出 v1/images/generations 畸形 URL
    #    → 返回网关前端 HTML → 502，飞哥实测 minimax 视频必失败的真根因）。
    if kind == "video-gen":
        return await _run_external_video(uid, request_id, params)
    # ⭐ 图片异步（2026-11-25 接入）：BYOK 服务若指向「高级自定义异步」渠道
    #    （new-api type 8001，如 jieapi.com异步/674），同步端点会被渠道类型**永久拒绝**
    #    （400 request_path，源码 IsAdvancedAsyncReservedSyncPath 硬保留
    #    /v1/images/generations 与 /v1/images/edits），只能 submit 到
    #    /async/v1/images/generations 再轮询取图。
    #    🔒 判定只认前端「AI 服务」里勾的「请求方式」（params.mode，2026-11-25 飞哥拍板）：
    #    勾同步就走同步、勾异步就走异步，**不再按模型名前缀隐式改道** —— 否则用户在界面上
    #    选同步、实际却走了异步，请求方式与配置不符，排障时无从对应。
    if kind == "image-gen" and mode == "async":
        return await _run_external_async_image(uid, request_id, params)
    # ⚠️ 兜底值必须带 `v1/` 前缀（2026-09-15 修复）：external 网关同样是
    #    new-api 兼容层，OpenAI 端点全挂在 `/v1/*`；漏掉前缀会打到不存在的
    #    `{base}/images/generations` → nginx 兜底返回前端 SPA 的 HTML → 502。
    path = spec.get("sync_path") or "v1/images/generations"
    # ⭐ 计费模式 user 下发的 baseUrl 是网关基址（可能带 /v1，与平台 Key 池
    #    api_base_url 同源）；path 又自带 v1/ 前缀，拼接前必须去重，否则
    #    打出 /v1/v1/images/generations → 404（2026-09-28 计费模式配套修复）。
    if base_url.endswith("/v1") and path.startswith("v1/"):
        path = path[len("v1/"):]
    url = f"{base_url}/{path}"
    # 诊断日志：外部网关请求也要留痕。2026-10-16 飞哥拍板：日志只记上游 base_url
    # （提到顶层 upstream_base_url，管理台详情一眼可见），_gateway（含明文 api_key）
    # 整体剥离不入库 —— 与 video 分支口径一致。
    _log_params = {k: v for k, v in params.items() if k != "_gateway"}
    _log_params["upstream_base_url"] = base_url
    # mode 仍记 sync：语义是「网关同步直出」，只是 BFF 侧改为后台等待，
    # 前端轮询行为不变（get_task 的 mode=='sync' 分支直接回读存储结果）。
    await cloudstore.request_log_put(
        uid, request_id, kind, "external",
        params.get("model") or params.get("model_name") or "",
        _log_params, status="submitted", mode="sync")
    # 网关不关心 _gateway 字段，发前剥离；也避免明文 key 误入任何日志。
    payload = {k: v for k, v in params.items() if k != "_gateway"}
    logger.info("外部网关后台提交 uid=%s req=%s url=%s kind=%s", uid, request_id, url, kind)
    _spawn_external_call(uid, request_id, kind, url, api_key, payload)
    return _task_view(request_id, request_id, kind, "sync", "processing", {})


def _spawn_external_call(uid: int, request_id: str, kind: str,
                         url: str, api_key: str, payload: dict) -> None:
    """把外部网关调用丢到后台跑，跑完/失败都回写请求日志（进程内，不依赖 worker）。

    单 worker + asyncio 事件循环下，create_task 即「非阻塞后台执行」：
    POST 立刻返回，后台协程继续 await 网关（长超时也不影响其它请求）。
    ⚠️ 进程重启会丢在途后台任务（极端场景）；此时请求日志停在 processing，
    前端轮询到超时后重试即可 —— 与「网关侧任务丢失」的处理一致，不会产生脏数据。
    """
    task = asyncio.create_task(_external_call_and_record(uid, request_id, kind, url, api_key, payload))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def _external_call_and_record(uid: int, request_id: str, kind: str,
                                    url: str, api_key: str, payload: dict) -> None:
    """后台：直连外部网关 → 归一化 → 落 BFF 盘 → 回写请求日志（成功/失败都留痕）。"""
    # 失败必须留痕：此前只 catch NewApiError 且不写 result，导致「status=failed 但 result 为空」
    # 完全无法定位（飞哥 2026-09-11 反馈普通用户文生图失败，DB 里查不到任何原因）。
    # 现在统一捕获【所有】异常（含超时 / 解析 / 落盘失败等非 NewApiError），
    # 把错误信息写进 result（前端 GET /api/me/requests 直接可见）并记日志。
    try:
        raw = await na.request_external("POST", url, api_key=api_key, json=payload)
    except Exception as e:  # noqa: BLE001 —— 必须吞掉一切并留痕，否则失败原因丢失
        err = _error_record(e, "external_gateway_error", "request", url=url, uid=uid)
        logger.warning("外部网关调用失败 uid=%s req=%s url=%s err=%s",
                       uid, request_id, url, err["error"]["message"])
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return
    gw_req_id = _extract_gw_request_id(raw)
    try:
        result = _normalize_sync_result(raw)
        task = {"result": result} if isinstance(result, dict) else {}
        if result is not None:
            task = await _persist_outputs(task, request_id, uid, kind, request_id=request_id)
    except Exception as e:  # noqa: BLE001 —— 归一化/落盘失败同样要留痕
        logger.exception("外部网关结果处理失败 uid=%s req=%s url=%s", uid, request_id, url)
        err = _error_record(e, "external_result_error", "normalize/persist", url=url)
        await cloudstore.request_log_update(
            request_id, status="failed", gateway_request_id=gw_req_id, result=err)
        return
    if not isinstance(result, dict) or not _iter_outputs(result):
        # 同 _run_sync：外部网关（chatfire 等）同样会 200 空产出，必须记 failed。
        err = _no_media_error(raw)
        logger.warning("外部网关返回无产物 uid=%s req=%s url=%s usage=%s",
                       uid, request_id, url, err["error"]["usage"])
        await cloudstore.request_log_update(
            request_id, status="failed", gateway_request_id=gw_req_id, result=err)
        return
    await cloudstore.request_log_update(
        request_id, status="succeeded", task_id=request_id,
        gateway_request_id=gw_req_id, result=task.get("result"))
    logger.info("外部网关调用成功 uid=%s req=%s url=%s", uid, request_id, url)


# ---------------------------------------------------------------------------
# 外部网关图片异步分支（2026-11-25）：BYOK 指向「高级异步渠道」（new-api type 8001）
# ---------------------------------------------------------------------------
# 背景（2026-11-25 渠道 674 血案定论）：8001 渠道对同步端点 /v1/images/generations、
# /v1/images/edits 是**架构级永久拒绝**（源码 IsAdvancedAsyncReservedSyncPath 保留，
# 路径过滤 channelMatchesFilter 直接判 request_path 400），唯一可用入口是
# POST /async/v1/images/generations（提交拿 task_id）+ GET 同路径/{task_id}（轮询）。
# 因此 BYOK 若把 AI 服务配到这类渠道（如「jieapi.com异步」+ key 带 -674 pin），
# 走 _run_external 的一次性同步 POST 必死 —— 需要这条异步分支。
# 实测（674 / gpt-image-2.5-flare）：202 task_xxx（2.2s）→ queued 28s →
# in_progress 27s → 200 data[0].url（共 62s，上游即梦 CDN）。
_EXTERNAL_IMAGE_ASYNC_SUBMIT_PATH = "async/v1/images/generations"
# 实测 62~79s；上游排队偶发更久，给 7 分钟（前端本来就走轮询，不占连接）。
_EXTERNAL_IMAGE_ASYNC_POLL_TIMEOUT = 420
_EXTERNAL_IMAGE_ASYNC_POLL_MAX_ERRORS = 6  # 连续网络错误容忍上限（网关抖动）


def _external_async_image_body(params: dict) -> dict:
    """异步图片请求体：只发 model/prompt/image[]（mask 并入 image[]）。

    与 _submit_chatfire_async_image 同口径：doc 三字段之外（size/n/quality…）
    上游未必认，留在 request_log.params 里可查、不外发，避免 400 拒收。
    """
    prompt = _tool_semantic_prompt(params, str(params.get("prompt") or "").strip()) \
        or "Edit this image as intended, keep original content unchanged"
    body = {
        "model": params.get("model") or params.get("model_name") or "",
        "prompt": prompt,
        "image": params.get("image") if isinstance(params.get("image"), list) else [],
    }
    body.update(_async_image_extra_fields(params))
    mask = params.get("mask")
    if isinstance(mask, str) and mask.strip():
        body["image"] = [*body["image"], mask]
        if "蒙版" not in prompt and "遮罩" not in prompt and "mask" not in prompt.lower():
            body["prompt"] = prompt.rstrip() + \
                "\n第二张图是编辑蒙版：涂色区域为需要编辑的区域，其余区域保持原样。"
    return body


async def _run_external_async_image(uid: int, request_id: str, params: dict) -> dict:
    """外部网关图片异步提交（BYOK → 8001 异步渠道）：毫秒返回 processing。

    与 _run_external 同款非阻塞契约：POST 立即返回，提交/轮询在后台协程完成并
    回写请求日志（mode 记 sync，前端 GET /api/tasks/{id} 走既有 sync 分支直读结果）。
    api_key 只存活于后台协程内存，不落库（_gateway 仍按既有口径剥离）。
    """
    gw = params.get("_gateway") or {}
    base_url = (gw.get("base_url") or "").strip().rstrip("/")
    api_key = gw.get("api_key") or ""
    if not base_url or not api_key:
        raise ValueError("external gateway 需要 base_url 与 api_key")
    # 平台网关两种填法都有人用（根地址 / 带 /v1）；异步入口自带 v1 段，须先剥掉，
    # 否则拼出 /v1/async/v1/images/generations → 404（同 _run_external 的去重口径）。
    if base_url.endswith("/v1"):
        base_url = base_url[: -len("/v1")]
    submit_url = f"{base_url}/{_EXTERNAL_IMAGE_ASYNC_SUBMIT_PATH}"
    model = params.get("model") or params.get("model_name") or ""
    log_params = {k: v for k, v in params.items() if k != "_gateway"}
    log_params["upstream_base_url"] = base_url
    await cloudstore.request_log_put(
        uid, request_id, "image-gen", "external-async", model, log_params,
        status="submitted", mode="sync")
    body = _external_async_image_body(params)
    logger.info("外部网关图片异步提交 uid=%s req=%s url=%s model=%s",
                uid, request_id, submit_url, model)
    task = asyncio.create_task(_external_async_image_and_record(
        uid, request_id, submit_url, api_key, body))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return _task_view(request_id, request_id, "image-gen", "sync", "processing", {})


async def _external_async_image_and_record(uid: int, request_id: str, submit_url: str,
                                           api_key: str, body: dict) -> None:
    """后台：提交 → 取 task_id → 轮询到 data[] 出现 → 归一化落盘 → 回写日志。

    终态口径与 _poll_chatfire_async_image 一致：响应出现非空 data[] 即完成
    （渠道完成响应不带 status 字段）；error 体或 FAILED 系状态为失败。
    """
    try:
        raw = await na.request_external("POST", submit_url, api_key=api_key, json=body)
    except Exception as e:  # noqa: BLE001 —— 必须吞掉一切并留痛，否则失败原因丢失
        err = _error_record(e, "external_gateway_error", "submit", url=submit_url, uid=uid)
        logger.warning("外部网关图片异步提交失败 uid=%s req=%s url=%s err=%s",
                       uid, request_id, submit_url, err["error"]["message"])
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return
    inner = _unwrap(raw)
    inner = _normalize_task(inner) if isinstance(inner, dict) else {}
    upstream_error = inner.get("error") if isinstance(inner.get("error"), dict) else None
    if upstream_error:
        logger.warning("外部网关图片异步被拒 uid=%s req=%s err=%s",
                       uid, request_id, str(upstream_error)[:200])
        await cloudstore.request_log_update(
            request_id, status="failed", result={"error": upstream_error})
        return
    task_id = inner.get("task_id") or inner.get("id")
    if not task_id:
        # 少数网关可能同步直出（异步入口直接回图）：能归一化出产物就按成功处理。
        result = _normalize_sync_result(raw)
        if isinstance(result, dict) and _iter_outputs(result):
            task = {"result": result}
            try:
                task = await _persist_outputs(task, request_id, uid, "image-gen",
                                              request_id=request_id)
            except Exception:  # noqa: BLE001 —— 落盘失败不算生成失败，保留上游 URL
                logger.exception("外部网关图片异步落盘失败 uid=%s req=%s", uid, request_id)
            await cloudstore.request_log_update(
                request_id, status="succeeded", task_id=request_id, result=task.get("result"))
            return
        try:
            snippet = json.dumps(raw, ensure_ascii=False)[:400]
        except Exception:
            snippet = str(raw)[:400]
        err = {"error": {
            "message": "上游已受理生图任务但未返回任务号（task_id），无法跟踪进度，请重试",
            "type": "external_async_image_no_task_id",
            "stage": "submit",
            "detail": snippet,
        }}
        logger.warning("外部网关图片异步无任务号 uid=%s req=%s url=%s", uid, request_id, submit_url)
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return

    await cloudstore.request_log_update(request_id, status="processing", task_id=task_id)
    poll_url = f"{submit_url}/{task_id}"
    logger.info("外部网关图片任务已受理 uid=%s req=%s task=%s poll=%s",
                uid, request_id, task_id, poll_url)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _EXTERNAL_IMAGE_ASYNC_POLL_TIMEOUT
    delay, err_streak = 6.0, 0
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        delay = min(delay + 1.0, 10.0)
        try:
            poll_raw = await na.request_external("GET", poll_url, api_key=api_key)
        except Exception as e:  # noqa: BLE001 —— 网络抖动容忍，连续超限才判失败
            err_streak += 1
            logger.warning("外部网关图片轮询失败(%s/%s) uid=%s req=%s err=%s",
                           err_streak, _EXTERNAL_IMAGE_ASYNC_POLL_MAX_ERRORS, uid, request_id, e)
            if err_streak >= _EXTERNAL_IMAGE_ASYNC_POLL_MAX_ERRORS:
                err = _error_record(e, "external_poll_error", "poll", url=poll_url, uid=uid)
                await cloudstore.request_log_update(
                    request_id, status="failed", task_id=task_id, result=err)
                return
            continue
        err_streak = 0
        body_json = poll_raw if isinstance(poll_raw, dict) else {}
        data = body_json.get("data")
        # data 键出现即终态（处理中响应不带 data）：非空=出图，空=无产物失败
        if isinstance(data, list):
            result = _normalize_sync_result(body_json) if data else None
            gw_req_id = _extract_gw_request_id(body_json)
            if isinstance(result, dict) and _iter_outputs(result):
                task = {"result": result}
                try:
                    task = await _persist_outputs(task, task_id, uid, "image-gen",
                                                  request_id=request_id)
                except Exception:  # noqa: BLE001 —— 落盘失败保留上游原始 URL
                    logger.exception("外部网关图片落盘失败 uid=%s req=%s task=%s",
                                     uid, request_id, task_id)
                await cloudstore.request_log_update(
                    request_id, status="succeeded", task_id=task_id,
                    gateway_request_id=gw_req_id, result=task.get("result"))
                logger.info("外部网关图片异步生成成功 uid=%s req=%s task=%s",
                            uid, request_id, task_id)
                return
            err = _no_media_error(body_json)
            err["error"]["type"] = "external_async_image_no_media"
            logger.warning("外部网关图片异步成功但无产物 uid=%s req=%s task=%s",
                           uid, request_id, task_id)
            await cloudstore.request_log_update(
                request_id, status="failed", task_id=task_id, result=err)
            return
        inner_poll = _unwrap(body_json)
        gstatus = str((inner_poll or {}).get("status") or "").upper() \
            if isinstance(inner_poll, dict) else ""
        if isinstance(body_json.get("error"), dict) or gstatus in _CHATFIRE_ASYNC_FAILED:
            inner_err = body_json["error"] if isinstance(body_json.get("error"), dict) else {
                "message": f"upstream task status: {gstatus or 'unknown'}",
                "type": "external_async_image_error"}
            logger.warning("外部网关图片任务失败 uid=%s req=%s task=%s status=%s",
                           uid, request_id, task_id, gstatus)
            await cloudstore.request_log_update(
                request_id, status="failed", task_id=task_id, result={"error": inner_err})
            return
    err = {"error": {
        "message": "生图超时（超过 7 分钟未出结果），上游可能仍在处理，请稍后重试",
        "type": "external_async_image_timeout",
        "stage": "poll",
        "task_id": task_id,
    }}
    await cloudstore.request_log_update(request_id, status="failed", task_id=task_id, result=err)


# ---------------------------------------------------------------------------
# 外部网关 video-gen 分支（2026-10-08）：任务端点提交 + 后台轮询
# ---------------------------------------------------------------------------
# 视频终态词表（各 adaptor 命名不统一，按常见命名 + 保守覆盖）。
_EXTERNAL_VIDEO_SUCCEEDED = {"succeeded", "success", "completed", "complete", "finished", "done"}
_EXTERNAL_VIDEO_FAILED = {
    "failed", "error", "cancelled", "canceled", "timeout", "expired", "deleted", "not_found",
}
# 轮询节奏：首测 5s 起，逐步放大到 15s；总上限 15 分钟（视频生成常规 1-6 分钟）。
_EXTERNAL_VIDEO_POLL_TIMEOUT = 900
_EXTERNAL_VIDEO_POLL_MAX_ERRORS = 6  # 连续网络错误容忍上限（网关抖动），超过判失败


def _external_video_body(params: dict) -> dict:
    """把前端 video-gen params 组装成网关视频任务端点的提交 body。

    ⚠️ 两点协议对齐（均为实测结论，勿凭文档改回）：
    ① 网关 video-router 要求**顶层 model** —— {"type":kind,"params":...} 包装体
       会被报 `Model name not specified`（topics/gateway.md 2026-09-15 实测）；
    ② 上游渠道任务插件（aivideomaker 等）吃火山协议 content[]（飞哥 2026-10-08
       curl 实证：model + content[] + ratio/duration/resolution 提交成功）。
    故组装规则：
      - prompt          → content[0] = {"type":"text","text":...}
      - first_frame_url → content[1] = {"type":"image_url","image_url":{"url":...},"role":"first_frame"}
      - last_frame_url  → content[n] = {"type":"image_url","image_url":{"url":...},"role":"last_frame"}
        （2026-10-13 P0 参数透传：first-last-frame 模式的第二张图此前被整体丢弃）
      - aspect_ratio    → 补一份上游字段名 ratio（两份都带，兼容不同 adaptor）
      - 其余标量（model/duration/resolution/seed/generate_audio/camera_fixed/camera…）
        原样透传顶层 —— 运镜/速度等新参数前端加进 params 即随链路到达插件，
        插件不认识的键自行忽略，不破坏既有提交。
    """
    body = {k: v for k, v in params.items()
            if k not in ("_gateway", "prompt", "first_frame_url", "last_frame_url")}
    content: "list[dict]" = []
    prompt = params.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        content.append({"type": "text", "text": prompt})
    first = params.get("first_frame_url")
    if isinstance(first, str) and first.strip():
        content.append({
            "type": "image_url",
            "image_url": {"url": first},
            "role": "first_frame",
        })
    last = params.get("last_frame_url")
    if isinstance(last, str) and last.strip():
        content.append({
            "type": "image_url",
            "image_url": {"url": last},
            "role": "last_frame",
        })
    if content:
        body["content"] = content
    aspect = params.get("aspect_ratio")
    if aspect and "ratio" not in body:
        body["ratio"] = aspect
    return body


def _extract_video_urls(raw: Any) -> "list[str]":
    """从轮询响应递归收集视频 URL（保序去重）。

    识别键：video_url / videoUrl 全量收集；url 仅在明显是视频时收集
    （兄弟节点 type=video，或字符串以 .mp4 结尾 / 含 /video 路径）。
    """
    urls: "list[str]" = []

    def walk(o: Any, hint_video: bool = False) -> None:
        if isinstance(o, dict):
            for k in ("video_url", "videoUrl"):
                v = o.get(k)
                if isinstance(v, str) and v:
                    urls.append(v)
            u = o.get("url")
            looks_video = hint_video or o.get("type") == "video" or (
                isinstance(u, str) and (u.lower().endswith(".mp4") or "/video" in u.lower()))
            if isinstance(u, str) and u and looks_video:
                urls.append(u)
            for k, v in o.items():
                walk(v, hint_video or k in ("video", "videos"))
        elif isinstance(o, list):
            for it in o:
                walk(it, hint_video)

    walk(raw)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _video_submit_error_message(raw: Any) -> str | None:
    """提交即被上游同步拒绝（如任务插件 payload 校验失败）时提取可读原因。"""
    candidates: list[Any] = []
    if isinstance(raw, dict):
        candidates.append(raw.get("error"))
        candidates.append(raw.get("message"))
        candidates.append(raw.get("status_msg"))
    for c in candidates:
        if isinstance(c, dict):
            msg = c.get("message")
            if isinstance(msg, str) and msg.strip():
                # message 本身可能是内嵌 JSON（任务插件校验失败形态：
                # {"status":"FAILED","errorCode":...,"message":"duration: ..."}）
                try:
                    parsed = json.loads(msg)
                except Exception:  # noqa: BLE001
                    return msg[:300]
                if isinstance(parsed, dict) and parsed.get("message"):
                    return f"{parsed.get('errorCode', '')} {parsed['message']}".strip()[:300]
                return msg[:300]
        elif isinstance(c, str) and c.strip():
            return c[:300]
    return None


def _video_fail_reason(inner: Any, raw: Any) -> dict:
    """从轮询响应提取失败原因（fail_reason / error 优先，兜底留原始键）。"""
    message = "上游视频任务失败"
    if isinstance(inner, dict):
        reason = inner.get("fail_reason") or inner.get("reason") or inner.get("error")
        if isinstance(reason, dict):
            message = reason.get("message") or json.dumps(reason, ensure_ascii=False)[:300]
        elif isinstance(reason, str) and reason:
            message = reason
    return {"error": {
        "message": message,
        "type": "external_video_failed",
        "stage": "poll",
        "upstream_keys": sorted(inner.keys()) if isinstance(inner, dict) else None,
        "upstream": raw if isinstance(raw, (str, int, float, bool)) else None,
    }}


async def _run_external_video(uid: int, request_id: str, params: dict) -> dict:
    """外部网关视频任务（BYOK 服务）：提交任务端点 + 后台轮询 + 落盘视频。

    与 _run_external 同款非阻塞契约：POST 恒毫秒级返回 processing，
    真正的提交/轮询在后台协程完成并回写请求日志（mode=sync，
    前端 GET /api/tasks/{id} 走 sync 分支直接读结果）。
    轮询期间网关凭证只存在于后台协程内存，不落库（进程重启丢在途任务，
    与 _spawn_* 系列同款代价，前端轮询超时后重试即可）。
    """
    gw = params.get("_gateway") or {}
    base_url = (gw.get("base_url") or "").strip().rstrip("/")
    api_key = gw.get("api_key") or ""
    if not base_url or not api_key:
        raise ValueError("external gateway 需要 base_url 与 api_key")
    # ⭐ 两种 baseUrl 形态（2026-10-08 飞哥实测配置：
    #    baseUrl = https://tasks.oneapis.cn/aivideomaker/api/v3/contents/generations/tasks
    #    —— curl 成功样本的**完整任务端点**，不是网关根地址）：
    #  A) 任务端点直连：base 以 /contents/generations/tasks 结尾 →
    #     提交 = POST base 本体，轮询 = GET base/{task_id}（火山协议语义，不追加任何后缀）；
    #  B) 网关根地址：追加 v1/video/generations（v1 前缀去重，同 _run_external）。
    if base_url.endswith("/contents/generations/tasks"):
        submit_url = base_url
        poll_base = base_url
    else:
        sub_path = "v1/video/generations"
        if base_url.endswith("/v1") and sub_path.startswith("v1/"):
            sub_path = sub_path[len("v1/"):]
        submit_url = f"{base_url}/{sub_path}"
        poll_base = f"{base_url}/{sub_path}"
    # 落库前掩码（params._gateway 含明文 key，绝不入库）；upstream_base_url 顶层可查
    # （2026-10-16 飞哥拍板：日志只记上游地址、不记 key，image/video 口径一致）。
    model = params.get("model") or params.get("model_name") or ""
    log_params = {k: v for k, v in params.items() if k != "_gateway"}
    log_params["upstream_base_url"] = base_url
    await cloudstore.request_log_put(
        uid, request_id, "video-gen", "external", model, log_params,
        status="submitted", mode="sync")
    body = _external_video_body(params)
    task = asyncio.create_task(_external_video_and_record(
        uid, request_id, submit_url, poll_base, api_key, body))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return _task_view(request_id, request_id, "video-gen", "sync", "processing", {})


async def _external_video_and_record(uid: int, request_id: str, submit_url: str,
                                     poll_base: str, api_key: str,
                                     body: dict) -> None:
    """后台：提交视频任务 → 轮询至终态 → 落盘视频产物 → 回写请求日志（全程留痕）。"""
    try:
        raw = await na.request_external("POST", submit_url, api_key=api_key, json=body)
    except Exception as e:  # noqa: BLE001 —— 必须吞掉并留痕
        err = _error_record(e, "external_gateway_error", "request", url=submit_url, uid=uid)
        logger.warning("外部网关视频提交失败 uid=%s req=%s url=%s err=%s",
                       uid, request_id, submit_url, err["error"]["message"])
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return
    inner = _normalize_task(_unwrap(raw))
    task_id = inner.get("task_id") if isinstance(inner, dict) else None
    if not task_id:
        # 极少数网关可能同步直出视频：能归一化出产物就按成功处理。
        result = _normalize_sync_result(raw)
        if isinstance(result, dict) and _iter_outputs(result):
            task = {"result": result}
            try:
                task = await _persist_outputs(task, request_id, uid, "video-gen",
                                              request_id=request_id)
            except Exception:  # noqa: BLE001 —— 落盘失败不算生成失败，保留网关 URL
                logger.exception("外部网关视频落盘失败 uid=%s req=%s", uid, request_id)
            await cloudstore.request_log_update(
                request_id, status="succeeded", task_id=request_id,
                result=task.get("result"))
            return
        try:
            snippet = json.dumps(raw, ensure_ascii=False)[:400]
        except Exception:
            snippet = str(raw)[:400]
        upstream_msg = _video_submit_error_message(raw)
        if upstream_msg:
            err = {"error": {
                "message": f"上游拒绝视频任务：{upstream_msg}",
                "type": "external_video_rejected",
                "stage": "submit",
                "detail": snippet,
            }}
        else:
            err = {"error": {
                "message": "视频任务已提交但未返回任务号（task_id），无法跟踪进度，请重试",
                "type": "external_video_no_task_id",
                "stage": "submit",
                "detail": snippet,
            }}
        logger.warning("外部网关视频提交无任务号 uid=%s req=%s url=%s", uid, request_id, submit_url)
        await cloudstore.request_log_update(request_id, status="failed", result=err)
        return

    await cloudstore.request_log_update(request_id, status="processing", task_id=task_id)
    poll_url = f"{poll_base}/{task_id}"
    logger.info("外部网关视频任务已受理 uid=%s req=%s task=%s poll=%s",
                uid, request_id, task_id, poll_url)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _EXTERNAL_VIDEO_POLL_TIMEOUT
    delay, err_streak = 5.0, 0
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        delay = min(delay + 2.0, 15.0)
        try:
            poll_raw = await na.request_external("GET", poll_url, api_key=api_key)
        except Exception as e:  # noqa: BLE001 —— 网络抖动容忍，连续超限才判失败
            err_streak += 1
            logger.warning("外部网关视频轮询失败(%s/%s) uid=%s req=%s err=%s",
                           err_streak, _EXTERNAL_VIDEO_POLL_MAX_ERRORS, uid, request_id, e)
            if err_streak >= _EXTERNAL_VIDEO_POLL_MAX_ERRORS:
                err = _error_record(e, "external_poll_error", "poll", url=poll_url, uid=uid)
                await cloudstore.request_log_update(
                    request_id, status="failed", task_id=task_id, result=err)
                return
            continue
        err_streak = 0
        inner = _unwrap(poll_raw)
        gstatus = (inner.get("status") or "").lower() if isinstance(inner, dict) else ""
        if gstatus in _EXTERNAL_VIDEO_SUCCEEDED:
            urls = _extract_video_urls(inner)
            if not urls:
                err = _no_media_error(poll_raw)
                err["error"]["type"] = "external_video_no_media"
                logger.warning("外部网关视频成功但无产物 uid=%s req=%s task=%s", uid, request_id, task_id)
                await cloudstore.request_log_update(
                    request_id, status="failed", task_id=task_id, result=err)
                return
            result = {"videos": [{"url": u} for u in urls]}
            task = {"result": result}
            try:
                task = await _persist_outputs(task, task_id, uid, "video-gen",
                                              request_id=request_id)
            except Exception:  # noqa: BLE001 —— 落盘失败保留网关原始 URL
                logger.exception("外部网关视频落盘失败 uid=%s req=%s task=%s", uid, request_id, task_id)
            await cloudstore.request_log_update(
                request_id, status="succeeded", task_id=task_id, result=task.get("result"))
            logger.info("外部网关视频生成成功 uid=%s req=%s task=%s", uid, request_id, task_id)
            return
        if gstatus in _EXTERNAL_VIDEO_FAILED:
            err = _video_fail_reason(inner, poll_raw)
            logger.warning("外部网关视频任务失败 uid=%s req=%s task=%s status=%s",
                           uid, request_id, task_id, gstatus)
            await cloudstore.request_log_update(
                request_id, status="failed", task_id=task_id, result=err)
            return
    err = {"error": {
        "message": "视频生成超时（超过 15 分钟未出结果），上游可能仍在处理，请稍后重试",
        "type": "external_video_timeout",
        "stage": "poll",
        "task_id": task_id,
    }}
    await cloudstore.request_log_update(request_id, status="failed", task_id=task_id, result=err)


# ---------------------------------------------------------------------------
# 第三方直连 Provider 分支（multi-angle 等网关未接入的能力）
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 同步型第三方（SenseAudio TTS）：合成秒级返回，无 prediction 可轮询。
# 复用 sync 任务范式：提交即落日志 + 后台直调 + 结果落 BFF media，前端轮询读存储结果。
# ---------------------------------------------------------------------------
async def _submit_thirdparty_sync(uid: int, request_id: str, kind: str, spec: dict, params: dict) -> dict:
    tp = spec.get("tp")
    if tp != "senseaudio":
        raise ValueError(f"unsupported thirdparty sync provider: {tp}")
    if not config.SENSEAUDIO_ENABLED:
        raise NewApiError("TTS 服务未启用（SENSEAUDIO_API_KEY 未配置）", 503)
    model = str(params.get("model") or config.SENSEAUDIO_TTS_MODEL)
    await cloudstore.request_log_put(
        uid, request_id, kind, "thirdparty", model, {**params},
        status="submitted", mode="sync")
    task = asyncio.create_task(_run_tts_sync_safe(uid, request_id, params))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return _task_view(request_id, request_id, kind, "sync", "processing", {})


async def _run_tts_sync_safe(uid: int, request_id: str, params: dict) -> None:
    try:
        await _run_tts_sync(uid, request_id, params)
    except Exception:  # noqa: BLE001 —— 内部已写 failed 状态与原因，此处仅防未捕获告警
        logger.exception("TTS 同步任务后台执行异常 uid=%s req=%s", uid, request_id)


async def _run_tts_sync(uid: int, request_id: str, params: dict) -> None:
    from .thirdparty import senseaudio

    try:
        result = await senseaudio.synthesize(params)
    except Exception as e:  # noqa: BLE001
        await cloudstore.request_log_update(request_id, status="failed", result={
            "error": {"message": str(e), "type": "tts_synthesize_failed"}})
        return
    try:
        info = await cloudstore.media_put(
            uid, "audio", result["mime"], result["audio"], source_request_id=request_id)
    except ValueError as e:  # 配额/大小拦截：上游已计费但产物落不了盘，必须显式留痕
        logger.error("TTS 产物落盘失败 uid=%s req=%s: %s", uid, request_id, e)
        await cloudstore.request_log_update(request_id, status="failed", result={
            "error": {"message": f"音频生成成功但保存失败：{e}", "type": "tts_persist_failed"}})
        return
    audio = {
        "url": info["url"], "mime": info["mime"], "_bffMediaKey": info["media_key"],
        "voiceId": result["voiceId"], "model": result["model"],
        "durationMs": result["durationMs"], "usageChars": result["usageChars"],
    }
    view = {"audio": audio, "bffMedia": [{
        "mediaKey": info["media_key"], "mime": info["mime"], "url": info["url"],
        "bytes": len(result["audio"])}]}
    await cloudstore.request_log_update(request_id, status="succeeded", result=view)


async def _submit_thirdparty(uid: int, request_id: str, kind: str, spec: dict, params: dict) -> dict:
    """直连第三方提交：调对应 tp 适配器拿第三方任务 id，落请求日志后返回 processing 视图。"""
    tp = spec.get("tp")
    if tp == "wavespeed":
        from .thirdparty import wavespeed as ws

        if not config.WAVESPEED_ENABLED:
            raise RuntimeError("WAVESPEED_API_KEY 未配置，第三方能力不可用")
        source = params.get("source_media_key")
        if not source:
            raise ValueError(f"{kind} 需要 source_media_key（源图 BFF media key）")
        try:
            if kind == "multi-angle":
                model = params.get("model") or config.WAVESPEED_MULTIANGLE_MODEL
                tp_task_id = await ws.submit_multi_angle(
                    uid, source,
                    rotate=params.get("rotate", 0), tilt=params.get("tilt", 0),
                    scale=params.get("scale", "medium"),
                    extra_prompt=params.get("prompt", ""), model=model,
                    num_images=int(params.get("num_images", 1)),
                )
            elif kind == "split-layers":
                model = resolve_split_model(params)
                tp_task_id = await ws.submit_split_layers(
                    uid, source,
                    num_layers=int(params.get("num_layers", 4)),
                    prompt=params.get("prompt", ""), model=model,
                    resolution=params.get("resolution"),
                )
            elif kind == "upscale":
                # 高清放大（2026-10-21）：wavespeed-ai/image-upscaler，仅 image 必填。
                # 2026-10-21 晚：透传 options.targetLongEdge → target_resolution（2k/4k/8k），
                # 否则模型恒定 4K 输出，前端选 2048 也一样慢（30~70s 实测）。
                model = params.get("model") or config.WAVESPEED_UPSCALE_MODEL
                tp_task_id = await ws.submit_upscale(uid, source, model=model,
                                                     options=params.get("options") or {})
            else:
                raise ValueError(f"unsupported thirdparty kind: {kind}")
        except Exception:
            await cloudstore.request_log_update(request_id, status="failed")
            raise
        log_params = {**params, "provider": "thirdparty", "model": model}
        await cloudstore.request_log_put(
            uid, request_id, kind, "thirdparty", model, log_params,
            status="submitted", mode="async")
        await cloudstore.request_log_update(request_id, status="processing", task_id=tp_task_id)
        return _task_view(request_id, tp_task_id, kind, "async", "processing",
                          {"status": "processing", "provider": "thirdparty"})
    raise ValueError(f"unsupported thirdparty provider: {tp}")


async def _poll_thirdparty(kind: str, tp_task_id: str) -> "tuple[str, list[str]]":
    """调第三方适配器轮询，返回 (status, image_urls)。"""
    tp = TASK_TYPES.get(kind, {}).get("tp")
    if tp == "wavespeed":
        from .thirdparty import wavespeed as ws

        return await ws.get_status(tp_task_id)
    raise ValueError(f"unsupported thirdparty provider: {tp}")


async def get_task(request_id: str, uid: int, pat: "str | None" = None) -> dict:
    """查询任务（轮询）。

    - sync 任务：结果已落请求日志，直接返回存储的 result（status=succeeded/failed）。
    - async 任务：转发网关查询；succeeded 时把图片产物落 BFF cloud_media 并改写 result。
      网关按 New-Api-User 隔离，越权/不存在返回 404（NewApiError）→ router 原样透传前端。
    - pat：会话用户 PAT（同 submit，供 sk- 轮换时用户自建优先）。
    """
    log = await cloudstore.request_log_get(request_id)
    if not log or log["uid"] != uid:
        raise NewApiError("任务不存在", 404)
    kind, mode, status = log["kind"], log["mode"], log["status"]

    if mode == "sync":
        result = log.get("result")
        return _task_view(request_id, request_id, kind, "sync", status,
                          {"result": result} if result is not None else {})

    # async：可能是网关或第三方，按 provider 分流。
    task_id = log["task_id"]
    if not task_id:
        # 僵尸防线（2026-09-23）：提交时没拿到 task_id 的任务永远无法轮询。
        # 若状态还停在 processing（旧代码遗留 / 异常路径），直接判 failed 终结，
        # 避免前端永远转圈。
        if status == "processing":
            err = {"error": {
                "message": "任务缺少上游任务号（task_id），无法跟踪进度，请重新发起",
                "type": "gateway_async_no_task_id",
            }}
            await cloudstore.request_log_update(request_id, status="failed", result=err)
            return _task_view(request_id, None, kind, "async", "failed", {"result": err})
        return _task_view(request_id, None, kind, "async", status, {})

    if (log.get("provider") or "gateway") == "gateway-async-image":
        # Chatfire 风格异步生图：查询路径/终态判定与统一 tasks 端点不同。
        return await _poll_chatfire_async_image(request_id, log, uid, pat=pat)

    if (log.get("provider") or "gateway") == "thirdparty":
        tp_status, urls = await _poll_thirdparty(kind, task_id)
        if tp_status in ("completed", "succeeded"):
            # 分层任务：每层一个节点，label 带图层序号；其他任务 label 留空。
            images = [
                {"url": u, "label": f"图层 {i + 1}" if kind == "split-layers" else ""}
                for i, u in enumerate(urls)
            ]
            result = {"images": images}
            task = {"result": result}
            if urls:
                task = await _persist_outputs(task, task_id, uid, kind, request_id=request_id)
            await cloudstore.request_log_update(
                request_id, status="succeeded", result=task.get("result"))
            return _task_view(request_id, task_id, kind, "async", "succeeded", task)
        if tp_status in ("failed", "error", "cancelled", "timeout", "deleted"):
            await cloudstore.request_log_update(request_id, status="failed")
            return _task_view(request_id, task_id, kind, "async", "failed", {})
        return _task_view(request_id, task_id, kind, "async", tp_status or "processing", {})

    # gateway async：拉网关最新状态。
    # ⚠️ 轮询同样走 /v1，必须用用户 sk-（PAT 会 401）。
    raw = await _gw_call(
        "GET", f"{TASK_TYPES[kind]['async_path']}/{task_id}", uid, client=_proxy_client(),
        pat=pat)
    task = _normalize_task(_unwrap(raw))
    gstatus = task.get("status")
    if gstatus == "succeeded":
        task = await _persist_outputs(task, task_id, uid, kind, request_id=request_id)
        await cloudstore.request_log_update(request_id, status="succeeded", result=task.get("result"))
    elif gstatus in ("failed", "error"):
        await cloudstore.request_log_update(request_id, status="failed")
    return _task_view(request_id, task_id, kind, "async", gstatus or status, task)


async def cancel_task(request_id: str, uid: int, pat: "str | None" = None) -> dict:
    """取消任务：async 转网关 DELETE / 第三方尽力取消；sync 已即时完成，无需取消。"""
    log = await cloudstore.request_log_get(request_id)
    if not log or log["uid"] != uid:
        raise NewApiError("任务不存在", 404)
    if log["mode"] == "sync":
        raise NewApiError("同步任务已即时完成，无需取消", 400)
    task_id = log["task_id"]
    if task_id and (log.get("provider") or "gateway") == "thirdparty":
        # 第三方尽力取消（不支持则仅标记 cancelled）。
        from .thirdparty import wavespeed as ws

        try:
            await ws.cancel(task_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("第三方取消失败(忽略): %s", e)
        await cloudstore.request_log_update(request_id, status="cancelled")
        return {"cancelled": True}
    if task_id:
        # ⚠️ 2026-09-15 实测：new-api 的 video-router **未注册 DELETE 路由**
        #   （只有 POST /v1/video/generations 与 GET /v1/video/generations/:task_id；
        #     /v1/videos/:id 亦只有 GET/remix）→ DELETE 打过去是 404。
        #   取消语义在网关侧本就不支持，故此处**容忍失败**：
        #   仅记 warning，不回抛，随后照常把 BFF 侧日志标记 cancelled
        #   （前端体验为「已取消」，不会再看到 404 报错）。
        try:
            await _gw_call(
                "DELETE", f"{TASK_TYPES[log['kind']]['async_path']}/{task_id}", uid,
                client=_proxy_client(), pat=pat)
        except Exception as e:  # noqa: BLE001 —— 网关不支持取消，尽力而为
            logger.warning("网关取消任务失败(忽略，网关可能不支持 DELETE): %s", e)
    await cloudstore.request_log_update(request_id, status="cancelled")
    return {"cancelled": True}
