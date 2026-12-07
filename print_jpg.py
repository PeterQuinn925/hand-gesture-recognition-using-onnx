#!/usr/bin/env python3
"""Print JPG images on an EM5822H (58mm ESC/POS) thermal printer.

Install:
    pip install pillow python-escpos
    pip install pywin32          # Windows only, for the "win" backend

Examples:
    python print_jpg.py photo.jpg --printer "win:Generic / Text Only"
    python print_jpg.py photo.jpg --preview                       (saves preview.png, no print)
    python print_jpg.py photo.jpg --caption-style band            (white strip instead of outlined text)
    python print_jpg.py photo.jpg --no-caption
    python print_jpg.py photo.jpg --printer file:/dev/usb/lp0     (Raspberry Pi)
"""
import argparse
import datetime
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

PAPER_WIDTH_DOTS = 384  # 58mm paper at 203 dpi. Try 448 if yours is wider.
DEFAULT_CAPTION = "The MADE, Oakland"

# Bold fonts to try, in order (Windows, Linux/Raspberry Pi, macOS).
FONT_CANDIDATES = [
    "arialbd.ttf",
    "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def load_font(size):
    for name in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)  # Pillow 10.1+ scalable fallback


def atkinson(gray):
    """Atkinson dithering: higher contrast and less black coverage than Floyd-Steinberg,
    which suits thermal paper (less heat load, less smearing in dark areas)."""
    w, h = gray.size
    px = [float(v) for v in gray.tobytes()]
    for y in range(h):
        row = y * w
        for x in range(w):
            i = row + x
            old = px[i]
            new = 255.0 if old >= 128 else 0.0
            px[i] = new
            err = (old - new) / 8.0
            if err == 0.0:
                continue
            if x + 1 < w:
                px[i + 1] += err
            if x + 2 < w:
                px[i + 2] += err
            if y + 1 < h:
                if x > 0:
                    px[i + w - 1] += err
                px[i + w] += err
                if x + 1 < w:
                    px[i + w + 1] += err
            if y + 2 < h:
                px[i + 2 * w] += err
    out = Image.new("L", (w, h))
    out.frombytes(bytes(int(max(0, min(255, v))) for v in px))
    return out.convert("1", dither=Image.NONE)


def add_caption(img, left_text, right_text, style="outline"):
    """Draw the caption on the already-dithered 1-bit image so the text stays crisp.

    style="band":    a solid white strip across the bottom with black text. Always readable.
    style="outline": black text with a thick white outline directly over the photo.
    """
    img = img.convert("1")
    w, h = img.size
    margin = 8
    gap = 12

    # Shrink the font until both pieces fit on one line.
    size = 30
    while size > 12:
        font = load_font(size)
        lw = font.getlength(left_text)
        rw = font.getlength(right_text) if right_text else 0
        if lw + rw + gap + 2 * margin <= w:
            break
        size -= 1
    left, top, right, bottom = font.getbbox(left_text)
    text_h = bottom - top

    draw = ImageDraw.Draw(img)
    stroke = 0
    if style == "band":
        pad = 8
        band_h = text_h + 2 * pad
        draw.rectangle([0, h - band_h, w, h], fill=255)
        draw.line([0, h - band_h, w, h - band_h], fill=0, width=2)  # thin rule above the text
        y = h - band_h + pad - top
    else:
        stroke = 3
        y = h - margin - stroke - text_h - top

    kw = dict(font=font, fill=0, stroke_width=stroke, stroke_fill=255)
    draw.text((margin + stroke, y), left_text, **kw)
    if right_text:
        draw.text((w - margin - stroke - font.getlength(right_text), y), right_text, **kw)
    return img


