# -*- coding: utf-8 -*-
"""生成程序图标 assets/app.ico（红色渐变圆角方块 + 白色“词”字）。"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "app.ico"
SIZE = 1024


def load_font(px: int):
    for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf"):
        p = Path(r"C:\Windows\Fonts") / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), px, index=0)
            except Exception:
                try:
                    return ImageFont.truetype(str(p), px)
                except Exception:
                    continue
    return ImageFont.load_default()


def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)

    # 渐变底
    grad = Image.new("RGB", (SIZE, SIZE))
    gpx = grad.load()
    c1 = (0xFA, 0x2D, 0x48)
    c2 = (0xFF, 0x7A, 0x8A)
    for y in range(SIZE):
        for x in range(0, SIZE):
            t = (x + y) / (2.0 * (SIZE - 1))
            gpx[x, y] = (
                int(c1[0] + (c2[0] - c1[0]) * t),
                int(c1[1] + (c2[1] - c1[1]) * t),
                int(c1[2] + (c2[2] - c1[2]) * t),
            )

    # 圆角蒙版（留一点边距）
    margin = int(SIZE * 0.035)
    radius = int(SIZE * 0.23)
    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (margin, margin, SIZE - margin, SIZE - margin), radius=radius, fill=255
    )

    icon = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    icon.paste(grad, (0, 0), mask)

    # 白色“词”字
    draw = ImageDraw.Draw(icon)
    font = load_font(int(SIZE * 0.56))
    text = "词"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (SIZE - tw) / 2 - bbox[0]
    ty = (SIZE - th) / 2 - bbox[1] - int(SIZE * 0.01)
    draw.text((tx, ty), text, font=font, fill=(255, 255, 255, 255))

    sizes = [256, 128, 64, 48, 32, 24, 16]
    frames = [icon.resize((s, s), Image.LANCZOS) for s in sizes]
    frames[0].save(OUT, format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[1:])
    print("icon saved:", OUT)


if __name__ == "__main__":
    main()