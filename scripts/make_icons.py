#!/usr/bin/env python3
"""Generate the app icons (rounded-square style, sRGB PNG, < 1 MB).

Outputs:
  fnos/ICON.PNG                     64x64
  fnos/ICON_256.PNG                 256x256
  fnos/app/ui/images/icon_64.png    64x64
  fnos/app/ui/images/icon_256.png   256x256
"""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
FNOS = ROOT / "fnos"
SIZE = 1024


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def draw_master() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    # Vertical coral gradient on a rounded square with breathing room.
    gradient = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    top, bottom = (238, 86, 92), (196, 44, 52)
    gd = ImageDraw.Draw(gradient)
    for y in range(SIZE):
        gd.line([(0, y), (SIZE, y)], fill=lerp(top, bottom, y / (SIZE - 1)) + (255,))

    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle([64, 64, SIZE - 64, SIZE - 64], radius=232, fill=255)
    img.paste(gradient, (0, 0), mask)

    d = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)
    # Soft top highlight strip for depth.
    d.rounded_rectangle([110, 100, SIZE - 110, 150], radius=25, fill=(255, 255, 255, 36))

    # Beamed eighth notes.
    d.ellipse([300, 640, 470, 760], fill=white)      # left note head
    d.ellipse([580, 570, 750, 690], fill=white)      # right note head
    d.rounded_rectangle([432, 320, 474, 706], radius=18, fill=white)   # left stem
    d.rounded_rectangle([712, 250, 754, 636], radius=18, fill=white)   # right stem
    d.polygon([(432, 320), (754, 250), (754, 344), (432, 414)], fill=white)  # beam

    # Small teal accent dot: audio "recording" hint.
    d.ellipse([760, 756, 836, 832], fill=(255, 255, 255, 235))
    d.ellipse([782, 778, 814, 810], fill=(224, 72, 78, 255))
    return img


def main() -> None:
    master = draw_master()
    targets = [
        (FNOS / "ICON.PNG", 64),
        (FNOS / "ICON_256.PNG", 256),
        (FNOS / "app" / "ui" / "images" / "icon_64.png", 64),
        (FNOS / "app" / "ui" / "images" / "icon_256.png", 256),
    ]
    for path, size in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        resized = master.resize((size, size), Image.LANCZOS).convert("RGBA")
        resized.save(path, format="PNG", optimize=True)
        print(f"wrote {path.relative_to(ROOT)} ({size}x{size}, {path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
