"""Read Bilibili part metadata for selecting individual conversion tasks."""
from __future__ import annotations

import math
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from app.core.errors import AppError
from app.core.media_input import BilibiliLink, bilibili_link, normalize_media_url
from app.providers.gateways import trust_environment_proxy
from app.providers.website_auth import website_login_manager


class BilibiliVideoSource:
    def __init__(
        self, *, cookies_file: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cookies_file = cookies_file
        self.transport = transport

    async def preview(self, source: str) -> dict:
        try:
            link = bilibili_link(normalize_media_url(source))
        except ValueError as exc:
            raise AppError(str(exc), code="invalid_media_input") from exc
        if link is None:
            raise AppError("分 P 预览支持 B 站 BV/AV 号、视频页和 b23.tv 短链接", code="invalid_media_input")
        try:
            async with httpx.AsyncClient(
                timeout=15.0, follow_redirects=False, transport=self.transport,
                trust_env=trust_environment_proxy("https://api.bilibili.com"),
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
                cookies=website_login_manager.request_cookies(
                    "https://www.bilibili.com/", self.cookies_file,
                ),
            ) as client:
                link = await self._resolve_short_link(client, link)
                video_id = link.video_id or ""
                identity = {"bvid": video_id} if video_id.startswith("BV") else {"aid": video_id[2:]}
                response = await client.get("https://api.bilibili.com/x/web-interface/view", params=identity)
                response.raise_for_status()
                return _video_preview(response.json(), link)
        except httpx.HTTPError as exc:
            raise AppError(
                "B 站预览请求失败，请稍后重试或直接使用链接创建任务", code="media_preview_unavailable",
            ) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise AppError("B 站返回的视频信息不完整，请稍后重试", code="media_preview_invalid") from exc

    async def _resolve_short_link(self, client: httpx.AsyncClient, link: BilibiliLink) -> BilibiliLink:
        original_page = parse_qs(urlsplit(link.url).query).get("p")
        for redirects in range(6):
            if link.video_id:
                if original_page:
                    resolved = bilibili_link(link.url.split("?", 1)[0] + f"?p={original_page[0]}")
                    assert resolved is not None
                    return resolved
                return link
            if redirects == 5:
                break
            # Stream only redirect headers, without downloading a page or media body.
            async with client.stream("GET", link.url) as response:
                if not response.is_redirect:
                    response.raise_for_status()
                location = response.headers.get("location")
                if not response.is_redirect or not location:
                    raise AppError("B 站短链接没有跳转到视频，请使用完整视频页链接", code="invalid_media_input")
                resolved = bilibili_link(urljoin(link.url, location))
            if resolved is None:
                raise AppError("短链接未指向支持的 B 站视频页", code="invalid_media_input")
            link = resolved
        raise AppError("B 站短链接跳转次数过多，请使用完整视频页链接", code="invalid_media_input")


def _video_preview(payload: object, link: BilibiliLink) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid view response")
    code = payload.get("code")
    if code != 0:
        messages = {
            -404: "视频不存在或已被删除，请检查链接",
            -101: "预览需要登录，请在应用设置中配置 B 站登录 Cookie 后重试",
            -403: "B 站暂时拒绝预览，请检查登录状态或稍后重试",
            -412: "B 站请求受到限制，请稍后重试",
        }
        raise AppError(messages.get(code, "暂时无法读取 B 站视频信息，请稍后重试"), code="media_preview_unavailable")
    data = payload["data"]
    bvid = data["bvid"]
    title = data["title"]
    pages = data["pages"]
    if not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
        raise ValueError("Invalid BVID")
    if not isinstance(title, str) or not title.strip() or not isinstance(pages, list) or not pages:
        raise ValueError("Missing video metadata")
    parts = []
    for item in pages:
        page, cid, part = item["page"], item["cid"], item["part"]
        if type(page) is not int or type(cid) is not int or page < 1 or cid < 1 or not isinstance(part, str):
            raise ValueError("Invalid video part")
        duration = item.get("duration")
        if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration < 0:
            duration = None
        parts.append({
            "page": page, "cid": cid, "title": part.strip() or f"P{page}",
            "duration": duration, "source": f"https://www.bilibili.com/video/{bvid}?p={page}",
            "task_title": (f"P{page} {part.strip()} — {title}" if len(pages) > 1 else title)[:300],
        })
    if len({part["page"] for part in parts}) != len(parts) or len({part["cid"] for part in parts}) != len(parts):
        raise ValueError("Duplicate video part")
    if link.page not in {part["page"] for part in parts}:
        raise AppError(f"视频中没有 P{link.page}，请检查链接的 p 参数", code="invalid_media_input")
    return {
        "source": f"https://www.bilibili.com/video/{bvid}?p={link.page}",
        "title": title, "bvid": bvid, "selected_page": link.page,
        "parts": sorted(parts, key=lambda part: part["page"]),
    }
