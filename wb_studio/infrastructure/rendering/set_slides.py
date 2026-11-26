"""The frames of a set gallery that are built by code: the cover (frame 1) and every shirt apart (frame 3).

No image model touches them, so every print is exactly the print file and every word is spelled right. The shirts
are our flat regular-fit reference with the print laid at 30 cm (straight_reference), cut off its gray backdrop.
Frames are 1200x1600, as the information slides.
"""

import io

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from printflow.wb_studio.infrastructure.rendering.info_slides import font
from printflow.wb_studio.infrastructure.rendering.straight_reference import prepare_straight_reference

SIZE = (1200, 1600)
INK = (34, 31, 28)
MUTED = (104, 98, 90)
BADGE = (196, 34, 38)
BACKDROP = 216  # the flat reference shirts stand on an even (216, 216, 216) gray
WORDS = ("футболка", "футболки", "футболок", "майка", "майки", "оверсайз", "с принтом", "принт")


def shirt(art: bytes, color: str) -> Image.Image:
    """The flat shirt with its print, the gray backdrop cut away (flood fill from the corners)."""
    raw, _ = prepare_straight_reference(art, color, {"template_regular_fit": True})
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    marked = image.copy()
    marker = (255, 0, 255)
    for corner in ((0, 0), (image.width - 1, 0), (0, image.height - 1), (image.width - 1, image.height - 1)):
        if marked.getpixel(corner) != marker:
            ImageDraw.floodfill(marked, corner, marker, thresh=10)
    red, green, blue = marked.split()
    hit = ImageChops.multiply(ImageChops.multiply(red.point(lambda v: 255 if v == 255 else 0),
                                                  green.point(lambda v: 255 if v == 0 else 0)),
                              blue.point(lambda v: 255 if v == 255 else 0))
    alpha = ImageChops.invert(hit).filter(ImageFilter.GaussianBlur(1.2))  # soft edge, no gray fringe
    cut = image.convert("RGBA")
    cut.putalpha(alpha)
    return cut.crop(cut.getbbox())


def theme_line(theme: str) -> str:
    """«футболка с котами» -> «С котами»: the cover already says it is a set of shirts."""
    text = " ".join(str(theme or "").split())
    lowered = text.lower()
    for word in WORDS:
        if lowered.startswith(word + " "):
            text, lowered = text[len(word) + 1:], lowered[len(word) + 1:]
    text = text.strip(" -—«»\"")
    return (text[:1].upper() + text[1:]) if text else ""


def backdrop() -> Image.Image:
    """A soft studio wall: lighter in the middle, darker to the edges."""
    canvas = Image.new("RGB", SIZE, (238, 234, 228))
    glow = Image.new("L", SIZE, 0)
    ImageDraw.Draw(glow).ellipse((-200, 200, SIZE[0] + 200, SIZE[1] + 300), fill=255)
    glow = glow.filter(ImageFilter.GaussianBlur(220))
    light = Image.new("RGB", SIZE, (250, 248, 244))
    return Image.composite(light, canvas, glow)


def shadowed(canvas: Image.Image, piece: Image.Image, at: tuple[int, int]) -> None:
    shadow = Image.new("RGBA", piece.size, (0, 0, 0, 0))
    shadow.putalpha(piece.getchannel("A").point(lambda a: a * 0.22))
    shadow = shadow.filter(ImageFilter.GaussianBlur(22))
    canvas.alpha_composite(shadow, (at[0] + 8, at[1] + 16))
    canvas.alpha_composite(piece, at)


def fitted(text: str, width: int, size: int, bold: bool = True):
    """The largest font up to `size` that keeps the line inside `width`."""
    while size > 24:
        face = font(size, bold)
        if face.getlength(text) <= width:
            return face
        size -= 4
    return font(size, bold)


