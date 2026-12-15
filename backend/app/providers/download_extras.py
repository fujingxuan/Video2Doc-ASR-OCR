"""Standalone artwork and comments, also used as companions to a video."""
import asyncio
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from PIL import Image

from app.core.errors import PipelineError
from app.providers.process import ExternalProcessRunner
from app.providers.website_auth import AuthenticatedYtDlpRunner
from app.providers.ytdlp_options import authentication_options, platform_options, translate_ytdlp_error


ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 2
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Comment,Microsoft YaHei,30,&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,1,0,7,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass_time(seconds):
    total = round(seconds * 100)
    return f"{total // 360000}:{total // 6000 % 60:02}:{total // 100 % 60:02}.{total % 100:02}"


def read_danmaku(path: Path, destination: Path, extension: str):
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("XML too large")
    data = path.read_bytes()
    text = data.decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Unexpected XML declaration")
    root = ElementTree.fromstring(text)
    if root.tag != "i":
        raise ValueError("Invalid comment XML")
    if extension == "xml":
        destination.write_bytes(data)
        return
    events = []
    for node in root.iter("d"):
        try:
            stamp, mode, size, color, *_ = node.get("p", "").split(",")
            stamp, mode, size, color = float(stamp), int(mode), int(size), int(color)
        except ValueError:
            continue
        if not isfinite(stamp) or not 0 <= stamp < 360000 or mode not in (1, 2, 3, 4, 5, 6) or not node.text:
            continue
        events.append((stamp, mode, max(16, min(36, size)), color & 0xFFFFFF, node.text))
    with destination.open("w", encoding="utf-8-sig") as stream:
        stream.write(ASS_HEADER)
        for index, (start, mode, size, color, message) in enumerate(sorted(events, key=lambda row: row[0])):
            y = 16 + (index % 17) * 40
            if mode in (4, 5):
                tags = rf"\an8\pos(640,{700-y if mode == 4 else y})"
            elif mode == 6:
                tags = rf"\an9\move(0,{y},{1280 + len(message)*size},{y})"
            else:
                tags = rf"\an7\move(1280,{y},{-len(message)*size},{y})"
            bgr = f"{color & 255:02X}{(color >> 8) & 255:02X}{color >> 16:02X}"
            message = " ".join(message.splitlines()).translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))
            line = rf"{{{tags}\fs{size}\c&H{bgr}&}}{message}"
            stream.write(f"Dialogue: 0,{ass_time(start)},{ass_time(start + 6)},Comment,,0,0,0,,{line}\n")


async def fetch_extra(kind, extension, source, paths, executable, cookies_file, auto_login, cancelled, progress):
    cover = kind == "COVER"
    flags = ["--write-thumbnail"] if cover else ["--write-subs", "--sub-langs", "danmaku", "--sub-format", "xml"]
    runner = AuthenticatedYtDlpRunner(ExternalProcessRunner(), source, enabled=auto_login, progress=progress)
    with TemporaryDirectory(dir=paths.source) as scratch:
        directory = Path(scratch)
        try:
            result = await runner.run([
                executable, "--ignore-config", "--encoding", "utf-8", "--no-playlist", "--playlist-end", "1",
                "--skip-download", "--no-simulate", "--ignore-no-formats-error", "--no-warnings",
                "--print", "playlist:VIDEO2DOC_PLAYLIST", "--print", "video:VIDEO2DOC_TITLE:%(title)s", "--socket-timeout", "20", *flags,
                "--output", str(directory / "asset.%(ext)s"),
                *platform_options(source, executable), *authentication_options(source, cookies_file=cookies_file, allow_invalid=auto_login), "--", source,
            ], cwd=directory, log_dir=paths.logs, log_name="download_" + kind.lower(),
                timeout_seconds=120, cancel_check=cancelled)
        except PipelineError as exc:
            translated = translate_ytdlp_error(exc)
            if translated and translated is not exc:
                raise translated from exc
            raise
        if "VIDEO2DOC_PLAYLIST" in result.stdout_lines:
            raise PipelineError("MEDIA_PLAYLIST", "请先解析网页并选择要下载附件的视频。")
        title = next((s.removeprefix("VIDEO2DOC_TITLE:") for s in result.stdout_lines if s.startswith("VIDEO2DOC_TITLE:")), None)
        for file in directory.glob("asset.*"):
            if not file.is_file() or not file.stat().st_size:
                continue
            if cover:
                try:
                    with Image.open(file) as image:
                        suffix = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "AVIF": "avif", "GIF": "gif"}.get(image.format)
                        image.verify()
                except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                    continue
                if suffix:
                    target = paths.source / f"cover.{suffix}"
                    file.replace(target)
                    return target, title
            elif file.suffix.lower() == ".xml":
                target = paths.source / f"danmaku.{extension}"
                try:
                    await asyncio.to_thread(read_danmaku, file, target, extension)
                except (ElementTree.ParseError, UnicodeError, ValueError) as exc:
                    raise PipelineError("DANMAKU_INVALID", "平台返回的弹幕 XML 无法解析。") from exc
                return target, title
    raise PipelineError("COVER_UNAVAILABLE" if cover else "DANMAKU_UNAVAILABLE",
                        "网页没有可下载的封面。" if cover else "此视频没有提供可下载的弹幕轨道。")
