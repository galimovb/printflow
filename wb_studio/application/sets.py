"""wb_set: a gallery for a set of 2-3 shirts of one theme, drawn on our own mockup templates.

A set is a few finished prints of one theme, each on a shirt of its own color (white or black, mixed in one set as
the sellers do). One job draws one gallery of one people variant — men only, women only or mixed — so the variants
of a set are independent jobs with their own retries:

1. the cover: the shirts fanned out, «НАБОР ФУТБОЛОК», the theme and a «N шт» badge — built by code;
2. the shirts on 2-3 different people standing together — one image request on template photos;
3. every shirt on its own, large and numbered — built by code;
4. the shirts on another 2-3 people in other poses — one image request;
5-6. the information slides every card has.

The code frames carry the print files as they are, so their prints are exact. Each group photo is checked by the
vision model against the print files (person by person); a spoiled one is drawn once more and a second spoiled
one fails the job, as in template_mockup. Every finished frame is kept in the job, so a retry continues from it.
"""

import asyncio
import copy
import json
import random
import uuid
from urllib.parse import urlsplit

from printflow.domain.errors import PermanentError
from printflow.domain.models import JobKind, JobStatus
from printflow.wb_studio.config import build_config
from printflow.wb_studio.domain.models import PRODUCT
from printflow.wb_studio.infrastructure import usage
from printflow.wb_studio.infrastructure.generation import Generator
from printflow.wb_studio.infrastructure.images import data_url, on_gray, shrunk
from printflow.wb_studio.infrastructure.rendering import set_slides
from printflow.wb_studio.infrastructure.rendering.info_slides import info_slide
from printflow.wb_studio.infrastructure.template_library import BACK_HERO, REMOVED

AUDIENCES = {"male": "Мужчины", "female": "Девушки", "mixed": "Смешанный"}
GROUP_FRAMES = (1, 3)  # frame indexes drawn on people; 0 and 2 are built by code, 4-5 are the slides
FRAMES = 6
MAX_GROUP_ATTEMPTS = 2  # a spoiled print is drawn once more; a second spoiled one fails the job
ORDINAL = {1: "first", 2: "second", 3: "third"}


def genders(audience: str, count: int) -> list[str]:
    """Who wears shirt 1, 2, 3: one gender, or for a mixed set a woman and a man in turn."""
    if audience == "mixed":
        return ["female", "male", "female"][:count] if count == 3 else ["female", "male"]
    return [audience] * count


def group_prompt(colors: list[str], feedback: str = "") -> str:
    count = len(colors)
    people = ", ".join(f"person {i} from IMAGE {i}" for i in range(1, count + 1))
    shirts = "; ".join(
        f"person {i} wears exactly the {colors[i - 1]} T-shirt of IMAGE {count + i} with its print"
        for i in range(1, count + 1))
    text = (
        f"Create ONE photorealistic studio photo of {count} different people standing together side by side, "
        f"left to right in this order: {people}. Show them from the head to the hips, facing the camera, close "
        "together like friends in one shared light neutral setting, natural soft light. Keep each person's face, "
        "hair, skin tone and body exactly as in their photo. "
        f"Dress them in the reference shirts: {shirts}. Each shirt keeps its fabric color, a regular fit with short "
        "sleeves, and its print exactly as on the reference: the same picture, colors and every letter, the same "
        "size share of the chest, centered on the chest, never mirrored, cropped, redrawn or swapped between people. "
        "No other prints, logos, text, watermarks, frames or collage seams anywhere."
    )
    if feedback:
        text += " CORRECTION AFTER THE PREVIOUS ATTEMPT: " + feedback + " Fix exactly this."
    return text


def check_prompt(count: int) -> str:
    return (
        f"IMAGES 1-{count} are print files (print 1, 2, ...) on the fabric color of their shirt. "
        f"IMAGE {count + 1} is a photo of {count} people standing side by side. For each person from LEFT to RIGHT, "
        "person i must wear print i: compare their chest print with that print file. It is spoiled if any letter "
        "or word differs, an element is missing, added, mirrored or replaced, the colors changed, it is a different "
        "print or it is not visible. Small perspective, folds and lighting are fine. "
        'Answer only JSON: {"people": [{"person": 1, "ok": true, "reason": ""}, ...]} with one entry per person, '
        "reason in Russian when not ok."
    )


