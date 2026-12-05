from __future__ import annotations

import os
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.parsers import DESKTOP_UA, MOBILE_UA, ParseError, parse_share_text
from app.watermark import (
    HAS_CV2,
    PRESET_REGIONS,
    WatermarkError,
    has_ffmpeg,
    process_image_watermark,
    process_video_watermark,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="净印 ClearMark",
    description="免签名苹果快捷指令 & 移动端 PWA 自动去水印服务（支持国内平台无水印解析与本地图片/视频去水印）",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 安全的短时代理令牌表（防止 /api/proxy 被滥用为开放代理）
PROXY_TTL_SECONDS = 1800
_proxy_store: dict[str, dict[str, Any]] = {}


def _cleanup_proxy_store() -> None:
    now = time.time()
    expired = [k for k, v in _proxy_store.items() if v["expires_at"] < now]
    for k in expired:
        _proxy_store.pop(k, None)


def _register_proxy_url(url: str, referer: str, media_type: str, index: int) -> str:
    _cleanup_proxy_store()
    token = secrets.token_urlsafe(12)
    ext = "mp4" if media_type == "video" else "jpg"
    _proxy_store[token] = {
        "url": url,
        "referer": referer,
        "media_type": media_type,
        "filename": f"clearmark_{index + 1}.{ext}",
        "expires_at": time.time() + PROXY_TTL_SECONDS,
    }
    return token


def _verify_api_token(x_api_token: str | None) -> None:
    expected = os.getenv("CLEARMARK_API_TOKEN", "").strip()
    if expected and (x_api_token or "").strip() != expected:
        raise HTTPException(status_code=401, detail="API 访问密钥不正确（X-API-Token）")


class ParseRequest(BaseModel):
    text: str


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "ClearMark",
        "capabilities": {
            "link_parser": ["douyin", "xiaohongshu", "kuaishou", "weibo", "bilibili"],
            "opencv_inpaint": HAS_CV2,
            "ffmpeg_video": has_ffmpeg(),
            "iopaint_ai": bool(os.getenv("IOPAINT_URL", "").strip()),
            "upstream_fallback": bool(os.getenv("UPSTREAM_PARSE_API", "").strip()),
        },
        "presets": list(PRESET_REGIONS.keys()),
    }


@app.post("/api/parse")
async def api_parse(
    request: Request,
    body: ParseRequest | None = None,
    text: str | None = Form(default=None),
    x_api_token: str | None = Header(default=None),
) -> JSONResponse:
    """
    同时支持 JSON (`{"text": "..."}`) 与表单 (`text=...`) 提交，
    极度适配苹果「快捷指令」的“获取 URL 内容”积木。
    """
    _verify_api_token(x_api_token)
    raw_text = (body.text if body else None) or text
    if not raw_text:
        try:
            json_data = await request.json()
            if isinstance(json_data, dict):
                raw_text = str(json_data.get("text") or json_data.get("url") or "")
        except Exception:
            raw_text = ""

    if not raw_text or not raw_text.strip():
        raise HTTPException(status_code=400, detail="请传入包含分享链接的文本（字段名：text）")

    try:
        result = await parse_share_text(raw_text)
    except ParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    base_url = str(request.base_url).rstrip("/")
    # 兼容反向代理（如 Render / Nginx / Cloudflare）传递的 HTTPS 协议头
    forwarded_proto = request.headers.get("x-forwarded-proto")
    if forwarded_proto == "https" and base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://") :]

    download_urls: list[str] = []
    for idx, media_url in enumerate(result.raw_urls):
        token = _register_proxy_url(media_url, result.referer, result.media_type, idx)
        download_urls.append(f"{base_url}/api/proxy/{token}")

    return JSONResponse(
        {
            "ok": True,
            "platform": result.platform,
            "platform_name": result.platform_name,
            "title": result.title,
            "author": result.author,
            "media_type": result.media_type,
            "count": len(download_urls),
            "download_urls": download_urls,
            "raw_urls": result.raw_urls,
            "cover_url": result.cover_url,
            "source_url": result.source_url,
        }
    )


