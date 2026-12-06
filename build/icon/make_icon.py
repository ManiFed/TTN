"""Generate The Telescope Net app icon (build/icon.png, .icns, .ico).

Procedural astrophotography backdrop (nebula + star field with diffraction
spikes) behind a "TTN" wordmark. Outputs are committed; re-run only to change
the design.

Run:  python build/icon/make_icon.py   (needs Pillow + numpy; .icns needs macOS iconutil;
                                         the wordmark uses a macOS system font)
"""
import shutil, subprocess, tempfile
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent
N = 1024
rng = np.random.default_rng(7)


def fbm(size, octaves=7, base=3, persistence=0.55):
    """Fractal value noise in [0,1]."""
    out = np.zeros((size, size))
    amp, tot = 1.0, 0.0
    for o in range(octaves):
        g = base * 2 ** o
        grid = rng.random((g + 1, g + 1))
        im = Image.fromarray((grid * 255).astype(np.uint8)).resize((size, size), Image.BICUBIC)
        out += amp * np.asarray(im, dtype=float) / 255
        tot += amp
        amp *= persistence
    return out / tot


def nebula():
    yy, xx = np.mgrid[0:N, 0:N] / N
    n1, n2, n3 = fbm(N), fbm(N, base=2), fbm(N, base=4)
    # diagonal band of gas, like the Milky Way / emission nebula
    d = (xx * 0.8 + (1 - yy) * 0.6) - 0.62
    band = np.exp(-(d / 0.30) ** 2)
    dens = np.clip((n1 - 0.38) * 2.6, 0, 1) * band
    dust = np.clip((n3 - 0.5) * 3.0, 0, 1) * band
    img = np.zeros((N, N, 3))
    img[..., 0] = 0.02 + dens * (0.95 * n2 + 0.2)          # red/magenta Ha
    img[..., 1] = 0.03 + dens * 0.18 + band * 0.04
    img[..., 2] = 0.07 + dens * (0.55 + 0.4 * n2) + band * 0.10  # blue OIII
    img *= (1 - dust[..., None] * 0.75)                      # dark dust lanes
    vig = 1 - 0.55 * (((xx - 0.5) ** 2 + (yy - 0.5) ** 2) * 2)
    img *= np.clip(vig, 0.3, 1)[..., None]
    return Image.fromarray((np.clip(img, 0, 1) ** 0.85 * 255).astype(np.uint8)).convert("RGBA")


def stars(base):
    layer = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(900):                                   # faint field
        x, y = rng.integers(0, N, 2)
        b = int(60 + rng.random() ** 3 * 190)
        tint = rng.choice([(255, 235, 215), (215, 230, 255), (255, 255, 255)])
        d.point((x, y), fill=(*[int(c * b / 255) for c in tint], 255))
    soft = layer.filter(ImageFilter.GaussianBlur(0.8))
    out = Image.alpha_composite(base, soft)
    out = Image.alpha_composite(out, layer)
    # bright stars with glow + diffraction spikes
    spikes = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    sd = ImageDraw.Draw(spikes)
    for (x, y, L) in [(190, 210, 120), (850, 150, 90), (900, 820, 130), (120, 800, 80), (520, 90, 60)]:
        for dx, dy in ((1, 0), (0, 1)):
            for k in range(L, 0, -2):
                a = int(210 * (1 - k / L) ** 2)
                sd.line([(x - dx * k, y - dy * k), (x + dx * k, y + dy * k)],
                        fill=(200, 220, 255, a), width=2 if k > L * .5 else 3)
        sd.ellipse([x - 7, y - 7, x + 7, y + 7], fill=(255, 255, 255, 255))
    glow = spikes.filter(ImageFilter.GaussianBlur(10))
    out = Image.alpha_composite(out, glow)
    return Image.alpha_composite(out, spikes)


def font(size):
    for path, idx in [("/System/Library/Fonts/Avenir Next.ttc", 8),   # Heavy
                      ("/System/Library/Fonts/Supplemental/Arial Black.ttf", 0),
                      ("/System/Library/Fonts/Helvetica.ttc", 1)]:
        try:
            return ImageFont.truetype(path, size, index=idx)
        except Exception:
            continue
    return ImageFont.load_default()


def wordmark(img):
    f = font(330)
    text, track = "TTN", 18
    widths = [f.getlength(c) for c in text]
    total = sum(widths) + track * (len(text) - 1)
    x = (N - total) / 2
    cy = N * 0.47
    mask = Image.new("L", (N, N), 0)
    md = ImageDraw.Draw(mask)
    for c, w in zip(text, widths):
        md.text((x, cy), c, font=f, fill=255, anchor="lm")
        x += w + track
    glow = Image.new("RGBA", (N, N), (120, 170, 255, 0))
    glow.putalpha(mask.filter(ImageFilter.GaussianBlur(26)).point(lambda v: int(v * 0.9)))
    img = Image.alpha_composite(img, glow)
    shadow = Image.new("RGBA", (N, N), (0, 0, 20, 0))
    shadow.putalpha(mask.filter(ImageFilter.GaussianBlur(6)).point(lambda v: int(v * 0.6)))
    img = Image.alpha_composite(img, shadow.transform(shadow.size, Image.AFFINE, (1, 0, -4, 0, 1, -8)))
    # white-to-ice vertical gradient fill
    ys = np.linspace(0, 1, N)[:, None]
    gr = np.zeros((N, N, 4), dtype=np.uint8)
    gr[..., 0] = (255 - 40 * ys).astype(np.uint8)
    gr[..., 1] = (255 - 20 * ys).astype(np.uint8)
    gr[..., 2] = 255
    gr[..., 3] = 255
    fill = Image.fromarray(gr, "RGBA")
    fill.putalpha(mask)
    img = Image.alpha_composite(img, fill)
    # tagline-free; thin orbit arc under the letters as an accent
    d = ImageDraw.Draw(img)
    d.line([(N * 0.24, N * 0.70), (N * 0.76, N * 0.70)], fill=(160, 200, 255, 200), width=5)
    for px in (0.24, 0.5, 0.76):
        r = 10 if px == 0.5 else 7
        d.ellipse([N * px - r, N * 0.70 - r, N * px + r, N * 0.70 + r], fill=(235, 244, 255, 255))
    return img


def build():
    img = wordmark(stars(nebula()))
    m = Image.new("L", (N * 2, N * 2), 0)
    mg = int(N * 2 * 0.05)
    ImageDraw.Draw(m).rounded_rectangle([mg, mg, N * 2 - mg, N * 2 - mg], radius=int(N * 2 * 0.225), fill=255)
    m = m.resize((N, N), Image.LANCZOS)
    img.putalpha(m)
    return img


def main():
    icon = build()
    icon.save(OUT / "icon.png")
    icon.save(OUT / "icon.ico", sizes=[(s, s) for s in (16, 32, 48, 64, 128, 256)])
    if shutil.which("iconutil"):
        with tempfile.TemporaryDirectory() as t:
            iset = Path(t) / "AppIcon.iconset"
            iset.mkdir()
            for s in (16, 32, 128, 256, 512):
                icon.resize((s, s), Image.LANCZOS).save(iset / f"icon_{s}x{s}.png")
                icon.resize((s * 2, s * 2), Image.LANCZOS).save(iset / f"icon_{s}x{s}@2x.png")
            subprocess.run(["iconutil", "-c", "icns", str(iset), "-o", str(OUT / "icon.icns")], check=True)
    print("wrote", sorted(p.name for p in OUT.glob("icon.*")))


if __name__ == "__main__":
    main()