class ShirtSets:
    def __init__(self, repository, cards, env):
        self.repo = repository
        self.cards = cards
        self.env = env
        self.pool_cache: dict[str, list[dict]] = {}

    # --- what a set can be made of ------------------------------------------------------

    def theme_prints(self) -> dict[str, list[dict]]:
        """Finished cards with print files, by theme: what a set is picked from."""
        themes: dict[str, list[dict]] = {}
        for row in self.repo.wb_print_rows("all", limit=100000):
            prints = {color: url for color, url in (row.get("prints") or {}).items() if url}
            if not prints or not row.get("theme"):
                continue
            themes.setdefault(row["theme"], []).append({
                "card_id": row["id"], "number": row["design_number"], "title": row.get("title") or "",
                "prints": prints, "on_wb": row.get("on_wb", False),
            })  # fmt: skip
        return themes

    def themes(self) -> list[dict]:
        return sorted(({"theme": theme, "prints": len(items)} for theme, items in self.theme_prints().items()
                       if len(items) >= 2), key=lambda row: (-row["prints"], row["theme"]))  # fmt: skip

    def prints(self, theme: str) -> list[dict]:
        return self.theme_prints().get(theme, [])

    # --- the queue ------------------------------------------------------------------

    def enqueue(self, theme: str, items: list[dict], audiences: list[str]) -> dict:
        """One job per people variant of one set. items: [{card_id, color}], 2-3 different prints."""
        if not 2 <= len(items) <= 3:
            raise PermanentError("В комплекте 2 или 3 футболки")
        if len({item["card_id"] for item in items}) != len(items):
            raise PermanentError("Принты комплекта должны быть разными")
        audiences = [a for a in dict.fromkeys(audiences) if a in AUDIENCES]
        if not audiences:
            raise PermanentError("Выберите хотя бы один вариант людей")
        known = {item["card_id"]: item for item in self.prints(theme)}
        shirts = []
        for item in items:
            card = known.get(item["card_id"])
            if not card:
                raise PermanentError("Принт не найден в этой теме: " + str(item["card_id"]))
            if item["color"] not in card["prints"]:
                raise PermanentError(f"У принта №{card['number']} нет файла для цвета {item['color']}")
            shirts.append({"card_id": card["card_id"], "number": card["number"], "title": card["title"],
                           "color": item["color"], "print": card["prints"][item["color"]]})  # fmt: skip
        set_id = uuid.uuid4().hex[:12]
        queued = []
        for audience in audiences:
            payload = {"kind": JobKind.WB_SET.value, "set_id": set_id, "theme": theme, "audience": audience,
                       "items": shirts}  # fmt: skip
            job, _ = self.repo.create(payload, product=PRODUCT, external_id=f"set:{set_id}:{audience}")
            queued.append({"job": job.id, "audience": audience})
        return {"set_id": set_id, "queued": queued}

    def rows(self, limit: int = 300) -> list[dict]:
        """Sets, newest first, each with the state and gallery of its variants."""
        sets: dict[str, dict] = {}
        jobs = [job for job in self.repo.all(PRODUCT) if job.kind == JobKind.WB_SET]
        for job in sorted(jobs, key=lambda j: j.created_at or "", reverse=True):
            payload = job.payload
            entry = sets.setdefault(payload["set_id"], {
                "set_id": payload["set_id"], "theme": payload["theme"], "created_at": job.created_at,
                "items": [{k: item[k] for k in ("number", "title", "color", "print")} for item in payload["items"]],
                "variants": []})  # fmt: skip
            result = job.result or {}
            entry["variants"].append({
                "job": job.id, "audience": payload["audience"], "status": job.status.value,
                "stage": job.stage or "", "error": (job.error or "")[:300],
                "images": [result.get("frames", {}).get(str(i)) for i in range(FRAMES)],
                "problems": result.get("problems") or {},
            })  # fmt: skip
        return list(sets.values())[:limit]

    # --- the job --------------------------------------------------------------------

    async def make(self, job, save):
        payload = job.payload
        state = copy.deepcopy(job.result or {})
        state.setdefault("frames", {})
        config = build_config(["white", "black"], "template_mockup", 1)
        config.update(template_regular_fit=True)
        usage.card.set({"job": job.id, "design": 0, "theme": payload["theme"], "algorithm": "set",
                        "kind": "set_gallery"})  # fmt: skip
        generator = self.cards.generator_override or Generator(self.env, config)
        items = payload["items"]
        arts = [await self.print_file(item["print"]) for item in items]
        colors = [item["color"] for item in items]
        shirts = None

        async def keep(index: int, raw: bytes) -> None:
            key = f"sets/{payload['set_id']}/{payload['audience']}/{index + 1:02}.jpg"
            state["frames"][str(index)] = await self.cards.storage.put(self.bucket(), key, raw, "image/jpeg")
            save(f"frame_{index + 1}", state)

        if "0" not in state["frames"] or "2" not in state["frames"]:
            shirts = await asyncio.to_thread(lambda: [set_slides.shirt(a, c) for a, c in zip(arts, colors, strict=True)])
            if "0" not in state["frames"]:
                await keep(0, set_slides.cover(shirts, payload["theme"]))
            if "2" not in state["frames"]:
                await keep(2, set_slides.lineup(shirts))
        for index in (4, 5):
            if str(index) not in state["frames"]:
                await keep(index, info_slide(index, colors[0], config))
        for index in GROUP_FRAMES:
            if str(index) not in state["frames"]:
                await keep(index, await self.group(generator, payload, state, index, arts, colors, save))
        state["images"] = [state["frames"][str(i)] for i in range(FRAMES)]
        return state

    async def group(self, generator, payload, state, index, arts, colors, save) -> bytes:
        """One photo of the set on different people; checked, drawn once more if a print is spoiled."""
        chosen = state.setdefault("people", {})
        if str(index) not in chosen:
            used = {pid for picks in chosen.values() for pid in picks}
            chosen[str(index)] = await self.pick_people(payload, index, len(colors), used)
            save("people_chosen", state)
        people = chosen[str(index)]
        photos = [await self.person_photo(pid, color) for pid, color in zip(people, colors, strict=True)]
        side = generator.frame_input_side
        products = [shrunk(set_slides.prepare_straight_reference(art, color, {"template_regular_fit": True})[0], side)
                    for art, color in zip(arts, colors, strict=True)]
        files = [(f"person-{i + 1}.png", shrunk(photo, side), "image/png") for i, photo in enumerate(photos)]
        files += [(f"shirt-{i + 1}-{color}.png", raw, "image/png")
                  for i, (raw, color) in enumerate(zip(products, colors, strict=True))]
        attempts = state.setdefault("attempts", {})
        problems = state.setdefault("problems", {})
        feedback = "; ".join(problems.get(str(index), []))
        while True:
            async with self.cards.photo_slots:
                raw = await self.cards.with_photo_timeout(generator.edit(
                    files, group_prompt(colors, feedback), quality=generator.template_quality, size="1024x1536",
                    purpose="set_group", model=generator.frame_model))
            attempts[str(index)] = attempts.get(str(index), 0) + 1
            bad = await self.check(generator, arts, colors, raw) if generator.frame_check else []
            if not bad:
                problems.pop(str(index), None)
                return set_slides.fit_frame(raw)
            problems[str(index)] = bad
            save("frame_rejected", state)
            if attempts[str(index)] >= MAX_GROUP_ATTEMPTS:
                raise PermanentError(f"Кадр {index + 1}: принт испорчен и после повтора — " + "; ".join(bad))
            feedback = "; ".join(bad)

    async def check(self, generator, arts, colors, raw) -> list[str]:
        """Person by person, is the chest print the print file of their shirt. Returns the problems found."""
        content = [{"type": "text", "text": check_prompt(len(arts))}]
        for art, color in zip(arts, colors, strict=True):
            fabric = "#ffffff" if color == "white" else "#111111"
            content.append({"type": "image_url", "image_url": {"url": data_url(on_gray(art, fabric)), "detail": "high"}})
        content.append({"type": "image_url", "image_url": {"url": data_url(shrunk(raw, 1536), "image/png"),
                                                           "detail": "high"}})  # fmt: skip
        answer = await generator.chat_json(content, model=generator.analysis_model, purpose="set_check")
        verdicts = {int(p.get("person", 0)): p for p in (answer.get("people") or []) if isinstance(p, dict)}
        bad = []
        for person in range(1, len(arts) + 1):
            verdict = verdicts.get(person)
            if not verdict:
                bad.append(f"человек {person}: проверка не дала ответа")
            elif not verdict.get("ok"):
                bad.append(f"человек {person}: {verdict.get('reason') or 'принт не совпадает'}")
        return bad

    # --- people and files -------------------------------------------------------------

    async def pool(self, gender: str) -> list[dict]:
        """Front-facing template photos of one gender, each with a white and a black shirt."""
        if gender in self.pool_cache:
            return self.pool_cache[gender]
        library = self.cards.templates
        bucket = library.buckets[gender]
        people = []
        if gender == "male":
            removed = REMOVED.get("male", set())
            for number in range(1, library.series + 1):
                if number in BACK_HERO.get("male", set()) or (number, 1) in removed:
                    continue
                people.append({"id": f"male:{number}", "bucket": bucket,
                               "files": {c: f"series_{number}/{c}/01_hero.png" for c in ("white", "black")}})
        else:
            listing = await asyncio.to_thread(library.storage.client.list_objects_v2, Bucket=bucket, Delimiter="/")
            prefixes = sorted((p["Prefix"] for p in listing.get("CommonPrefixes", [])
                               if p["Prefix"].startswith("imports_")), reverse=True)  # fmt: skip
            if not prefixes:
                raise PermanentError(f"В {bucket} нет импортированного банка шаблонов")
            manifest = json.loads(await library.storage.get(bucket, prefixes[0] + "manifest.json"))
            entries: dict[str, dict] = {}
            for row in manifest.get("templates", []):
                if row.get("side") == "front" and row.get("color") in ("white", "black"):
                    entries.setdefault(row["source_id"], {})[row["color"]] = row["key"]
            people = [{"id": f"female:{source}", "bucket": bucket, "files": files}
                      for source, files in sorted(entries.items()) if set(files) == {"white", "black"}]  # fmt: skip
        if len(people) < 6:
            raise PermanentError(f"Мало шаблонов людей ({gender}): {len(people)}")
        self.pool_cache[gender] = people
        return people

    async def pick_people(self, payload, index: int, count: int, used: set[str]) -> list[str]:
        """Different people for every shirt and frame, the same for the same set, variant and frame."""
        chooser = random.Random(f"{payload['set_id']}:{payload['audience']}:{index}")
        picks = []
        for gender in genders(payload["audience"], count):
            free = [p["id"] for p in await self.pool(gender) if p["id"] not in used and p["id"] not in picks]
            picks.append(chooser.choice(free))
        return picks

    async def person_photo(self, person_id: str, color: str) -> bytes:
        gender = person_id.split(":", 1)[0]
        person = next(p for p in await self.pool(gender) if p["id"] == person_id)
        return await self.cards.templates.storage.get(person["bucket"], person["files"][color])

    async def print_file(self, url: str) -> bytes:
        """A print file by its public link: /<bucket>/<key> on our own storage."""
        bucket, _, key = urlsplit(url).path.lstrip("/").partition("/")
        if not bucket or not key:
            raise PermanentError("Неверная ссылка на файл принта: " + url)
        return await self.cards.storage.get(bucket, key)

    def bucket(self) -> str:
        return self.env.get("PRINTFLOW_WB_MOCKUPS_BUCKET") or self.cards.mockups_bucket
