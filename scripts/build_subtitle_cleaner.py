"""Build the offline editor and copy only vetted, public support files."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

SOURCE = Path(__file__).resolve().parents[1] / "tools" / "subtitle_cleaner"
FILES = (
    "SubtitleCleaner.py",
    "test_cleaner.py",
    "先读我.txt",
    "样例/01_课堂.txt",
    "样例/02_访谈.srt",
    "样例/03_滚动.vtt",
    "样例/保护词.txt",
    "样例/示范纠错.tsv",
    "样例/试改_含风险.txt",
    "许可/Python.txt",
    "许可/Tk.txt",
    "许可/PyInstaller.txt",
    "许可/Video2Doc-MIT.txt",
)


def build(portable: Path, work: Path) -> None:
    dest = portable / "SubtitleCleaner"
    dest.mkdir(parents=True, exist_ok=False)
    work.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-B", "test_cleaner.py", "-q"], cwd=SOURCE, check=True
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--noupx",
            "--onefile",
            "--windowed",
            "--name",
            "SubtitleCleaner",
            "--distpath",
            str(dest),
            "--specpath",
            str(work),
            "--workpath",
            str(work),
            str(SOURCE / "SubtitleCleaner.py"),
        ],
        cwd=work,
        check=True,
    )
    for relative in FILES:
        target = dest / relative
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(SOURCE / relative, target)

    # Test a frozen process without creating any files in the distributed tree.
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=work) as temp:
        example = dest / "样例"
        subprocess.run(
            [
                str(dest / "SubtitleCleaner.exe"),
                "--quiet",
                str(example / "01_课堂.txt"),
                "--terms",
                str(example / "保护词.txt"),
                "--rules",
                str(example / "示范纠错.tsv"),
                "-o",
                temp,
            ],
            cwd=temp,
            timeout=60,
            check=True,
        )
        results = list(Path(temp).glob("*/04_校对稿.txt"))
        if len(results) != 1 or "复习定理和例题" not in results[0].read_text(
            encoding="utf-8"
        ):
            raise RuntimeError("Frozen subtitle cleaner smoke test failed")

    with zipfile.ZipFile(
        portable.parent / "SubtitleCleaner.zip", "w", zipfile.ZIP_DEFLATED
    ) as z:
        for relative in ("SubtitleCleaner.exe", *FILES):
            z.write(dest / relative, "SubtitleCleaner/" + relative)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--portable", type=Path, required=True)
    args.add_argument("--work", type=Path, required=True)
    opts = args.parse_args()
    build(opts.portable.resolve(), opts.work.resolve())
