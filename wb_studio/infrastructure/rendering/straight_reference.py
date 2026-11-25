"""The flat reference shirt the photo model copies the print's size from; never a published gallery slide.

The templates are our oversize shirt laid flat (assets/straight-oversize-v3, made by the image model from
assets/garments/black.png on 2026-11-09, white from the black one). Measured on them: the body is 716 px across at
the chest, taken as 54 cm; the front collar seam is lowest at y=472.
"""

import io

from PIL import Image

from printflow.products.shopper.infrastructure.gallery.geometry import load_print
from printflow.wb_studio.domain.print_box import print_size_cm
from printflow.wb_studio.paths import ASSETS

ROOT = ASSETS / "straight-oversize-v3"
BODY_CM = (54, 74)  # chest width, neck point to hem
PX_PER_CM = 716 / 54
CENTER_X = 600
FRONT_COLLAR_Y = 472
PRINT_TOP_CM = 5  # below the front collar seam


def prepare_straight_reference(art, color, config=None):
    if color not in ("white", "black"):
        raise ValueError(color)
    regular = bool((config or {}).get('template_regular_fit', False))
    path = (ASSETS / 'straight-regular-v2' if regular else ROOT) / f"{color}.png"
    # Existing regular flat: body x=276..924, collar bottom y=338, hem y=1120.
    # Same 54 cm chest calibration keeps the 30 cm artwork at the same width share.
    pixels_per_cm = 648 / 54 if regular else PX_PER_CM
    collar_y = 338 if regular else FRONT_COLLAR_Y
    base = Image.open(path).convert("RGBA")
    artwork = load_print(io.BytesIO(art))
    width, height = print_size_cm(artwork.width / artwork.height)
    px, py = round(width * pixels_per_cm), round(height * pixels_per_cm)
    ink = artwork.convert("RGBA").resize((px, py), Image.Resampling.LANCZOS)
    base.alpha_composite(ink, (CENTER_X - px // 2, round(collar_y + PRINT_TOP_CM * pixels_per_cm)))
    out = io.BytesIO()
    base.convert("RGB").save(out, format="PNG")
    return out.getvalue(), {
        "body_cm": list(BODY_CM),
        "width_cm": width,
        "height_cm": height,
        "top_cm": PRINT_TOP_CM,
        "angle_degrees": 0,
        "template": str(path),
        "fit": "regular" if regular else "oversize",
    }
