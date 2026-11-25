"""Ozon payloads for a card that is already on WB: same article, same title, same description.

One offer per size, because Ozon keeps every size as its own offer_id; the sizes of both colors of a design are
merged back into one card by the merge group, exactly like the older ozon-tee pipeline did. Category, type,
package and the attribute values come from `config["ozon"]`, which repeats what ozon-tee sends.
"""

import hashlib

# 4295 «Российский размер»: the dictionary values of category 200000933, as ozon-tee has them.
SIZE_VALUES = {
    "XS": {"dictionary_value_id": 35428, "value": "44"},
    "S": {"dictionary_value_id": 35429, "value": "46"},
    "M": {"dictionary_value_id": 35430, "value": "48"},
    "L": {"dictionary_value_id": 35431, "value": "50"},
    "XL": {"dictionary_value_id": 35432, "value": "52"},
    "XXL": {"dictionary_value_id": 35433, "value": "54"},
    "3XL": {"dictionary_value_id": 35576, "value": "56"},
}
GENDER_VALUES = {
    "female": [{"dictionary_value_id": 22881, "value": "Женский"}],
    "male": [{"dictionary_value_id": 22880, "value": "Мужской"}],
    "unisex": [{"dictionary_value_id": 22881, "value": "Женский"},
               {"dictionary_value_id": 22880, "value": "Мужской"}],  # fmt: skip
}
COLOR_NAMES = {"white": "белый", "black": "черный"}
COLOR_LABELS = {"white": "белая", "black": "чёрная"}
MAX_IMAGES = 15  # Ozon takes no more


def offer_id(vendor_code: str, size: str) -> str:
    """The WB article plus the size, which is what makes an Ozon offer unique."""
    return f"{vendor_code}-{size}".upper()[:50]


# Ozon refuses a card whose text carries hieroglyphs or other characters outside its alphabet:
# DESCRIPTION_DECLINE, «Описание товара содержит недопустимые символы и/или иероглифы». Such a product is
# never created and never gets a SKU, so the text is cleaned before it is sent (663 offers of the WB queue
# were lost to Japanese kanji in print descriptions, 2026-11-18).
KEPT_MARKS = " \n.,:;!?()[]{}-—–«»\"'/%№+&*°×…"


def plain_text(text: str) -> str:
    """Cyrillic, Latin, digits and ordinary marks; everything else (kanji, emoji, box drawing) is dropped."""
    kept = []
    for symbol in text or "":
        if symbol in KEPT_MARKS or symbol.isdigit():
            kept.append(symbol)
        elif symbol.isalpha() and ("Ѐ" <= symbol <= "ӿ" or symbol.isascii()):
            kept.append(symbol)
        else:
            kept.append(" ")
    lines = [" ".join(line.split()) for line in "".join(kept).split("\n")]
    text = "\n".join(lines)
    for empty in ("« »", "«»", '" "', "( )", "()"):  # the quotes the dropped word used to live in
        text = text.replace(empty, "")
    for odd in ((" ,", ","), (" .", "."), ("  ", " "), (" и ,", ","), (", ,", ",")):
        text = text.replace(*odd)
    return "\n".join(" ".join(line.split()) for line in text.split("\n")).strip()


def product_name(title: str, color: str, size: str) -> str:
    """The WB title as it is; the color and size are appended because every size is a separate offer."""
    return f"{plain_text(title)}, {COLOR_LABELS.get(color, color)}, размер {size}"[:500]


def series_name(text: str) -> str:
    """22390 «Название серии» takes letters, digits and a short list of marks; Ozon erases anything else."""
    kept = [symbol for symbol in text if symbol.isalnum() or symbol in " !?,:;()-/&\"'."]
    return " ".join("".join(kept).split())[:500]


def group_key(group: str, codes: list[str]) -> str:
    """One card for a whole WB merge group: the same value for every design, color and size in it."""
    source = group.strip() or "|".join(sorted(code.upper() for code in codes))
    return hashlib.sha256(source.encode()).hexdigest()[:16].upper()


