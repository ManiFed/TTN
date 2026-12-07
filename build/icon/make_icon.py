"""Generate The Telescope Net app icon (build/icon.png, .icns, .ico).

Run:  python build/icon/make_icon.py     (needs Pillow; .icns needs macOS iconutil)
"""
import math, shutil, subprocess, tempfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent.parent
S = 2048  # supersampled canvas; downsampled to 1024


def radial(size, inner, outer, radius):
    """Soft radial glow layer."""
    g = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(g)
    c = size // 2
    steps = 60
    for i in range(steps, 0, -1):
        t = i / steps
        a = int(inner[3] * (1 - t) ** 2)
        r = int(radius * t)
        d.ellipse([c - r, c - r, c + r, c + r], fill=(*inner[:3], a))
    return g


def build():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # Background squircle (macOS icon grid: ~824/1024 body, we fill full for simplicity)
    bg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bg)
    m = int(S * 0.05)
    bd.rounded_rectangle([m, m, S - m, S - m], radius=int(S * 0.225), fill=(4, 7, 22, 255))
    # vertical gradient wash
    grad = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=(30, 50, 120, int(90 * (1 - t))))
    mask = bg.split()[3]
    bg = Image.alpha_composite(bg, Image.composite(grad, Image.new("RGBA", (S, S), (0, 0, 0, 0)), mask))
    img = Image.alpha_composite(img, bg)

    c = S // 2
    # Network ring + nodes
    ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    R = int(S * 0.30)
    rd.ellipse([c - R, c - R, c + R, c + R], outline=(120, 170, 255, 150), width=int(S * 0.008))
    n = 7
    pts = []
    for i in range(n):
        a = -math.pi / 2 + i * 2 * math.pi / n
        pts.append((c + R * math.cos(a), c + R * math.sin(a)))
    for i, p in enumerate(pts):  # spokes to centre + chords
        rd.line([p, (c, c)], fill=(120, 170, 255, 90), width=int(S * 0.005))
        q = pts[(i + 2) % n]
        rd.line([p, q], fill=(120, 170, 255, 60), width=int(S * 0.004))
    img = Image.alpha_composite(img, ring)

    # Node glows + dots
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for (x, y) in pts:
        r = int(S * 0.05)
        gd.ellipse([x - r, y - r, x + r, y + r], fill=(110, 170, 255, 120))
    glow = glow.filter(ImageFilter.GaussianBlur(S * 0.02))
    img = Image.alpha_composite(img, glow)
    dd = ImageDraw.Draw(img)
    for (x, y) in pts:
        r = int(S * 0.028)
        dd.ellipse([x - r, y - r, x + r, y + r], fill=(235, 244, 255, 255))

    # Central star: glow + 4-point flare
    big = radial(S, (150, 200, 255, 230), None, int(S * 0.30))
    img = Image.alpha_composite(img, big)
    st = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(st)
    L, w = int(S * 0.20), int(S * 0.022)
    sd.polygon([(c, c - L), (c + w, c - w), (c + L * 0.0 + w, c - w)], fill=None)
    for ang in (0, 90):
        a = math.radians(ang)
        dx, dy = math.cos(a), math.sin(a)
        px, py = -dy, dx
        sd.polygon([(c + dx * L, c + dy * L), (c + px * w, c + py * w),
                    (c - dx * L, c - dy * L), (c - px * w, c - py * w)], fill=(255, 255, 255, 255))
    r = int(S * 0.05)
    sd.ellipse([c - r, c - r, c + r, c + r], fill=(255, 255, 255, 255))
    img = Image.alpha_composite(img, st)
    return img.resize((1024, 1024), Image.LANCZOS)


def with_setup_label(icon):
    """The app icon with a SETUP banner across the bottom, for the installer."""
    from PIL import ImageFont
    img = icon.copy()
    W = img.width
    band_h = int(W * 0.17)
    y0 = int(W * 0.95) - band_h
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([int(W * 0.14), y0, int(W * 0.86), y0 + band_h],
                        radius=band_h // 2, fill=(70, 120, 235, 255))
    font = None
    for path in ("/System/Library/Fonts/Helvetica.ttc",
                 "/System/Library/Fonts/SFNS.ttf",
                 "C:/Windows/Fonts/arialbd.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(path, int(band_h * 0.62))
            break
        except OSError:
            continue
    font = font or ImageFont.load_default()
    d.text((W // 2, y0 + band_h // 2), "SETUP", font=font, fill=(255, 255, 255, 255), anchor="mm")
    return img


def write_set(icon, stem):
    icon.save(OUT / f"{stem}.png")
    icon.save(OUT / f"{stem}.ico", sizes=[(s, s) for s in (16, 32, 48, 64, 128, 256)])
    if shutil.which("iconutil"):
        with tempfile.TemporaryDirectory() as t:
            iset = Path(t) / "AppIcon.iconset"
            iset.mkdir()
            for s in (16, 32, 128, 256, 512):
                icon.resize((s, s), Image.LANCZOS).save(iset / f"icon_{s}x{s}.png")
                icon.resize((s * 2, s * 2), Image.LANCZOS).save(iset / f"icon_{s}x{s}@2x.png")
            subprocess.run(["iconutil", "-c", "icns", str(iset), "-o", str(OUT / f"{stem}.icns")], check=True)


def main():
    icon = build()
    write_set(icon, "icon")
    write_set(with_setup_label(icon), "icon-setup")
    print("wrote", sorted(p.name for p in OUT.glob("icon*.*")))


if __name__ == "__main__":
    main()