def prepare_image(path, width=PAPER_WIDTH_DOTS, rotate=None, gamma=1.6,
                  dither="atkinson", sharpen=True,
                  caption=DEFAULT_CAPTION, date_text=None, caption_style="outline"):
    """Load a JPG and convert it to a 1-bit dithered image sized for the printer."""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    img = img.convert("L")
    # Landscape photos print small on narrow paper; rotating makes them fill the width.
    if rotate or (rotate is None and img.width > img.height):
        img = img.rotate(90, expand=True)
    ratio = width / img.width
    img = img.resize((width, max(1, int(img.height * ratio))), Image.LANCZOS)
    img = ImageOps.autocontrast(img, cutoff=2)
    # Thermal paper prints much darker than a screen shows, so lighten the midtones first.
    if gamma != 1.0:
        lut = [int(255 * ((i / 255.0) ** (1.0 / gamma))) for i in range(256)]
        img = img.point(lut)
    if sharpen:
        img = img.filter(ImageFilter.UnsharpMask(radius=1.5, percent=80, threshold=2))
    if dither == "atkinson":
        img = atkinson(img)
    elif dither == "floyd":
        img = img.convert("1")  # Pillow's default is Floyd-Steinberg
    else:
        img = img.convert("1", dither=Image.NONE)  # plain threshold

    if caption:
        if date_text is None:
            date_text = datetime.date.today().strftime("%m/%d/%y")
        img = add_caption(img, caption, date_text, style=caption_style)
    return img


def open_printer(spec):
    kind, _, rest = spec.partition(":")
    if kind == "win":
        from escpos.printer import Win32Raw
        return Win32Raw(rest)
    if kind == "usb":
        from escpos.printer import Usb
        vid, pid = rest.split(":")
        return Usb(int(vid, 16), int(pid, 16))
    if kind == "file":
        from escpos.printer import File
        return File(rest)
    raise ValueError("printer must look like win:NAME, usb:VID:PID or file:/dev/usb/lp0")


def print_image(printer, img, feed_lines=4, heat=None, fragment_height=128):
    """heat = (max_heating_dots, heating_time, heating_interval) sent as ESC 7 n1 n2 n3.
    Lower n1 prints fewer dots at once (less peak current, good for a weak supply);
    higher n2 burns darker. Printer defaults are roughly 7, 80, 2."""
    printer._raw(b"\x1b@")  # reset the printer to a known state
    if heat:
        printer._raw(b"\x1b7" + bytes(heat))
    # Smaller fragments keep each data block well inside the printer's buffer.
    printer.image(img, impl="bitImageRaster", center=True, fragment_height=fragment_height)
    printer.text("\n" * feed_lines)  # push the print past the tear bar
    printer.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--printer", default="win:Generic / Text Only",
                    help="win:NAME | usb:VID:PID | file:PATH")
    ap.add_argument("--width", type=int, default=PAPER_WIDTH_DOTS)
    ap.add_argument("--rotate", action="store_true", default=None,
                    help="force 90 degree rotation (default: rotate landscape images automatically)")
    ap.add_argument("--no-rotate", dest="rotate", action="store_false")
    ap.add_argument("--gamma", type=float, default=1.6,
                    help="above 1 lightens midtones (default 1.6); try 1.3 to 2.2")
    ap.add_argument("--dither", choices=["atkinson", "floyd", "none"], default="atkinson")
    ap.add_argument("--no-sharpen", dest="sharpen", action="store_false")
    ap.add_argument("--caption", default=DEFAULT_CAPTION, help=f'caption text (default "{DEFAULT_CAPTION}")')
    ap.add_argument("--no-caption", dest="caption", action="store_const", const=None)
    ap.add_argument("--caption-style", choices=["band", "outline"], default="outline")
    ap.add_argument("--date", dest="date_text", help="override the MM/DD/YY text (default: today)")
    ap.add_argument("--heat", help="n1,n2,n3 for ESC 7, for example 3,100,4")
    ap.add_argument("--fragment", type=int, default=128, help="rows per data block (default 128)")
    ap.add_argument("--preview", action="store_true", help="save preview.png instead of printing")
    args = ap.parse_args()

    img = prepare_image(args.image, width=args.width, rotate=args.rotate, gamma=args.gamma,
                        dither=args.dither, sharpen=args.sharpen, caption=args.caption,
                        date_text=args.date_text, caption_style=args.caption_style)
    if args.preview:
        img.save("preview.png")
        print(f"Saved preview.png ({img.width}x{img.height})")
        return
    heat = tuple(int(v) for v in args.heat.split(",")) if args.heat else None
    print_image(open_printer(args.printer), img, heat=heat, fragment_height=args.fragment)
    print("Sent to printer.")


if __name__ == "__main__":
    sys.exit(main())
