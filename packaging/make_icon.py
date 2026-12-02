"""生成 SciAgent 应用图标（多尺寸 .ico），无外部素材依赖。"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent / "sciagent.ico"
SIZES = [16, 24, 32, 48, 64, 128, 256]


def make(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 圆角渐变底：手工按行插值，避免依赖额外库
    radius = max(2, int(size * 0.22))
    top = (37, 99, 235)      # #2563eb
    bottom = (6, 182, 212)   # #06b6d4
    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for y in range(size):
        t = y / max(1, size - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,)
        gdraw.line([(0, y), (size, y)], fill=color)

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    img.paste(grad, (0, 0), mask)

    # 字母 S
    try:
        font = ImageFont.truetype("segoeuib.ttf", int(size * 0.68))
    except OSError:
        try:
            font = ImageFont.truetype("arialbd.ttf", int(size * 0.68))
        except OSError:
            font = ImageFont.load_default()
    text = "S"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1] - size * 0.02),
        text,
        font=font,
        fill=(255, 255, 255, 255),
    )

    # 右上角状态点
    dot_r = max(1.5, size * 0.09)
    cx, cy = size * 0.79, size * 0.21
    draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=(251, 191, 36, 255))

    return img


def main() -> None:
    frames = [make(s) for s in SIZES]
    frames[-1].save(OUT, format="ICO", sizes=[(s, s) for s in SIZES])
    print(f"icon -> {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
