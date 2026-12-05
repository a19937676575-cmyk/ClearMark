from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Literal

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

try:
    import cv2  # type: ignore

    HAS_CV2 = True
except Exception:
    HAS_CV2 = False


ImageMode = Literal["inpaint", "blur", "crop", "ai"]
VideoMode = Literal["delogo", "blur", "crop"]


@dataclass(frozen=True)
class NormalizedRect:
    """以左上角为原点的归一化矩形（0.0 ~ 1.0）"""

    x: float
    y: float
    w: float
    h: float

    def clamped(self) -> "NormalizedRect":
        cx = max(0.0, min(0.95, float(self.x)))
        cy = max(0.0, min(0.95, float(self.y)))
        cw = max(0.02, min(1.0 - cx, float(self.w)))
        ch = max(0.02, min(1.0 - cy, float(self.h)))
        return NormalizedRect(cx, cy, cw, ch)

    def to_pixels(self, width: int, height: int) -> tuple[int, int, int, int]:
        r = self.clamped()
        px = max(0, min(width - 2, int(round(r.x * width))))
        py = max(0, min(height - 2, int(round(r.y * height))))
        pw = max(2, min(width - px, int(round(r.w * width))))
        ph = max(2, min(height - py, int(round(r.h * height))))
        return px, py, pw, ph


PRESET_REGIONS: dict[str, NormalizedRect] = {
    "bottom_right": NormalizedRect(0.62, 0.88, 0.36, 0.10),
    "bottom_center": NormalizedRect(0.25, 0.89, 0.50, 0.09),
    "bottom_strip": NormalizedRect(0.00, 0.88, 1.00, 0.12),
    "top_right": NormalizedRect(0.66, 0.02, 0.32, 0.10),
    "top_left": NormalizedRect(0.02, 0.02, 0.34, 0.10),
    "top_strip": NormalizedRect(0.00, 0.00, 1.00, 0.12),
}


class WatermarkError(Exception):
    """本地图片/视频去水印异常"""


def resolve_region(
    preset: str = "bottom_right",
    x: float | None = None,
    y: float | None = None,
    w: float | None = None,
    h: float | None = None,
) -> NormalizedRect:
    if x is not None and y is not None and w is not None and h is not None:
        return NormalizedRect(x, y, w, h).clamped()
    return PRESET_REGIONS.get(preset, PRESET_REGIONS["bottom_right"])


def _compute_crop_box(px: int, py: int, pw: int, ph: int, width: int, height: int) -> tuple[int, int, int, int]:
    """根据水印位置计算保留最大面积的裁切区域 (left, top, right, bottom)"""
    candidates = [
        ("top_keep", (0, 0, width, max(2, py))),  # 裁掉底部
        ("bottom_keep", (0, min(height - 2, py + ph), width, height)),  # 裁掉顶部
        ("left_keep", (0, 0, max(2, px), height)),  # 裁掉右侧
        ("right_keep", (min(width - 2, px + pw), 0, width, height)),  # 裁掉左侧
    ]
    best_box = (0, 0, width, max(2, py))
    best_area = -1
    for _, box in candidates:
        bw = box[2] - box[0]
        bh = box[3] - box[1]
        if bw >= 32 and bh >= 32 and bw * bh > best_area:
            best_area = bw * bh
            best_box = box
    return best_box


def _pillow_edge_inpaint(img: Image.Image, px: int, py: int, pw: int, ph: int) -> Image.Image:
    """纯 Pillow + NumPy 周边环带双线性插值修补（无 OpenCV 时的优雅降级）"""
    arr = np.array(img, dtype=np.float32)
    h, w, _ = arr.shape
    x1, y1 = px, py
    x2, y2 = min(w, px + pw), min(h, py + ph)
    rw, rh = max(1, x2 - x1), max(1, y2 - y1)

    top_row = arr[max(0, y1 - 1), x1:x2]
    bottom_row = arr[min(h - 1, y2), x1:x2]
    left_col = arr[y1:y2, max(0, x1 - 1)]
    right_col = arr[y1:y2, min(w - 1, x2)]

    ty = np.linspace(0.0, 1.0, rh, dtype=np.float32)[:, None, None]
    tx = np.linspace(0.0, 1.0, rw, dtype=np.float32)[None, :, None]

    vert = top_row[None, :, :] * (1.0 - ty) + bottom_row[None, :, :] * ty
    horiz = left_col[:, None, :] * (1.0 - tx) + right_col[:, None, :] * tx

    # 如果贴近底部/顶部或左右边，则加大对应可用方向的权重
    w_vert = 0.5
    w_horiz = 0.5
    if y2 >= h - 2 or y1 <= 1:
        w_vert, w_horiz = 0.25, 0.75
    elif x2 >= w - 2 or x1 <= 1:
        w_vert, w_horiz = 0.75, 0.25

    filled = np.clip(vert * w_vert + horiz * w_horiz, 0, 255).astype(np.uint8)
    patch = Image.fromarray(filled).filter(ImageFilter.GaussianBlur(radius=2.0))

    result = img.copy()
    mask = Image.new("L", (rw, rh), 255)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=1.5))
    result.paste(patch, (x1, y1), mask)
    return result


