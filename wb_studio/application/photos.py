"""wb_photos: redraw the gallery of a card that is already on WB. Photos only.

Nothing but the photos is made again: the print file, the texts, the colors, the article and the card on WB
stay as they are. No gallery analysis, no extraction, no filter, no new card — the frames come from the
template library exactly as in template_mockup, with a seed that carries the revision number so the card gets
other people, poses and places than last time.

Two sources of work, one job kind:

* a card of our own studio, by design number, article or id;
* a print of the main store's catalogue (catalog.py), which has nothing to do with our generation: its clean
  print file already lies in the prints bucket under the article, and the card on WB is found by that same
  article. The catalogue is only the list; what is already redrawn is kept here, in our own queue.

The drawn frames are stored under their own revision suffix (01-r1.jpg), so the previous gallery stays in the
bucket, and replace the live gallery through /content/v3/media/save for every color of the card.
"""

import copy
import dataclasses
import re

from printflow.domain.errors import PermanentError, RetryLater
from printflow.domain.models import JobKind, JobStatus
from printflow.wb_studio.config import load_config
from printflow.wb_studio.domain.models import PRODUCT, VENDOR_PREFIX
from printflow.wb_studio.infrastructure import usage
from printflow.wb_studio.infrastructure.generation import Generator

from .card_files import CardFiles
from .template_mockup import TemplatePipeline

# Only the template algorithm can redraw photos: the others draw frames from the seller's own gallery, and
# those files are deleted once a card is finished.
SUPPORTED = ("template_mockup",)
CARD_ID = re.compile(r"^[0-9a-f]{32}$")
VENDOR_CODE = re.compile(rf"^{VENDOR_PREFIX}-(\d{{9}})-\d{{3}}[WB]$", re.IGNORECASE)
# A catalogue print is an article without the color letter; its files and its WB cards carry W or B.
PRINT_ID = re.compile(rf"^({VENDOR_PREFIX}-[\w-]+?)[WB]?$", re.IGNORECASE)
COLOR_LETTER = {"white": "W", "black": "B"}
# WB «Пол» of the live card decides which mockup series the frames come from.
AUDIENCE = {"мужской": "male", "женский": "female"}
# A redraw is cheap on purpose: the print file and the texts are already paid for, only the frames are drawn
# again. The collage goes out at low quality and the reference shirts are sent at 512 instead of 768 — input
# images are 87% of the bill of such a request. The collage output stays 2048x3072, because its cells become
# the gallery photos and WB refuses anything under 700 px.
REDRAW_QUALITY = "PRINTFLOW_WB_REDRAW_QUALITY"
REDRAW_INPUT_SIDE = "PRINTFLOW_WB_REDRAW_INPUT_SIDE"


class PhotoPipeline(TemplatePipeline):
    """template_mockup frames only: every request of the card except the photos is already paid for."""

    def __init__(self, cards, job, generator, files, revision: int):
        super().__init__(cards, job, generator, files)
        self.revision = revision

    def frame_seed(self) -> str:
        return f"{super().frame_seed()}:r{self.revision}"


