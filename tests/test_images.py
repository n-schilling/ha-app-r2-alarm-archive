"""The images of the repository: no metadata, every screenshot shown.

Runs with the other Python tests outside the image (CI step "Coverage",
scripts/check.sh); inside the image, without the repository, it is skipped.
Shared: unchanged in every app.
"""

import re
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIPPED_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}
# Chunks that hold the picture itself; everything else (text, time, EXIF,
# colour profile) can carry where and when an image was made
IMAGE_CHUNKS = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
SCREENSHOT_LINK = re.compile(r"screenshots/([\w.-]+\.png)")


def png_problems(data: bytes) -> list[str]:
    """Chunks beyond the picture itself, or no PNG at all."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return ["no PNG"]
    problems = []
    i = 8
    while i < len(data):
        length = struct.unpack(">I", data[i : i + 4])[0]
        kind = data[i + 4 : i + 8]
        if kind not in IMAGE_CHUNKS:
            problems.append(f"chunk {kind!r}")
        i += 12 + length
    return problems


@unittest.skipUnless((ROOT / "repository.yaml").is_file(), "not in the repository")
class Images(unittest.TestCase):
    def images(self) -> list[Path]:
        return [
            path
            for path in ROOT.rglob("*")
            if path.is_file()
            and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
            and not any(
                part in SKIPPED_DIRS or part.startswith(".venv")
                for part in path.relative_to(ROOT).parts
            )
        ]

    def test_images_carry_no_metadata(self) -> None:
        """Every image is a PNG without metadata."""
        images = self.images()
        self.assertTrue(images, "the images are found")
        for path in images:
            self.assertEqual(path.suffix, ".png", f"{path}: only PNG, so it can be checked")
            self.assertEqual(png_problems(path.read_bytes()), [], str(path))

    def test_metadata_check_catches_metadata(self) -> None:
        """The check above finds what it looks for."""
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 0) + b"tEXt" + b"\0" * 4
        self.assertEqual(png_problems(png), ["chunk b'tEXt'"])
        self.assertEqual(png_problems(b"nope"), ["no PNG"])

    def test_every_screenshot_is_shown(self) -> None:
        """README and DOCS show every screenshot, and none that is missing."""
        shots = ROOT / "docs" / "screenshots"
        if not shots.is_dir():
            self.skipTest("no screenshots yet (scripts/screenshots.py makes them)")
        linked: set[str] = set()
        for doc in [ROOT / "README.md", *ROOT.glob("*/DOCS.md"), *(ROOT / "docs").glob("**/*.md")]:
            if doc.is_file():
                linked |= set(SCREENSHOT_LINK.findall(doc.read_text(encoding="utf-8")))
        self.assertEqual(linked, {p.name for p in shots.glob("*.png")})


if __name__ == "__main__":
    unittest.main()
