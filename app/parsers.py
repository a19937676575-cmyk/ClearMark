from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote

import httpx

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

PLATFORM_NAMES: dict[str, str] = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "weibo": "微博",
    "bilibili": "哔哩哔哩",
    "unknown": "通用链接",
}

PLATFORM_REFERERS: dict[str, str] = {
    "douyin": "https://www.douyin.com/",
    "xiaohongshu": "https://www.xiaohongshu.com/",
    "kuaishou": "https://www.kuaishou.com/",
    "weibo": "https://weibo.com/",
    "bilibili": "https://www.bilibili.com/",
    "unknown": "",
}

URL_PATTERN = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")
BV_PATTERN = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
TRAILING_PUNCT = set("，。！？）】》\"'”’、；：")


@dataclass
class ParseResult:
    platform: str
    title: str
    author: str = ""
    media_type: str = "video"  # "video" | "images"
    raw_urls: list[str] = field(default_factory=list)
    cover_url: str = ""
    source_url: str = ""
    referer: str = ""

    @property
    def platform_name(self) -> str:
        return PLATFORM_NAMES.get(self.platform, "通用链接")


class ParseError(Exception):
    """链接解析异常"""


def extract_url(text: str) -> str | None:
    """从任意中文分享文案中提取第一个有效 URL（也支持单独传入 B站 BV 号）"""
    if not text:
        return None
    cleaned = text.strip()
    match = URL_PATTERN.search(cleaned)
    if match:
        url = match.group(0)
        while url and url[-1] in TRAILING_PUNCT:
            url = url[:-1]
        return url

    bv = BV_PATTERN.search(cleaned)
    if bv:
        return f"https://www.bilibili.com/video/{bv.group(1)}"

    return None


def detect_platform(url: str) -> str:
    lower = url.lower()
    if "douyin.com" in lower or "iesdouyin.com" in lower:
        return "douyin"
    if "xiaohongshu.com" in lower or "xhslink.com" in lower:
        return "xiaohongshu"
    if "kuaishou.com" in lower or "chenzhongtech.com" in lower or "gifshow.com" in lower:
        return "kuaishou"
    if "weibo.com" in lower or "weibo.cn" in lower or "t.cn" in lower:
        return "weibo"
    if "bilibili.com" in lower or "b23.tv" in lower or BV_PATTERN.search(url):
        return "bilibili"
    return "unknown"


def _normalize_url(url: str) -> str:
    if not url:
        return ""
    u = url.strip().replace("\\u002F", "/").replace("\\/", "/")
    if u.startswith("//"):
        return "https:" + u
    return u


def _extract_balanced_json(html: str, marker: str) -> Any | None:
    """从 HTML 中的 JS 赋值语句安全提取完整 JSON 对象"""
    idx = html.find(marker)
    if idx == -1:
        return None
    start = html.find("{", idx + len(marker))
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(html)):
        ch = html[pos]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    raw = html[start : pos + 1]
                    # 兼容小红书等页面中的 undefined 字面量
                    raw = re.sub(r":\s*undefined\b", ": null", raw)
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError:
                        return None
    return None


async def _resolve_redirect(client: httpx.AsyncClient, url: str, ua: str = MOBILE_UA) -> tuple[str, str]:
    resp = await client.get(url, headers={"User-Agent": ua}, follow_redirects=True)
    return str(resp.url), resp.text


