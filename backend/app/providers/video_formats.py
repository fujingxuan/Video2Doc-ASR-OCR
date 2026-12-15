"""Project extractor metadata into choices for a single video."""
import math
import re

from app.core.errors import PipelineError


def positive(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def video_tracks(metadata: dict) -> list[dict]:
    tracks = []
    for item in metadata.get("formats") or []:
        if not isinstance(item, dict) or item.get("has_drm") or item.get("vcodec") == "none":
            continue
        width, height = positive(item.get("width")), positive(item.get("height"))
        # Some muxed MP4s have video_ext and a resolution, but no codec metadata.
        if not item.get("vcodec") and (
            item.get("video_ext") in (None, "", "none") or not (width or height)
        ):
            continue
        ident = item.get("format_id")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", ident):
            continue
        tracks.append({
            "id": ident, "width": width, "height": height,
            "fps": positive(item.get("fps")), "codec": str(item.get("vcodec") or "")[:80],
            "ext": str(item.get("ext") or "")[:20], "dynamic_range": str(item.get("dynamic_range") or "")[:25],
            "bitrate": positive(item.get("vbr")) or positive(item.get("tbr")),
            "note": str(item.get("format_note") or "")[:100],
            "has_audio": item.get("acodec") not in (None, "none"),
        })
    return tracks


def select_video_format(metadata: dict, options: dict) -> str | None:
    cap = options.get("video_quality")
    ident = options.get("video_format_id")
    if not cap and not ident:
        return None
    tracks = video_tracks(metadata)
    if ident:
        match = next((track for track in tracks if track["id"] == ident), None)
    else:
        # A single known dimension bounds the short edge from above. ffprobe
        # still verifies both dimensions before exporting the downloaded file.
        ranked = [
            (min(d for d in (track["width"], track["height"]) if d), index, track)
            for index, track in enumerate(tracks) if track["width"] or track["height"]
        ]
        # yt-dlp orders formats worst-to-best. Preserve that order for ties.
        match = max((row for row in ranked if row[0] <= cap), default=(0, 0, None))[2]
        if match is None and ranked:
            raise PipelineError(
                "VIDEO_QUALITY_UNAVAILABLE",
                f"没有符合 {cap}p 上限的画质。当前网页报告的最低档为 {min(ranked)[0]:g}p，"
                "请提高上限或登录后重新读取画质。",
            )
    if match is None:
        raise PipelineError("VIDEO_QUALITY_UNAVAILABLE", "当前网页和登录状态下没有匹配的画质，请重新读取网页画质或选择自动。")
    # yt-dlp interprets an unquoted all-digit filter as a number, but format_id
    # is a string even for numeric IDs. video_tracks only permits safe ID characters.
    selector = f'bv*[format_id="{match["id"]}"]'
    return selector if match["has_audio"] else f"{selector}+ba/{selector}"
