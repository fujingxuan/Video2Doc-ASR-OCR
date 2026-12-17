"""Use the standalone cleaner's pure functions, without starting its editor."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys

from app.core.config import REPOSITORY_DIR


if getattr(sys, "frozen", False):
    # Bundled as bytecode alongside the backend. No GUI or child process is needed.
    import SubtitleCleaner as cleaner
else:
    # Keep the downloadable script self-contained without adding tools to sys.path.
    script = REPOSITORY_DIR / "tools" / "subtitle_cleaner" / "SubtitleCleaner.py"
    spec = importlib.util.spec_from_file_location("app._subtitle_cleaner", script)
    if not spec or not spec.loader:
        raise ImportError(f"Cannot load subtitle cleaner from {script}")
    cleaner = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cleaner
    spec.loader.exec_module(cleaner)


def _clean_file(source: Path, intermediate: Path) -> Path:
    draft = cleaner.clean(cleaner.load_source(source))
    target = intermediate / (source.stem + ".清洗.txt")
    target.write_text(draft.body + "\n", encoding="utf-8")
    return target


async def clean_subtitle(source: Path, intermediate: Path) -> Path:
    return await asyncio.to_thread(_clean_file, source, intermediate)