async def _parse_douyin(client: httpx.AsyncClient, url: str) -> ParseResult:
    final_url, _ = await _resolve_redirect(client, url, MOBILE_UA)
    item_id_match = re.search(r"/(?:video|note|slides)/(\d+)", final_url)
    if not item_id_match:
        item_id_match = re.search(r"modal_id=(\d+)", final_url)
    if not item_id_match:
        raise ParseError("未能从抖音链接中识别作品 ID，请确认复制的是完整的抖音分享链接。")

    aweme_id = item_id_match.group(1)
    share_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    resp = await client.get(
        share_url,
        headers={
            "User-Agent": MOBILE_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        follow_redirects=True,
    )
    html = resp.text
    router_data = _extract_balanced_json(html, "window._ROUTER_DATA")
    if not router_data:
        raise ParseError("抖音分享页未返回作品数据（可能触发临时风控，建议配置 UPSTREAM_PARSE_API 兜底）。")

    loader_data = router_data.get("loaderData", {})
    item_info: dict[str, Any] | None = None
    for value in loader_data.values():
        if isinstance(value, dict):
            video_res = value.get("videoInfoRes") or value.get("noteInfoRes")
            if isinstance(video_res, dict):
                item_list = video_res.get("item_list") or []
                if item_list and isinstance(item_list[0], dict):
                    item_info = item_list[0]
                    break

    if not item_info:
        raise ParseError("未能在抖音页面中找到视频或图集信息，该作品可能已被删除或设为私密。")

    title = (item_info.get("desc") or "抖音无水印作品").strip()
    author = (item_info.get("author") or {}).get("nickname", "")

    # 优先检查是否为图文/图集作品
    images = item_info.get("images") or []
    image_urls: list[str] = []
    for img in images:
        if isinstance(img, dict):
            urls = img.get("url_list") or []
            if urls:
                image_urls.append(_normalize_url(urls[-1]))

    if image_urls:
        return ParseResult(
            platform="douyin",
            title=title,
            author=author,
            media_type="images",
            raw_urls=image_urls,
            cover_url=image_urls[0],
            source_url=final_url,
            referer=PLATFORM_REFERERS["douyin"],
        )

    # 视频作品：将 playwm 替换为无水印 play
    video_info = item_info.get("video") or {}
    play_addr = video_info.get("play_addr") or {}
    url_list = play_addr.get("url_list") or []
    cover_list = (video_info.get("cover") or {}).get("url_list") or []
    cover_url = _normalize_url(cover_list[0]) if cover_list else ""

    if not url_list:
        raise ParseError("未找到抖音视频播放地址。")

    no_wm_url = _normalize_url(url_list[0]).replace("playwm", "play")
    return ParseResult(
        platform="douyin",
        title=title,
        author=author,
        media_type="video",
        raw_urls=[no_wm_url],
        cover_url=cover_url,
        source_url=final_url,
        referer=PLATFORM_REFERERS["douyin"],
    )


async def _parse_xiaohongshu(client: httpx.AsyncClient, url: str) -> ParseResult:
    final_url, html = await _resolve_redirect(client, url, DESKTOP_UA)
    if "window.__INITIAL_STATE__" not in html:
        # 尝试用移动端 UA 再拉一次
        resp = await client.get(
            final_url,
            headers={
                "User-Agent": MOBILE_UA,
                "Referer": "https://www.xiaohongshu.com/",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            follow_redirects=True,
        )
        html = resp.text

    state = _extract_balanced_json(html, "window.__INITIAL_STATE__")
    note_data: dict[str, Any] | None = None

    if isinstance(state, dict):
        note_section = state.get("note") or {}
        detail_map = note_section.get("noteDetailMap") or {}
        for entry in detail_map.values():
            if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                note_data = entry["note"]
                break
        if not note_data and isinstance(note_section.get("note"), dict):
            note_data = note_section["note"]

    if not note_data:
        # 兜底：从 og:image / og:video meta 提取基础资源
        og_videos = re.findall(r'<meta[^>]+property=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']', html)
        og_images = re.findall(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html)
        title_match = re.search(r"<title>(.*?)</title>", html, re.S)
        title = title_match.group(1).strip() if title_match else "小红书作品"
        if og_videos:
            return ParseResult(
                platform="xiaohongshu",
                title=title,
                media_type="video",
                raw_urls=[_normalize_url(og_videos[0])],
                cover_url=_normalize_url(og_images[0]) if og_images else "",
                source_url=final_url,
                referer=PLATFORM_REFERERS["xiaohongshu"],
            )
        if og_images:
            clean_imgs = [_normalize_url(u) for u in dict.fromkeys(og_images)]
            return ParseResult(
                platform="xiaohongshu",
                title=title,
                media_type="images",
                raw_urls=clean_imgs,
                cover_url=clean_imgs[0],
                source_url=final_url,
                referer=PLATFORM_REFERERS["xiaohongshu"],
            )
        raise ParseError("小红书页面未返回笔记数据（可能触发验证码风控，可配置 UPSTREAM_PARSE_API 或改用本地图片/视频去水印）。")

    title = (note_data.get("title") or note_data.get("desc") or "小红书无水印笔记").strip()
    author = (note_data.get("user") or {}).get("nickname", "")

    # 优先检查视频笔记
    video = note_data.get("video") or {}
    media = video.get("media") or {}
    stream = media.get("stream") or {}
    video_candidates: list[str] = []
    for codec in ("h264", "h265", "av1"):
        for item in stream.get(codec) or []:
            if isinstance(item, dict):
                master = item.get("masterUrl")
                if master:
                    video_candidates.append(_normalize_url(master))
                for backup in item.get("backupUrls") or []:
                    video_candidates.append(_normalize_url(backup))

    if not video_candidates:
        origin_key = (video.get("consumer") or {}).get("originVideoKey")
        if origin_key:
            video_candidates.append(f"https://sns-video-bd.xhscdn.com/{origin_key}")

    if video_candidates:
        return ParseResult(
            platform="xiaohongshu",
            title=title,
            author=author,
            media_type="video",
            raw_urls=[video_candidates[0]],
            source_url=final_url,
            referer=PLATFORM_REFERERS["xiaohongshu"],
        )

    # 图集笔记
    image_urls: list[str] = []
    for img in note_data.get("imageList") or []:
        if not isinstance(img, dict):
            continue
        url_candidate = img.get("urlDefault") or img.get("urlPre") or img.get("url") or ""
        info_list = img.get("infoList") or []
        for info in info_list:
            if isinstance(info, dict) and info.get("imageScene") in ("WB_DFT", "CRD_WM_WEBP", ""):
                if info.get("url"):
                    url_candidate = info["url"]
                    break
        if url_candidate:
            u = _normalize_url(url_candidate)
            # 去掉小红书常见的图片水印处理参数，尽量获取无水印高清图
            u = re.sub(r"!nd_.*$", "!nd_dft_wlteh_jpg_3", u)
            image_urls.append(u)

    if not image_urls:
        raise ParseError("未在小红书笔记中找到可下载的图片或视频。")

    return ParseResult(
        platform="xiaohongshu",
        title=title,
        author=author,
        media_type="images",
        raw_urls=list(dict.fromkeys(image_urls)),
        cover_url=image_urls[0],
        source_url=final_url,
        referer=PLATFORM_REFERERS["xiaohongshu"],
    )


async def _parse_kuaishou(client: httpx.AsyncClient, url: str) -> ParseResult:
    final_url, html = await _resolve_redirect(client, url, MOBILE_UA)

    page_data = _extract_balanced_json(html, "window.pageData")
    if isinstance(page_data, dict):
        video = page_data.get("video") or {}
        title = (video.get("caption") or "快手无水印作品").strip()
        author = (page_data.get("user") or {}).get("name", "")
        src_no_mark = video.get("srcNoMark")
        if src_no_mark:
            return ParseResult(
                platform="kuaishou",
                title=title,
                author=author,
                media_type="video",
                raw_urls=[_normalize_url(src_no_mark)],
                cover_url=_normalize_url(video.get("poster", "")),
                source_url=final_url,
                referer=PLATFORM_REFERERS["kuaishou"],
            )

        # 图集检查
        images = video.get("images") or []
        if images:
            cdn = (page_data.get("rawPhoto") or {}).get("ext_params", {}).get("atlas", {}).get("cdn", ["tx2.a.kwimgs.com"])
            host = cdn[0] if isinstance(cdn, list) and cdn else "tx2.a.kwimgs.com"
            img_urls: list[str] = []
            for img in images:
                if isinstance(img, dict) and img.get("path"):
                    path = img["path"]
                    img_urls.append(path if path.startswith("http") else f"https://{host}{path}")
                elif isinstance(img, str):
                    img_urls.append(img if img.startswith("http") else f"https://{host}{img}")
            if img_urls:
                return ParseResult(
                    platform="kuaishou",
                    title=title,
                    author=author,
                    media_type="images",
                    raw_urls=img_urls,
                    cover_url=img_urls[0],
                    source_url=final_url,
                    referer=PLATFORM_REFERERS["kuaishou"],
                )

    # 正则兜底查找无水印直链
    src_match = re.search(r'"srcNoMark"\s*:\s*"([^"]+)"', html)
    if src_match:
        return ParseResult(
            platform="kuaishou",
            title="快手无水印视频",
            media_type="video",
            raw_urls=[_normalize_url(src_match.group(1))],
            source_url=final_url,
            referer=PLATFORM_REFERERS["kuaishou"],
        )

    raise ParseError("快手页面未返回可解析的无水印资源（可能触发滑块风控，可配置 UPSTREAM_PARSE_API 兜底）。")


async def _parse_weibo(client: httpx.AsyncClient, url: str) -> ParseResult:
    final_url, _ = await _resolve_redirect(client, url, MOBILE_UA)

    mid_match = re.search(r"/(?:detail|status)/([0-9A-Za-z]+)", final_url)
    if not mid_match:
        mid_match = re.search(r"weibo\.com/\d+/([0-9A-Za-z]+)", final_url)
    if not mid_match:
        raise ParseError("未能识别微博帖子 ID，请复制具体微博详情页链接。")

    post_id = mid_match.group(1)
    api_url = f"https://m.weibo.cn/statuses/show?id={quote(post_id)}"
    resp = await client.get(
        api_url,
        headers={
            "User-Agent": MOBILE_UA,
            "Referer": "https://m.weibo.cn/",
            "X-Requested-With": "XMLHttpRequest",
        },
        follow_redirects=True,
    )
    payload = resp.json()
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ParseError("微博接口未返回帖子详情（该微博可能需要登录查看或已删除）。")

    raw_text = re.sub(r"<[^>]+>", "", data.get("text") or "").strip()
    title = (raw_text[:60] + ("..." if len(raw_text) > 60 else "")) or "微博无水印作品"
    author = (data.get("user") or {}).get("screen_name", "")

    # 视频检查
    page_info = data.get("page_info") or {}
    if page_info.get("type") == "video":
        urls_dict = page_info.get("urls") or {}
        media_info = page_info.get("media_info") or {}
        video_url = (
            urls_dict.get("mp4_1080p_mp4")
            or urls_dict.get("mp4_720p_mp4")
            or urls_dict.get("mp4_hd_mp4")
            or media_info.get("stream_url_hd")
            or media_info.get("stream_url")
            or ""
        )
        if video_url:
            cover = _normalize_url((page_info.get("page_pic") or {}).get("url", ""))
            return ParseResult(
                platform="weibo",
                title=title,
                author=author,
                media_type="video",
                raw_urls=[_normalize_url(video_url)],
                cover_url=cover,
                source_url=final_url,
                referer=PLATFORM_REFERERS["weibo"],
            )

    # 原图检查
    pics = data.get("pics") or []
    pic_urls: list[str] = []
    for pic in pics:
        if isinstance(pic, dict):
            large = (pic.get("large") or {}).get("url") or pic.get("url")
            if large:
                pic_urls.append(_normalize_url(large))

    if pic_urls:
        return ParseResult(
            platform="weibo",
            title=title,
            author=author,
            media_type="images",
            raw_urls=pic_urls,
            cover_url=pic_urls[0],
            source_url=final_url,
            referer=PLATFORM_REFERERS["weibo"],
        )

    raise ParseError("该微博中未包含可下载的图片或视频。")


async def _parse_bilibili(client: httpx.AsyncClient, url: str) -> ParseResult:
    final_url = url
    if "b23.tv" in url.lower():
        final_url, _ = await _resolve_redirect(client, url, DESKTOP_UA)

    bv_match = BV_PATTERN.search(final_url)
    if not bv_match:
        raise ParseError("未能从 B站 链接中提取 BV 号，请复制视频分享链接。")

    bvid = bv_match.group(1)
    headers = {
        "User-Agent": DESKTOP_UA,
        "Referer": "https://www.bilibili.com/",
    }
    view_resp = await client.get(
        f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
        headers=headers,
    )
    view_json = view_resp.json()
    if view_json.get("code") != 0 or not isinstance(view_json.get("data"), dict):
        raise ParseError(f"B站视频信息获取失败：{view_json.get('message', '未知错误')}")

    vdata = view_json["data"]
    cid = vdata.get("cid")
    title = vdata.get("title") or f"B站视频 {bvid}"
    author = (vdata.get("owner") or {}).get("name", "")
    cover = _normalize_url(vdata.get("pic", ""))

    # 请求含音视频合并的 MP4 直链（直接兼容 iOS 系统相册保存与播放）
    play_resp = await client.get(
        f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&qn=80&fnval=1&platform=html5&high_quality=1",
        headers=headers,
    )
    play_json = play_resp.json()
    durl = (play_json.get("data") or {}).get("durl") or []
    if not durl or not durl[0].get("url"):
        raise ParseError("未能获取到 B站 MP4 视频流地址（部分番剧/大会员专享内容不支持直接解析）。")

    return ParseResult(
        platform="bilibili",
        title=title,
        author=author,
        media_type="video",
        raw_urls=[_normalize_url(durl[0]["url"])],
        cover_url=cover,
        source_url=final_url,
        referer=PLATFORM_REFERERS["bilibili"],
    )


async def _parse_via_upstream(client: httpx.AsyncClient, url: str, platform: str) -> ParseResult | None:
    """可选的上游第三方解析 API 兜底（通过环境变量 UPSTREAM_PARSE_API 配置）"""
    upstream = os.getenv("UPSTREAM_PARSE_API", "").strip()
    if not upstream:
        return None

    target = upstream.replace("{url}", quote(url, safe=""))
    if "{url}" not in upstream:
        sep = "&" if "?" in upstream else "?"
        target = f"{upstream}{sep}url={quote(url, safe='')}"

    resp = await client.get(target, headers={"User-Agent": DESKTOP_UA}, follow_redirects=True)
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None

    title = str(data.get("title") or data.get("desc") or "无水印作品")
    author = str(data.get("author") or data.get("nickname") or "")
    cover = _normalize_url(str(data.get("cover") or data.get("cover_url") or ""))

    images = data.get("images") or data.get("pics") or []
    if isinstance(images, list) and images:
        clean_imgs = [_normalize_url(str(i)) for i in images if isinstance(i, str) and i.startswith(("http", "//"))]
        if clean_imgs:
            return ParseResult(
                platform=platform,
                title=title,
                author=author,
                media_type="images",
                raw_urls=clean_imgs,
                cover_url=cover or clean_imgs[0],
                source_url=url,
                referer=PLATFORM_REFERERS.get(platform, ""),
            )

    video_url = data.get("video_url") or data.get("url") or data.get("play") or data.get("video")
    if isinstance(video_url, str) and video_url.startswith(("http", "//")):
        return ParseResult(
            platform=platform,
            title=title,
            author=author,
            media_type="video",
            raw_urls=[_normalize_url(video_url)],
            cover_url=cover,
            source_url=url,
            referer=PLATFORM_REFERERS.get(platform, ""),
        )
    return None


async def parse_share_text(text: str) -> ParseResult:
    """总入口：自动提取链接、识别国内平台、执行无水印解析并在需要时回退到上游 API"""
    url = extract_url(unquote(text.strip())) if text.strip().startswith("http%3A") else extract_url(text)
    if not url:
        raise ParseError("未检测到有效的分享链接，请直接粘贴抖音/小红书/快手/微博/B站的分享文案或网址。")

    platform = detect_platform(url)

    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
        primary_error: Exception | None = None
        try:
            if platform == "douyin":
                return await _parse_douyin(client, url)
            if platform == "xiaohongshu":
                return await _parse_xiaohongshu(client, url)
            if platform == "kuaishou":
                return await _parse_kuaishou(client, url)
            if platform == "weibo":
                return await _parse_weibo(client, url)
            if platform == "bilibili":
                return await _parse_bilibili(client, url)
        except Exception as exc:
            primary_error = exc

        # 尝试上游兜底接口（如果用户配置了 UPSTREAM_PARSE_API）
        try:
            upstream_result = await _parse_via_upstream(client, url, platform)
            if upstream_result:
                return upstream_result
        except Exception:
            pass

        if primary_error:
            if isinstance(primary_error, ParseError):
                raise primary_error
            raise ParseError(f"解析过程中发生网络或数据异常：{primary_error}")

        raise ParseError("暂不支持该链接的直接解析，请在服务器配置 UPSTREAM_PARSE_API，或保存素材后使用本地去水印功能。")
