"""Generate The Telescope Net app icon (build/icon.png, .icns, .ico).

A real Hubble photo (build/icon/source) behind a "TTN" wordmark. Outputs are committed; re-run only to change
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


SRC = Path(__file__).resolve().parent / "source" / "ngc346_hubble.jpg"


def backdrop(cy_frac=0.509):
    """Real Hubble photo (see source/CREDITS.md) with a soft dark band behind the wordmark."""
    img = Image.open(SRC).convert("RGB").resize((N, N), Image.LANCZOS)
    ys = np.linspace(0, 1, N)[:, None]
    scrim = np.exp(-(((ys - cy_frac) / 0.17) ** 2)) * 0.62
    arr = np.asarray(img, dtype=float) * (1 - scrim[..., None])
    return Image.fromarray(arr.astype(np.uint8)).convert("RGBA")


def font(size):
    for path, idx in [("/System/Library/Fonts/Avenir Next.ttc", 8),   # Heavy
                      ("/System/Library/Fonts/Supplemental/Arial Black.ttf", 0),
                      ("/System/Library/Fonts/Helvetica.ttc", 1)]:
        try:
            return ImageFont.truetype(path, size, index=idx)
        except Exception:
            continue
    return ImageFont.load_default()


def wordmark(img, cy_frac=0.509):
    f = font(250)
    text, track = "TTN", 18
    widths = [f.getlength(c) for c in text]
    total = sum(widths) + track * (len(text) - 1)
    x = (N - total) / 2
    cy = N * cy_frac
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
    return img


def build(cy_frac=0.509):
    img = wordmark(backdrop(cy_frac), cy_frac)
    m = Image.new("L", (N * 2, N * 2), 0)
    mg = int(N * 2 * 0.05)
    ImageDraw.Draw(m).rounded_rectangle([mg, mg, N * 2 - mg, N * 2 - mg], radius=int(N * 2 * 0.225), fill=255)
    m = m.resize((N, N), Image.LANCZOS)
    img.putalpha(m)
    return img


def with_setup_label(icon):
    """The app icon with a SETUP banner across the bottom, for the installer."""
    img = icon.copy()
    W = img.width
    band_h = int(W * 0.17)
    y0 = int(W * 0.95) - band_h
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([int(W * 0.14), y0, int(W * 0.86), y0 + band_h],
                        radius=band_h // 2, fill=(70, 120, 235, 255))
    f = None
    for path, idx in [("/System/Library/Fonts/Helvetica.ttc", 0),
                      ("C:/Windows/Fonts/arialbd.ttf", 0),
                      ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0)]:
        try:
            f = ImageFont.truetype(path, int(band_h * 0.62), index=idx)
            break
        except OSError:
            continue
    f = f or ImageFont.load_default()
    d.text((W // 2, y0 + band_h // 2), "SETUP", font=f, fill=(255, 255, 255, 255), anchor="mm")
    return img


def write_set(icon, stem):
    icon.save(OUT / f"{stem}.png")
    icon.save(OUT / f"{stem}.ico", sizes=[(s, s) for s in (16, 32, 48, 64, 128, 256)])
    if shutil.which("iconutil"):
        with tempfile.TemporaryDirectory() as t:
            iset = Path(t) / "AppIcon.iconset"
            iset.mkdir()
            for sz in (16, 32, 128, 256, 512):
                icon.resize((sz, sz), Image.LANCZOS).save(iset / f"icon_{sz}x{sz}.png")
                icon.resize((sz * 2, sz * 2), Image.LANCZOS).save(iset / f"icon_{sz}x{sz}@2x.png")
            subprocess.run(["iconutil", "-c", "icns", str(iset), "-o", str(OUT / f"{stem}.icns")], check=True)


def main():
    write_set(build(), "icon")
    # Installer variant: wordmark centred in the space above the SETUP banner.
    write_set(with_setup_label(build(0.449)), "icon-setup")
    print("wrote", sorted(p.name for p in OUT.glob("icon*.*")))


if __name__ == "__main__":
    main()
