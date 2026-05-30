from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont


PROJECT_DIR = Path(__file__).resolve().parents[1]
ASSETS_DIR = PROJECT_DIR / "assets"
ICONSET_DIR = ASSETS_DIR / "PremiereProjectPackager.iconset"
PNG_PATH = ASSETS_DIR / "PremiereProjectPackager-1024.png"
ICNS_PATH = ASSETS_DIR / "PremiereProjectPackager.icns"


def font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, size, size), radius=radius, fill=255)
    return mask


def draw_icon() -> Image.Image:
    size = 1024
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    bg = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(bg)
    for y in range(size):
        t = y / (size - 1)
        r = int(34 + 20 * t)
        g = int(42 + 40 * t)
        b = int(52 + 34 * t)
        draw.line((0, y, size, y), fill=(r, g, b, 255))

    mask = rounded_mask(size, 220)
    image.alpha_composite(Image.composite(bg, Image.new("RGBA", (size, size), (0, 0, 0, 0)), mask))

    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle((192, 214, 832, 780), radius=92, fill=(0, 0, 0, 96))
    shadow = shadow.filter(ImageFilter.GaussianBlur(26))
    image.alpha_composite(shadow)

    draw = ImageDraw.Draw(image)
    panel = (172, 188, 852, 758)
    draw.rounded_rectangle(panel, radius=92, fill=(239, 238, 228, 255))
    draw.rounded_rectangle(panel, radius=92, outline=(255, 255, 255, 120), width=6)

    film = (228, 250, 796, 472)
    draw.rounded_rectangle(film, radius=42, fill=(31, 39, 48, 255))
    draw.rounded_rectangle((250, 282, 774, 440), radius=26, fill=(52, 66, 78, 255))
    for x in range(264, 760, 82):
        draw.rounded_rectangle((x, 263, x + 34, 292), radius=9, fill=(232, 227, 208, 255))
        draw.rounded_rectangle((x, 430, x + 34, 459), radius=9, fill=(232, 227, 208, 255))

    box = (300, 500, 724, 720)
    draw.rounded_rectangle(box, radius=42, fill=(45, 128, 110, 255))
    draw.polygon([(300, 544), (512, 486), (724, 544), (512, 604)], fill=(83, 166, 145, 255))
    draw.line((512, 604, 512, 720), fill=(28, 92, 82, 255), width=7)
    draw.line((300, 544, 512, 604, 724, 544), fill=(218, 241, 233, 190), width=6)

    arrow = [(512, 360), (600, 448), (554, 448), (554, 540), (470, 540), (470, 448), (424, 448)]
    draw.polygon(arrow, fill=(235, 178, 72, 255))
    draw.line([(512, 360), (600, 448), (554, 448), (554, 540)], fill=(255, 234, 176, 120), width=4)

    title_font = font(150, bold=True)
    draw.text((512, 805), "Pr", fill=(238, 236, 225, 255), font=title_font, anchor="mm")

    return image


def save_iconset(source: Image.Image) -> None:
    ICONSET_DIR.mkdir(parents=True, exist_ok=True)
    sizes = {
        "icon_16x16.png": 16,
        "icon_16x16@2x.png": 32,
        "icon_32x32.png": 32,
        "icon_32x32@2x.png": 64,
        "icon_128x128.png": 128,
        "icon_128x128@2x.png": 256,
        "icon_256x256.png": 256,
        "icon_256x256@2x.png": 512,
        "icon_512x512.png": 512,
        "icon_512x512@2x.png": 1024,
    }
    for filename, side in sizes.items():
        source.resize((side, side), Image.Resampling.LANCZOS).save(ICONSET_DIR / filename)


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    icon = draw_icon()
    icon.save(PNG_PATH)
    save_iconset(icon)
    subprocess.run(["iconutil", "-c", "icns", str(ICONSET_DIR), "-o", str(ICNS_PATH)], check=True)
    print(f"Generated {ICNS_PATH}")


if __name__ == "__main__":
    main()