def color_variant(color: str, position: int | None, size: int) -> str:
    """10097 «Название цвета». Designs share a card, so a variant says which design it is: «2 белая».

    Without it the second design's white would be the same variant as the first design's white and Ozon would
    keep only one of them, exactly as the shopper cards do it.
    """
    label = COLOR_LABELS.get(color, color)
    return label if position is None else f"{position:0{len(str(size))}d} {label}"


def attributes(card: dict, ozon: dict, *, color: str, size: str, name: str, group: str, variant: str) -> list[dict]:
    """Everything ozon-tee sets by hand, with this card's own name, description, color, size and gender."""
    audience = card.get("audience") or "unisex"
    values = [
        (4180, [{"value": name}]),                                   # Название товара
        (4191, [{"value": plain_text(card["description"])}]),         # Аннотация
        (8292, [{"value": group}]),                                  # Объединить на одной карточке
        (22390, [{"value": series_name(plain_text(card["title"]))}]),  # Объединить в похожие товары
        (9163, GENDER_VALUES.get(audience, GENDER_VALUES["unisex"])),  # Пол
        (9024, [{"value": offer_id(card["codes"][color], size)}]),   # Код продавца
        (4295, [SIZE_VALUES[size]]),                                 # Российский размер
        (9533, [{"value": size}]),                                   # Размер производителя
        (10096, [{"value": COLOR_NAMES.get(color, color)}]),         # Цвет товара
        (10097, [{"value": variant}]),                               # Название цвета
    ]
    values += [(int(key), value) for key, value in (ozon.get("attributes") or {}).items()]
    return [{"complex_id": 0, "id": attribute, "values": value} for attribute, value in values]


def card_items(card: dict, ozon: dict, sizes: list[str], *, group: str,
               position: int | None = None, group_size: int = 1) -> list[dict]:
    """Every offer of one WB card: each color in each size, ready for POST /v3/product/import.

    `group` is the value that joins the offers on one Ozon card; with several designs on that card `position`
    says which design this is, so their variants stay apart.
    """
    unknown = [size for size in sizes if size not in SIZE_VALUES]
    if unknown:
        raise ValueError(f"Неизвестные размеры для Ozon: {', '.join(unknown)}")
    if not card.get("title") or not card.get("description"):
        raise ValueError(f"У карточки {card.get('number')} нет названия или описания")
    items = []
    for color, vendor in card["codes"].items():
        images = [url for url in (card["images"].get(color) or []) if url][:MAX_IMAGES]
        if not images:
            raise ValueError(f"У карточки {card.get('number')} нет фотографий цвета {color}")
        for size in sizes:
            name = product_name(card["title"], color, size)
            items.append({
                "offer_id": offer_id(vendor, size),
                "name": name,
                "description_category_id": ozon["category_id"],
                "type_id": ozon["type_id"],
                "currency_code": "RUB",
                "language": "DEFAULT",
                "price": str(ozon["price"].get(size) or ozon["price"]["default"]),
                "vat": str(ozon["vat"]),
                "width": ozon["package"]["width_mm"],
                "height": ozon["package"]["height_mm"],
                "depth": ozon["package"]["depth_mm"],
                "dimension_unit": "mm",
                "weight": ozon["package"]["weight_g"],
                "weight_unit": "g",
                "images": images,
                "attributes": attributes(card, ozon, color=color, size=size, name=name, group=group,
                                         variant=color_variant(color, position, group_size)),
                "barcode": "",
                "pdf_list": [],
                "promotions": [],
            })
    return items


def group_items(cards: list[dict], ozon: dict, sizes: list[str], group: str = "") -> list[dict]:
    """Every offer of a WB merge group: the designs that share a WB card share an Ozon card too.

    The designs keep their own articles, titles, descriptions and photos; only the variant name carries their
    place in the group, the way the shopper cards do it.
    """
    ordered = sorted(cards, key=lambda card: card.get("number") or 0)
    codes = [code for card in ordered for code in card["codes"].values()]
    key = group_key(group, codes)
    items = []
    for position, card in enumerate(ordered, start=1):
        items += card_items(card, ozon, sizes, group=key,
                            position=position if len(ordered) > 1 else None, group_size=len(ordered))
    return items