def _opencv_inpaint(img: Image.Image, px: int, py: int, pw: int, ph: int) -> Image.Image:
    """使用 OpenCV Telea 算法对水印区域进行结构连续性修复"""
    rgb = np.array(img)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]

    mask = np.zeros((h, w), dtype=np.uint8)
    # 适度外扩 2px 以覆盖水印抗锯齿半透明边缘
    pad = 2
    mx1 = max(0, px - pad)
    my1 = max(0, py - pad)
    mx2 = min(w, px + pw + pad)
    my2 = min(h, py + ph + pad)
    mask[my1:my2, mx1:mx2] = 255

    radius = max(3, min(12, int(min(pw, ph) * 0.15)))
    repaired_bgr = cv2.inpaint(bgr, mask, radius, cv2.INPAINT_TELEA)
    repaired_rgb = cv2.cvtColor(repaired_bgr, cv2.COLOR_BGR2RGB)
    return Image.fromarray(repaired_rgb)


def _blur_patch(img: Image.Image, px: int, py: int, pw: int, ph: int) -> Image.Image:
    result = img.copy()
    blur_radius = max(6.0, min(28.0, min(pw, ph) * 0.35))
    blurred_full = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    mask = Image.new("L", img.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rectangle([px, py, px + pw, py + ph], fill=255)
    feather = max(3.0, min(12.0, min(pw, ph) * 0.12))
    mask = mask.filter(ImageFilter.GaussianBlur(radius=feather))

    result.paste(blurred_full, (0, 0), mask)
    return result


async def _iopaint_inpaint(img: Image.Image, px: int, py: int, pw: int, ph: int) -> Image.Image | None:
    """可选：转发给自建开源 IOPaint (LaMa) AI 去水印服务"""
    iopaint_url = os.getenv("IOPAINT_URL", "").strip().rstrip("/")
    if not iopaint_url:
        return None

    import base64

    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    mask = Image.new("L", img.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rectangle([px, py, px + pw, py + ph], fill=255)
    mask_buf = io.BytesIO()
    mask.save(mask_buf, format="PNG")

    payload = {
        "image": base64.b64encode(img_buf.getvalue()).decode("ascii"),
        "mask": base64.b64encode(mask_buf.getvalue()).decode("ascii"),
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        resp = await client.post(f"{iopaint_url}/api/v1/inpaint", json=payload)
        resp.raise_for_status()
        return Image.open(io.BytesIO(resp.content)).convert("RGB")


async def process_image_watermark(
    image_bytes: bytes,
    mode: str = "inpaint",
    preset: str = "bottom_right",
    x: float | None = None,
    y: float | None = None,
    w: float | None = None,
    h: float | None = None,
) -> tuple[bytes, str]:
    """处理本地图片去水印，返回 (输出字节, media_type)"""
    try:
        raw_img = Image.open(io.BytesIO(image_bytes))
        img = ImageOps.exif_transpose(raw_img).convert("RGB")
    except Exception as exc:
        raise WatermarkError(f"无法读取图片文件：{exc}")

    width, height = img.size
    region = resolve_region(preset=preset, x=x, y=y, w=w, h=h)
    px, py, pw, ph = region.to_pixels(width, height)

    mode_lower = (mode or "inpaint").lower()
    if mode_lower == "crop":
        crop_box = _compute_crop_box(px, py, pw, ph, width, height)
        out_img = img.crop(crop_box)
    elif mode_lower == "blur":
        out_img = _blur_patch(img, px, py, pw, ph)
    elif mode_lower == "ai":
        ai_img = None
        try:
            ai_img = await _iopaint_inpaint(img, px, py, pw, ph)
        except Exception:
            ai_img = None
        if ai_img is not None:
            out_img = ai_img
        else:
            out_img = _opencv_inpaint(img, px, py, pw, ph) if HAS_CV2 else _pillow_edge_inpaint(img, px, py, pw, ph)
    else:
        out_img = _opencv_inpaint(img, px, py, pw, ph) if HAS_CV2 else _pillow_edge_inpaint(img, px, py, pw, ph)

    out_buf = io.BytesIO()
    out_img.save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue(), "image/png"


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe_video_size(video_path: str) -> tuple[int, int]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height:stream_tags=rotate",
        "-of",
        "json",
        video_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise WatermarkError(f"无法读取视频分辨率：{proc.stderr.strip()}")
    import json

    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams") or []
    if not streams:
        raise WatermarkError("视频文件中未找到有效的视频轨道。")
    st = streams[0]
    w, h = int(st.get("width", 0)), int(st.get("height", 0))
    rotate = int((st.get("tags") or {}).get("rotate", 0))
    if abs(rotate) in (90, 270):
        w, h = h, w
    if w <= 0 or h <= 0:
        raise WatermarkError("视频尺寸无效。")
    return w, h


def process_video_watermark(
    video_bytes: bytes,
    filename: str = "input.mp4",
    mode: str = "delogo",
    preset: str = "bottom_right",
    x: float | None = None,
    y: float | None = None,
    w: float | None = None,
    h: float | None = None,
) -> bytes:
    """使用 FFmpeg 对本地视频执行 delogo / blur / crop 去水印，返回 MP4 字节流"""
    if not has_ffmpeg():
        raise WatermarkError(
            "当前服务器未安装 FFmpeg。若在 Windows 本地运行，请先执行 `winget install Gyan.FFmpeg` 后重启终端；"
            "若使用本项目 Dockerfile 云端部署，已自动内置 FFmpeg。"
        )

    suffix = os.path.splitext(filename or "input.mp4")[1] or ".mp4"
    with tempfile.TemporaryDirectory(prefix="clearmark_vid_") as tmpdir:
        in_path = os.path.join(tmpdir, f"in{suffix}")
        out_path = os.path.join(tmpdir, "out.mp4")
        with open(in_path, "wb") as f:
            f.write(video_bytes)

        vid_w, vid_h = _probe_video_size(in_path)
        region = resolve_region(preset=preset, x=x, y=y, w=w, h=h)
        px, py, pw, ph = region.to_pixels(vid_w, vid_h)

        mode_lower = (mode or "delogo").lower()
        if mode_lower == "crop":
            left, top, right, bottom = _compute_crop_box(px, py, pw, ph, vid_w, vid_h)
            cw = max(2, (right - left) & ~1)
            ch = max(2, (bottom - top) & ~1)
            vf_args = ["-vf", f"crop={cw}:{ch}:{left}:{top}"]
        elif mode_lower == "blur":
            # 防止 boxblur 半径超过裁片一半
            luma_r = max(2, min(20, min(pw, ph) // 4))
            chroma_r = max(1, luma_r // 2)
            filter_complex = (
                f"[0:v]split[base][wm];"
                f"[wm]crop={pw}:{ph}:{px}:{py},boxblur={luma_r}:{chroma_r}[blurred];"
                f"[base][blurred]overlay={px}:{py}[vout]"
            )
            vf_args = ["-filter_complex", filter_complex, "-map", "[vout]", "-map", "0:a?"]
        else:
            # FFmpeg delogo 要求水印框不能贴死四条边界，必须距边缘留出 >= 2px 安全余量
            dx = max(2, min(vid_w - 6, px))
            dy = max(2, min(vid_h - 6, py))
            dw = max(4, min(vid_w - dx - 2, pw))
            dh = max(4, min(vid_h - dy - 2, ph))
            vf_args = ["-vf", f"delogo=x={dx}:y={dy}:w={dw}:h={dh}:show=0"]

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            in_path,
            *vf_args,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not os.path.exists(out_path):
            err_tail = (proc.stderr or "").strip()[-400:]
            raise WatermarkError(f"FFmpeg 视频处理失败：{err_tail}")

        with open(out_path, "rb") as f:
            return f.read()
