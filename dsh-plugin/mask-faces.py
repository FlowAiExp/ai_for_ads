#!/usr/bin/env python3
"""Pixelate normalized face regions on the DSH host; preserve other pixels."""
import json
import sys
from pathlib import Path

from PIL import Image


def main(source: Path, target: Path, boxes):
    image = Image.open(source)
    if image.mode not in {"RGB", "RGBA"}:
        image = image.convert("RGB")
    for left, top, right, bottom in boxes:
        x1, y1 = left * image.width // 1000, top * image.height // 1000
        x2, y2 = (right * image.width + 999) // 1000, (bottom * image.height + 999) // 1000
        width, height = x2 - x1, y2 - y1
        region = image.crop((x1, y1, x2, y2))
        # Coarse blocks make facial details unreadable while retaining product pixels outside boxes.
        small = region.resize((max(1, width // 32), max(1, height // 32)), Image.Resampling.BOX)
        image.paste(small.resize(region.size, Image.Resampling.NEAREST), (x1, y1))
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".part.png")
    image.save(temp, format="PNG")
    temp.replace(target)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3]))