def jpeg(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.convert("RGB").save(out, format="JPEG", quality=92)
    return out.getvalue()


def cover(shirts: list[Image.Image], theme: str) -> bytes:
    """Frame 1: the shirts fanned out (first at the back), «НАБОР ФУТБОЛОК», the theme and a «N шт» badge."""
    canvas = backdrop().convert("RGBA")
    draw = ImageDraw.Draw(canvas)
    title = "НАБОР ФУТБОЛОК"
    face = fitted(title, 1040, 120)
    draw.text((SIZE[0] // 2, 120), title, font=face, fill=INK, anchor="mm")
    line = theme_line(theme)
    if line:
        sub = fitted(f"«{line}»", 1000, 72, bold=False)
        draw.text((SIZE[0] // 2, 222), f"«{line}»", font=sub, fill=MUTED, anchor="mm")
    count = len(shirts)
    # where each shirt's top-left goes, as shares of the frame: back-left to front-right
    places = {2: [(0.02, 0.22), (0.36, 0.42)], 3: [(0.0, 0.20), (0.21, 0.33), (0.42, 0.46)]}[count]
    width = round(SIZE[0] * (0.58 if count == 3 else 0.62))
    for piece, (x, y) in zip(shirts, places, strict=True):
        scaled = piece.resize((width, round(piece.height * width / piece.width)), Image.Resampling.LANCZOS)
        shadowed(canvas, scaled, (round(SIZE[0] * x), round(SIZE[1] * y)))
    # the badge, top right, over everything
    box = (900, 290, 1160, 550)
    draw = ImageDraw.Draw(canvas)
    draw.ellipse((box[0] + 6, box[1] + 10, box[2] + 6, box[3] + 10), fill=(0, 0, 0, 50))
    draw.ellipse(box, fill=BADGE, outline=(255, 255, 255), width=8)
    number, unit = font(118, True), font(54, True)
    total = number.getlength(str(count)) + 8 + unit.getlength("шт")
    left, base = (box[0] + box[2]) / 2 - total / 2, (box[1] + box[3]) / 2 + 38
    draw.text((left, base), str(count), font=number, fill=(255, 255, 255), anchor="ls")
    draw.text((left + number.getlength(str(count)) + 8, base), "шт", font=unit, fill=(255, 255, 255), anchor="ls")
    return jpeg(canvas)


def lineup(shirts: list[Image.Image]) -> bytes:
    """Frame 3: every shirt of the set on its own, large, with its number: the buyer sees each print clearly."""
    canvas = backdrop().convert("RGBA")
    draw = ImageDraw.Draw(canvas)
    draw.text((SIZE[0] // 2, 90), "ЧТО В НАБОРЕ", font=fitted("ЧТО В НАБОРЕ", 900, 88), fill=INK, anchor="mm")
    count = len(shirts)
    # (left, top, width) of each shirt: two on the top row and one below for three, two side by side for two
    slots = {2: [(40, 330, 540), (620, 330, 540)], 3: [(40, 200, 540), (620, 200, 540), (330, 860, 540)]}[count]
    for number, (piece, (x, y, width)) in enumerate(zip(shirts, slots, strict=True), 1):
        scaled = piece.resize((width, round(piece.height * width / piece.width)), Image.Resampling.LANCZOS)
        shadowed(canvas, scaled, (x, y))
        circle = (x + 18, y + 18, x + 118, y + 118)
        draw = ImageDraw.Draw(canvas)
        draw.ellipse(circle, fill=INK)
        draw.text(((circle[0] + circle[2]) // 2, (circle[1] + circle[3]) // 2 - 2), str(number),
                  font=font(62, True), fill=(255, 255, 255), anchor="mm")
    return jpeg(canvas)


def fit_frame(raw: bytes) -> bytes:
    """A generated photo to the gallery frame: cover-crop to 3:4, then 1200x1600."""
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    target = SIZE[0] / SIZE[1]
    if image.width / image.height > target:
        width = round(image.height * target)
        left = (image.width - width) // 2
        image = image.crop((left, 0, left + width, image.height))
    else:
        height = round(image.width / target)
        top = (image.height - height) // 3  # keep the heads: take less from the top than from the bottom
        image = image.crop((0, top, image.width, top + height))
    return jpeg(image.resize(SIZE, Image.Resampling.LANCZOS))