class PhotoRedraws:
    def __init__(self, repository, cards, publisher, env, catalog=None):
        self.repo = repository
        self.cards = cards
        self.publisher = publisher
        self.env = env
        self.catalog = catalog

    # --- the list -------------------------------------------------------------------

    def rows(self, view: str = "all"):
        return self.repo.wb_photo_rows(view)

    # --- the catalogue of the main store ---------------------------------------------

    async def catalog_summary(self) -> dict:
        return await self.catalog.summary()

    async def catalog_page(self, **filters) -> dict:
        """One page of the catalogue with our own mark on every print: done, queued, failed or nothing."""
        data = await self.catalog.prints(**filters)
        done = self.repo.wb_catalog_photo_jobs()
        items = []
        for item in data.get("items") or []:
            jobs = done.get(item["id"]) or []
            items.append({
                "id": item["id"], "title": item.get("title", ""), "topic": item.get("effective_topic", ""),
                "cluster": item.get("cluster_name", ""), "ordered_units": item.get("ordered_units_90d", 0),
                "colors": self.catalog_colors(item), "redraw": jobs[-1] if jobs else None, "redraws": len(jobs),
            })  # fmt: skip
        return {"total": data.get("total", 0), "page": data.get("page", 1), "limit": data.get("limit", 0),
                "items": items}  # fmt: skip

    @staticmethod
    def catalog_colors(item: dict) -> list[str]:
        """The colors the catalogue has a print file for, in our own order."""
        letters = {str(image.get("mockup_id", ""))[-1].upper() for image in (item.get("images") or [])}
        colors = [color for color, letter in COLOR_LETTER.items() if letter in letters]
        return colors or list(COLOR_LETTER)

    async def enqueue_catalog(self, ids: list[str] | None = None, limit: int | None = None, **filters) -> dict:
        """Queue catalogue prints: either the listed ones, or the first `limit` of a filter."""
        items = []
        if ids:
            seen = set()
            for item in ids:
                print_id = self.print_id(item)
                if print_id and print_id not in seen:
                    seen.add(print_id)
                    items.append({"id": print_id})
        elif limit:
            items = await self.catalog.take(limit=limit, **filters)
        else:
            raise PermanentError("Нужен список артикулов или лимит с фильтром")
        known = self.repo.wb_catalog_photo_jobs()
        queued, skipped = [], []
        for item in items:
            print_id = item["id"]
            jobs = known.get(print_id) or []
            if any(job["status"] in ("pending", "running") for job in jobs):
                skipped.append({"item": print_id, "reason": "Перерисовка этого принта уже в очереди"})
                continue
            payload = {"kind": JobKind.WB_PHOTOS.value, "source": "catalog", "print_id": print_id,
                       "colors": self.catalog_colors(item), "topic": item.get("effective_topic", ""),
                       "title": item.get("title", ""), "revision": len(jobs) + 1}  # fmt: skip
            job, created = self.repo.create(payload, product=PRODUCT,
                                            external_id=f"catalog:{print_id}:{len(jobs) + 1}")  # fmt: skip
            row = {"item": print_id, "job": job.id, "revision": payload["revision"]}
            (queued if created else skipped).append(row if created else row | {"reason": "Уже в очереди"})
        return {"queued": queued, "skipped": skipped}

    @staticmethod
    def print_id(item: str) -> str:
        """TEE-000008427-002, TEE-000008427-002W or the same in lower case — all one catalogue print."""
        found = PRINT_ID.match(str(item).strip())
        return found.group(1).upper() if found else ""

    def resolve(self, item: str):
        """A line of the list: design number, vendor code (TEE-000001234-100W) or the card's own id."""
        text = str(item).strip()
        if not text:
            return None
        if CARD_ID.match(text.lower()):
            return self.repo.get(text.lower())
        code = VENDOR_CODE.match(text)
        number = int(code.group(1)) if code else (int(text) if text.isdigit() else None)
        return self.repo.wb_card_by_number(number) if number else None

    def enqueue(self, items: list[str]) -> dict[str, list]:
        """One job per card. A card is taken only if it is on WB and drawn by a supported algorithm."""
        queued, skipped = [], []
        seen = set()
        for item in items:
            card = self.resolve(item)
            reason = self.refuse(card) or ("Повтор в списке" if card.id in seen else "")
            if reason:
                skipped.append({"item": str(item).strip(), "reason": reason})
                continue
            seen.add(card.id)
            revision = int(card.result.get("photo_redraws") or 0) + 1
            job, created = self.repo.create(
                {"kind": JobKind.WB_PHOTOS.value, "card_id": card.id, "number": card.design_number,
                 "theme": card.payload.get("theme"), "revision": revision},
                product=PRODUCT, external_id=f"photos:{card.id}:{revision}",
            )  # fmt: skip
            row = {"item": str(item).strip(), "id": card.id, "number": card.design_number, "job": job.id}
            if created:
                queued.append(row)
            else:
                skipped.append(row | {"reason": "Перерисовка этой карточки уже в очереди"})
        return {"queued": queued, "skipped": skipped}

    def cheap(self) -> dict:
        """The environment of a redraw: the collage at low quality and smaller reference shirts.

        The environment wins over config.json inside Generator, so the override is set here, for this job only;
        card generation keeps whatever PRINTFLOW_WB_TEMPLATE_QUALITY says.
        """
        return {**self.env,
                "PRINTFLOW_WB_TEMPLATE_QUALITY": self.env.get(REDRAW_QUALITY) or "low",
                "PRINTFLOW_WB_FRAME_INPUT_SIDE": self.env.get(REDRAW_INPUT_SIDE) or "512"}

    def refuse(self, card) -> str:
        if not card or card.product != PRODUCT or card.kind != JobKind.WB_CARD:
            return "Карточка не найдена"
        if card.status != JobStatus.DONE:
            return "Карточка ещё не готова"
        if not self.repo.wb_card_sent(card.id):
            return "Карточка не выложена на WB: её проще сделать заново"
        algorithm = (card.result.get("config") or card.payload.get("config") or {}).get("algorithm")
        if algorithm not in SUPPORTED:
            return f"Алгоритм {algorithm}: перерисовка фото есть только для {', '.join(SUPPORTED)}"
        if not (card.result.get("print_variants") or {}):
            return "У карточки нет файлов принта"
        return ""

    # --- the job --------------------------------------------------------------------

    async def redraw(self, job, save):
        if job.payload.get("source") == "catalog":
            return await self.redraw_catalog(job, save)
        card = self.repo.get(job.payload["card_id"])
        reason = self.refuse(card)
        if reason:
            raise PermanentError(reason)
        revision = int(job.payload.get("revision") or 1)
        state = copy.deepcopy(job.result)
        # The card's own result is the working copy: a retry resumes from the frames already drawn.
        result = state.get("card") or self.prepared(card)
        config = dict(result.get("config") or card.payload["config"])
        config["colors"] = list(result.get("colors") or config["colors"])
        usage.card.set({"job": card.id, "design": card.design_number, "theme": card.payload.get("theme"),
                        "algorithm": config["algorithm"], "kind": "photo_redraw"})  # fmt: skip
        generator = self.cards.generator_override or Generator(self.cheap(), config)

        def keep(stage: str, value: dict) -> None:
            state["card"] = value
            save(stage, state)

        state.update(card_id=card.id, number=card.design_number, revision=revision,
                     theme=card.payload.get("theme"), title=(result.get("text") or {}).get("title", ""))  # fmt: skip
        if not state.get("wb"):
            state["wb"] = await self.find_cards(result.get("vendor_codes") or {}, config["colors"])
            save("wb_found", state)
        files = CardFiles(self.cards.storage, self.cards.storage_buckets(result), card.id, result, keep)
        files.revision = f"-r{revision}"
        pipeline = PhotoPipeline(self.cards, card, generator, files, revision)
        pipeline.config = config
        await pipeline.gallery(result.get("analysis") or {})
        state["photos"] = {color: len(urls) for color, urls in (result.get("images") or {}).items()}
        state["images"] = result.get("images") or {}
        state["card"] = result
        if not self.approved(state):
            return self.waiting(state, save)
        state["cards"] = await self.push(state["images"], state["wb"], lambda value: save("media_saved", state | value))
        result["photo_redraws"] = revision
        self.repo.complete(card.id, result)
        state["approval"] = "published"
        return state

    # --- manual approval --------------------------------------------------------------

    @staticmethod
    def approved(state: dict) -> bool:
        return state.get("approval") == "approved"

    @staticmethod
    def waiting(state: dict, save) -> dict:
        """The frames are drawn and nothing is sent to WB: a person looks at them first."""
        state["approval"] = "waiting"
        save("waiting_for_approval", state)
        return state

    def review_rows(self, view: str = "waiting") -> list[dict]:
        return self.repo.wb_photo_job_rows(view)

    def decide(self, ids: list[str], approved: bool, reason: str = "") -> dict[str, list]:
        """Approve the drawn gallery (the queue then replaces it on WB) or reject it for good."""
        taken, skipped = [], []
        for job_id in ids:
            job = self.repo.get(job_id)
            if not job or job.product != PRODUCT or job.kind != JobKind.WB_PHOTOS:
                skipped.append({"item": job_id, "reason": "Задача не найдена"})
                continue
            if (job.result or {}).get("approval") != "waiting":
                skipped.append({"item": job_id, "reason": "Эта перерисовка не ждёт решения"})
                continue
            state = copy.deepcopy(job.result)
            if not approved:
                state["approval"] = "rejected"
                state["rejection"] = reason
                self.repo.complete(job.id, state)
                taken.append({"item": job_id, "approved": False})
                continue
            state["approval"] = "approved"
            # The frames are already in the bucket: the repeated run only sends them to WB.
            self.repo.requeue_card(job.id, state)
            taken.append({"item": job_id, "approved": True, "job": job.id})
        return {"queued" if approved else "rejected": taken, "skipped": skipped}

    async def find_cards(self, codes: dict, colors: list[str]) -> dict:
        """The live card of every color of our own print: nmID and how many photos it has now."""
        targets = {}
        for color in colors:
            code = codes.get(color)
            if not code:
                raise PermanentError(f"Нет артикула для цвета {color}")
            found = await self.publisher.api.lookup(code)
            if not found or not found.get("nmID"):
                raise RetryLater(f"WB не отдал карточку {code}", delay_sec=60)
            targets[color] = {"vendor_code": code, "nmID": found["nmID"],
                              "photos_before": len(found.get("photos") or [])}  # fmt: skip
        return targets

    def prepared(self, card) -> dict:
        """The card's result with the gallery cleared: the frames are drawn again, everything else is reused."""
        result = copy.deepcopy(card.result)
        result["previous_images"] = result.get("images") or {}
        for key in ("images", "photo_checkpoints", "template_frames", "frame_attempts", "frame_checks",
                    "frame_problems", "frame_plan_reason"):  # fmt: skip
            result.pop(key, None)
        return result

    async def push(self, images: dict, targets: dict, save) -> dict:
        """One /content/v3/media/save per color: the new gallery replaces whatever the card had."""
        done = {}
        for color, target in targets.items():
            urls = images.get(color) or []
            if not urls:
                raise PermanentError(f"Нет кадров для цвета {color}")
            await self.publisher.api.request("/content/v3/media/save", {"nmId": target["nmID"], "data": urls})
            done[color] = target | {"photos": len(urls)}
            save({"cards": done})
        return done

    # --- a catalogue print: our algorithm on somebody else's card ---------------------

    async def redraw_catalog(self, job, save):
        print_id = job.payload["print_id"]
        revision = int(job.payload.get("revision") or 1)
        state = copy.deepcopy(job.result)
        if not state.get("wb"):
            state["wb"] = await self.find_on_wb(print_id, job.payload.get("colors") or list(COLOR_LETTER))
            save("wb_found", state)
        targets = state["wb"]
        if not targets:
            raise PermanentError(f"Карточек {print_id} нет на WB (принт только на Ozon)")
        colors = [color for color in COLOR_LETTER if color in targets]
        config = dict(load_config())
        config["colors"] = colors
        config["algorithm"] = "template_mockup"
        audience = next((t["audience"] for t in targets.values() if t.get("audience")), "unisex")
        result = state.get("card") or {"config": config, "colors": colors,
                                       "analysis": {"audience": audience}}  # fmt: skip
        usage.card.set({"job": job.id, "design": job.number, "theme": job.payload.get("topic"),
                        "algorithm": "template_mockup", "kind": "catalog_photo_redraw"})  # fmt: skip
        generator = self.cards.generator_override or Generator(self.cheap(), config)

        def keep(stage: str, value: dict) -> None:
            state["card"] = value
            save(stage, state)

        files = CardFiles(self.cards.storage, self.cards.storage_buckets(result), f"catalog/{print_id}", result, keep)
        files.revision = f"-r{revision}"
        await self.take_prints(files, targets, result)
        shim = dataclasses.replace(job, payload={**job.payload, "config": config,
                                                 "source": {"url": print_id}})  # fmt: skip
        pipeline = PhotoPipeline(self.cards, shim, generator, files, revision)
        pipeline.config = config
        await pipeline.gallery(result["analysis"])
        state.update(print_id=print_id, revision=revision, theme=job.payload.get("topic"),
                     title=job.payload.get("title", ""), card=result,
                     images=result.get("images") or {},
                     photos={color: len(urls) for color, urls in (result.get("images") or {}).items()})  # fmt: skip
        if not self.approved(state):
            return self.waiting(state, save)
        state["cards"] = await self.push(state["images"], targets, lambda value: save("media_saved", state | value))
        state["approval"] = "published"
        return state

    async def find_on_wb(self, print_id: str, colors: list[str]) -> dict:
        """The live card of every color of this print: nmID and the «Пол» its frames must match."""
        found = {}
        for color in colors:
            code = print_id + COLOR_LETTER[color]
            card = await self.publisher.api.lookup(code)
            if not card or not card.get("nmID"):
                continue
            gender = ""
            for item in card.get("characteristics") or []:
                if str(item.get("name", "")).strip().lower() == "пол":
                    value = item.get("value")
                    gender = str(value[0] if isinstance(value, list) and value else value or "")
            found[color] = {"vendor_code": code, "nmID": card["nmID"],
                            "audience": AUDIENCE.get(gender.strip().lower(), "unisex"),
                            "photos_before": len(card.get("photos") or [])}  # fmt: skip
        return found

    async def take_prints(self, files: CardFiles, targets: dict, result: dict) -> None:
        """The clean print file of the main store, by article, copied into this job's folder."""
        variants = result.setdefault("print_variants", {})
        bucket = files.buckets["prints"]
        for color, target in targets.items():
            if color in variants:
                continue
            key = f"{target['vendor_code']}.png"
            try:
                raw = await self.cards.storage.get(bucket, key)
            except Exception as error:  # noqa: BLE001 — a missing file is the print's own problem, not the queue's
                raise PermanentError(f"Нет файла принта {key} в бакете {bucket}: {error}") from error
            variants[color] = await files.put("prints", f"prints/{color}.png", raw)
            files.save(f"print_taken:{color}", result)