@app.get("/api/proxy/{token}")
async def api_proxy(token: str) -> StreamingResponse:
    """带平台 Referer 的安全媒体代理下载，彻底解决苹果快捷指令直接下载视频/图集 403 问题"""
    _cleanup_proxy_store()
    entry = _proxy_store.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="下载链接已过期，请重新解析。")

    headers = {
        "User-Agent": MOBILE_UA if "douyin" in entry["url"] else DESKTOP_UA,
    }
    if entry.get("referer"):
        headers["Referer"] = entry["referer"]

    client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True)
    req = client.build_request("GET", entry["url"], headers=headers)
    upstream = await client.send(req, stream=True)

    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"源站下载失败（HTTP {upstream.status_code}）")

    content_type = upstream.headers.get(
        "content-type",
        "video/mp4" if entry["media_type"] == "video" else "image/jpeg",
    )

    async def stream_generator():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    resp_headers = {
        "Content-Disposition": f'inline; filename="{entry["filename"]}"',
        "Cache-Control": "private, max-age=600",
    }
    if "content-length" in upstream.headers:
        resp_headers["Content-Length"] = upstream.headers["content-length"]

    return StreamingResponse(stream_generator(), media_type=content_type, headers=resp_headers)


@app.post("/api/remove-image-watermark")
async def api_remove_image_watermark(
    file: UploadFile = File(...),
    mode: str = Form(default="inpaint"),
    preset: str = Form(default="bottom_right"),
    x: float | None = Form(default=None),
    y: float | None = Form(default=None),
    w: float | None = Form(default=None),
    h: float | None = Form(default=None),
    x_api_token: str | None = Header(default=None),
) -> Response:
    """上传图片 -> 直接返回去水印后的 PNG 二进制数据（快捷指令一步存相册）"""
    _verify_api_token(x_api_token)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传的图片为空。")
    if len(data) > 35 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="图片大小超过 35MB 限制。")

    try:
        out_bytes, media_type = await process_image_watermark(
            image_bytes=data,
            mode=mode,
            preset=preset,
            x=x,
            y=y,
            w=w,
            h=h,
        )
    except WatermarkError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return Response(
        content=out_bytes,
        media_type=media_type,
        headers={"Content-Disposition": 'inline; filename="clearmark_clean.png"'},
    )


@app.post("/api/remove-video-watermark")
async def api_remove_video_watermark(
    file: UploadFile = File(...),
    mode: str = Form(default="delogo"),
    preset: str = Form(default="bottom_right"),
    x: float | None = Form(default=None),
    y: float | None = Form(default=None),
    w: float | None = Form(default=None),
    h: float | None = Form(default=None),
    x_api_token: str | None = Header(default=None),
) -> Response:
    """上传视频 -> FFmpeg 去水印 -> 直接返回 MP4 二进制数据（快捷指令一步存相册）"""
    _verify_api_token(x_api_token)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传的视频为空。")
    if len(data) > 150 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="视频大小超过 150MB 限制。")

    try:
        out_bytes = process_video_watermark(
            video_bytes=data,
            filename=file.filename or "input.mp4",
            mode=mode,
            preset=preset,
            x=x,
            y=y,
            w=w,
            h=h,
        )
    except WatermarkError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return Response(
        content=out_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": 'inline; filename="clearmark_clean.mp4"'},
    )


@app.post("/api/remove-media-watermark")
async def api_remove_media_watermark(
    file: UploadFile = File(...),
    image_mode: str = Form(default="inpaint"),
    video_mode: str = Form(default="delogo"),
    preset: str = Form(default="bottom_right"),
    x: float | None = Form(default=None),
    y: float | None = Form(default=None),
    w: float | None = Form(default=None),
    h: float | None = Form(default=None),
    x_api_token: str | None = Header(default=None),
) -> Response:
    """
    统一媒体去水印入口（专为苹果快捷指令优化）：
    自动识别上传文件是图片还是视频，分别执行对应去水印算法并直接返回处理后的媒体文件。
    """
    _verify_api_token(x_api_token)
    ctype = (file.content_type or "").lower()
    fname = (file.filename or "").lower()
    video_exts = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi")

    is_video = ctype.startswith("video/") or fname.endswith(video_exts)
    if is_video:
        return await api_remove_video_watermark(
            file=file,
            mode=video_mode,
            preset=preset,
            x=x,
            y=y,
            w=w,
            h=h,
            x_api_token=x_api_token,
        )
    return await api_remove_image_watermark(
        file=file,
        mode=image_mode,
        preset=preset,
        x=x,
        y=y,
        w=w,
        h=h,
        x_api_token=x_api_token,
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
