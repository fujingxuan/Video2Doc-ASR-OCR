"""Normalize video inputs before they enter the task queue."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit


BILIBILI_HOSTS = frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"})
BILIBILI_SHORT_HOSTS = frozenset({"b23.tv", "www.b23.tv"})
_VIDEO_ID = r"(?:[Bb][Vv][0-9A-Za-z]{10}|[Aa][Vv][1-9][0-9]*)"
_SHARED_URL = re.compile(r"https?://[^\s<>\"'，。！？、【】（）]+", re.IGNORECASE)


@dataclass(frozen=True)
class BilibiliLink:
    url: str
    video_id: str | None
    page: int


def bilibili_link(source: str) -> BilibiliLink | None:
    """Read an already isolated URL or AV/BV identifier, keeping the selected part."""
    identifier = re.fullmatch(rf"({_VIDEO_ID})(?:\?p=([1-9][0-9]*))?", source)
    if identifier:
        source = f"https://www.bilibili.com/video/{source}"
    parsed = urlsplit(source)
    if parsed.hostname not in BILIBILI_HOSTS | BILIBILI_SHORT_HOSTS:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        raise ValueError("B 站链接必须使用 http 或 https，且不能包含用户名或密码")
    if parsed.port not in {None, 80, 443}:
        raise ValueError("B 站链接的端口无效")
    pages = parse_qs(parsed.query, keep_blank_values=True).get("p", ["1"])
    if len(pages) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", pages[0]):
        raise ValueError("B 站分 P 编号必须是正整数，且只能指定一次")
    page = int(pages[0])
    if parsed.hostname in BILIBILI_SHORT_HOSTS:
        if not re.fullmatch(r"/[A-Za-z0-9]+/?", parsed.path):
            raise ValueError("B 站短链接无效")
        query = f"?p={page}" if "p" in parse_qs(parsed.query) else ""
        return BilibiliLink(f"https://b23.tv{parsed.path.rstrip('/')}{query}", None, page)
    match = re.fullmatch(rf"/video/({_VIDEO_ID})/?", parsed.path)
    if not match:
        return None
    raw_id = match.group(1)
    video_id = ("BV" if raw_id[:2].lower() == "bv" else "av") + raw_id[2:]
    suffix = f"?p={page}" if "p" in parse_qs(parsed.query) else ""
    return BilibiliLink(f"https://www.bilibili.com/video/{video_id}{suffix}", video_id, page)


def normalize_media_url(value: str) -> str:
    """Accept ordinary URLs, Bilibili IDs and a single HTTP(S) URL in platform share text."""
    source = value.strip()
    if not source or any(ord(char) < 32 for char in source):
        raise ValueError("每行填写一个媒体链接、B 站 BV/AV 号或分享文本")
    direct = urlsplit(source)
    if direct.scheme in {"http", "https"} and direct.hostname and not re.search(r"\s", source):
        if direct.username or direct.password:
            raise ValueError("URL 中不能包含用户名或密码")
        link = bilibili_link(source)
        if link:
            return link.url
        if direct.hostname not in BILIBILI_HOSTS | BILIBILI_SHORT_HOSTS:
            return source
    urls = _SHARED_URL.findall(source)
    if len(urls) > 1:
        raise ValueError("检测到多个链接，请每行只填写一个来源")
    if urls:
        candidate = urls[0]
        if candidate != source:
            candidate = candidate.rstrip(".,;!?)）]}")
        link = bilibili_link(candidate)
        if link:
            return link.url
        parsed = urlsplit(candidate)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not (parsed.username or parsed.password):
            return candidate
        raise ValueError("分享链接无效，或包含用户名和密码")
    else:
        link = bilibili_link(source)
        if link:
            return link.url
    parsed = urlsplit(source)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or re.search(r"\s", source):
        raise ValueError("请输入 http/https 媒体链接、B 站 BV/AV 号或分享文本")
    if parsed.username or parsed.password:
        raise ValueError("URL 中不能包含用户名或密码")
    return source
