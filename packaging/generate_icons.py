"""Generate high-DPI Piro-bot brand icons (PNG + multi-size Windows ICO)."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "apps" / "desktop" / "assets"


def render_icon(size: int = 1024) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded square deep-space backdrop with subtle vertical gradient feel
    pad = int(size * 0.05)
    radius = int(size * 0.24)
    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=255)

    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    top = (22, 39, 64)
    bottom = (10, 18, 30)
    for y in range(size):
        t = y / max(size - 1, 1)
        r = int(top[0] * (1 - t) + bottom[0] * t)
        g = int(top[1] * (1 - t) + bottom[1] * t)
        b = int(top[2] * (1 - t) + bottom[2] * t)
        gdraw.line([(0, y), (size, y)], fill=(r, g, b, 255))

    img.paste(grad, (0, 0), mask)

    # Crisp inner hairline border
    draw.rounded_rectangle(
        [pad + 4, pad + 4, size - pad - 4, size - pad - 4],
        radius=radius - 4,
        outline=(96, 165, 250, 75),
        width=max(2, size // 128),
    )

    # Soft cyan-blue glow ring behind mascot
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    cx, cy = size // 2, int(size * 0.51)
    gr = int(size * 0.34)
    glow_draw.ellipse([cx - gr, cy - gr, cx + gr, cy + gr], fill=(59, 130, 246, 52))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    # Stylized Piro-bot blob mascot (echoing BotAvatar character)
    bx, by = int(size * 0.29), int(size * 0.28)
    draw.ellipse([cx - bx, cy - by, cx + bx, cy + by], fill=(59, 130, 246, 255))
    # Subtle top highlight crescent
    hx, hy = int(size * 0.20), int(size * 0.14)
    draw.ellipse(
        [cx - hx - int(size * 0.04), cy - by + int(size * 0.04), cx + hx - int(size * 0.04), cy - by + int(size * 0.04) + hy],
        fill=(125, 211, 252, 95),
    )

    # Expressive tilted twin pill eyes on an overlay canvas
    eyes = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    edraw = ImageDraw.Draw(eyes)
    eye_w = int(size * 0.072)
    eye_h = int(size * 0.175)
    eye_gap = int(size * 0.072)
    ey_top = cy - eye_h // 2
    ey_bot = cy + eye_h // 2
    for offset_x in (-eye_gap - eye_w // 2, eye_gap - eye_w // 2):
        edraw.rounded_rectangle(
            [cx + offset_x, ey_top, cx + offset_x + eye_w, ey_bot],
            radius=eye_w // 2,
            fill=(248, 250, 252, 255),
        )
    eyes = eyes.rotate(8, resample=Image.Resampling.BICUBIC, center=(cx, cy))
    img = Image.alpha_composite(img, eyes)

    return img


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    master = render_icon(1024)
    png_256 = master.resize((256, 256), Image.Resampling.LANCZOS)
    png_path = OUT_DIR / "icon.png"
    ico_path = OUT_DIR / "icon.ico"

    png_256.save(png_path, format="PNG")
    master.save(
        ico_path,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    print(f"Generated: {png_path} ({png_path.stat().st_size} bytes)")
    print(f"Generated: {ico_path} ({ico_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
