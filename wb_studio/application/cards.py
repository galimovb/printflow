"""Card generation: run the algorithm of a card job and leave a finished draft for publication."""

import asyncio
import copy
from collections.abc import Awaitable

from printflow.domain.errors import PermanentError
from printflow.domain.models import JobKind
from printflow.wb_studio.domain.models import PRODUCT, vendor_codes
from printflow.wb_studio.infrastructure import usage
from printflow.wb_studio.infrastructure.generation import Generator
from printflow.wb_studio.infrastructure.model_library import ModelLibrary
from printflow.wb_studio.infrastructure.rendering.info_slides import check_information
from printflow.wb_studio.infrastructure.template_library import TemplateLibrary
from printflow.wb_studio.infrastructure.wb.downloads import CdnDownloader

from printflow.wb_studio.domain.print_tone import invert_flat

from .card_files import CardFiles, to_png
from .model_reference import ModelReferencePipeline
from .redraw import RedrawPipeline
from .standard import StandardPipeline
from .template_mockup import TemplatePipeline

PIPELINES = {
    "standard": StandardPipeline,
    "source_redraw": RedrawPipeline,
    "model_reference": ModelReferencePipeline,
    "template_mockup": TemplatePipeline,
}


class CardService:
    """Shared resources of every pipeline: storage buckets, photo download, the image request limit."""

    def __init__(self, repository, storage, env, *, generator=None, fetch=None, models=None, templates=None):
        self.repo = repository
        self.storage = storage
        self.env = env
        self.generator_override = generator
        self.fetch_override = fetch
        self.models = models or ModelLibrary.from_env(env)
        self.templates = templates or TemplateLibrary.from_env(storage, env)
        self.photo_slots = asyncio.Semaphore(max(1, int(env.get("PRINTFLOW_WB_IMAGE_CONCURRENCY", "120"))))
        self.photo_timeout = float(env.get("PRINTFLOW_WB_PHOTO_TIMEOUT_SEC", "240"))
        self.downloader = CdnDownloader(int(env.get("PRINTFLOW_WB_DOWNLOADS", "32")), self.observed_images)
        # Existing buckets; all studio files live under printflow-wb/.
        self.legacy_bucket = env.get("PRINTFLOW_WB_BUCKET", "tee-prints")
        self.prints_bucket = env.get("PRINTFLOW_WB_PRINTS_BUCKET", "tee-prints")
        self.mockups_bucket = env.get("PRINTFLOW_WB_MOCKUPS_BUCKET", "tee-mockups")
        self.temporary_bucket = env.get("PRINTFLOW_WB_TEMPORARY_BUCKET", "tee-temporary-storage")
        # Local review runs keep seller photos next to the results for side-by-side comparison.
        self.keep_temporary = env.get("PRINTFLOW_WB_KEEP_TEMPORARY", "").lower() in ("1", "true", "yes")

    def storage_buckets(self, result: dict) -> dict:
        """Frozen per job, so interrupted jobs from the single-bucket era keep their files."""
        if "storage_buckets" not in result:
            legacy = any(result.get(key) for key in ("source", "print", "images"))
            result["storage_buckets"] = (
                {"prints": self.legacy_bucket, "mockups": self.legacy_bucket}
                if legacy
                else {"prints": self.prints_bucket, "mockups": self.mockups_bucket}
            )
        # Jobs created before the temporary bucket get it on their next run.
        result["storage_buckets"].setdefault("temporary", self.temporary_bucket)
        return result["storage_buckets"]

    async def card(self, job, save):
        result = copy.deepcopy(job.result)
        if result.get("review_required"):
            return result  # finished: nothing to redo, and its working files are already gone
        result.pop("failure", None)
        config = job.payload["config"]
        # Every OpenAI request of this card is logged under it (usage.py), so a card's cost can be summed up.
        usage.card.set({"job": job.id, "design": job.design_number, "theme": job.payload.get("theme"),
                        "algorithm": config.get("algorithm")})  # fmt: skip
        generator = self.generator_override or Generator(self.env, config)
        if self.generator_override is None:
            check_information(config)
        files = CardFiles(self.storage, self.storage_buckets(result), job.id, result, save)
        try:
            await PIPELINES[config["algorithm"]](self, job, generator, files).run()
        except PermanentError:
            # A rejected card will never resume; transient failures keep files for the retry.
            await self.remove_temporary(files)
            raise
        await self.remove_temporary(files)
        save("ready_for_review", self.finished(job, result))
        return result

    async def print_file(self, job, save):
        """Cut one print file out again and overwrite it in the bucket; the card and its frames stay as they are.

        Colors are independent: usually only one of them was recolored, so only that file is made again. The file
        keeps its name, so the printable PNG named by the vendor code is replaced in place.
        """
        from .redraw import MAX_PRINT_ATTEMPTS, MAX_RECOLOR_ATTEMPTS

        card = self.repo.get(job.payload["card_id"])
        color = job.payload["color"]
        if not card or card.kind != JobKind.WB_CARD or card.product != PRODUCT:
            raise PermanentError("Карточка принта не найдена")
        source_result = copy.deepcopy(card.result)
        config = source_result.get("config") or card.payload["config"]
        analysis = source_result.get("analysis") or {}
        changes = analysis.get("recolor") or {}
        action = changes.get(color, "none")
        text = source_result.get("text") or {}
        expected = f"{text.get('title', '')}. {text.get('description', '')}"
        usage.card.set({"job": card.id, "design": card.design_number, "theme": card.payload.get("theme"),
                        "algorithm": config.get("algorithm"), "kind": "print_redraw"})  # fmt: skip
        generator = self.generator_override or Generator(self.env, config)
        files = CardFiles(self.storage, self.storage_buckets(source_result), card.id, source_result, lambda *_: None)
        gallery = card.payload["source"].get("images") or [card.payload["source"].get("image", "")]
        index = analysis.get("print_source", 0)
        photo = to_png(await self.fetch_photo(gallery[index] if index < len(gallery) else gallery[0]))

        async def base_print() -> bytes:
            """The extraction in the print's own colors: the file of a color that was not recolored, or a new one."""
            for other, act in changes.items():
                if act in ("none", "") and other in (source_result.get("print_variants") or {}):
                    return await files.get("prints", f"prints/{other}.png")
            async with self.photo_slots:
                return await generator.extract_print(photo, expected)

        limit = MAX_PRINT_ATTEMPTS if action in ("none", "") else MAX_RECOLOR_ATTEMPTS
        key = "base" if action in ("none", "") else color
        feedback, raw, check = "", None, {}
        for attempt in range(1, limit + 1):
            if action in ("none", ""):
                async with self.photo_slots:
                    raw = await generator.extract_print(photo, expected, feedback)
            elif action == "invert_flat":
                raw = invert_flat(await base_print(), color)
            elif action == "tone":
                async with self.photo_slots:
                    raw = await generator.tone_print(photo, color, expected, feedback)
            else:
                async with self.photo_slots:
                    raw = await generator.recolor_print(await base_print(), color, action, feedback)
            save(f"print_drawn:{attempt}", {"attempt": attempt})
            async with self.photo_slots:
                check = (await generator.verify_prints(photo, {key: raw}, expected, changes)).get(key, {})
            if check.get("accepted") is not False:
                break
            feedback = str(check.get("reason", ""))
        if check.get("accepted") is False:
            raise PermanentError("Перерисованный принт не прошёл проверку: " + str(check.get("reason", "")))
        url = await files.put("prints", f"prints/{color}.png", raw)
        code = (source_result.get("vendor_codes") or {}).get(color)
        if code:  # the printable file, named by the vendor code, is what the factory takes
            await files.put_shared("prints", f"{code}.png", raw)
        card_result = copy.deepcopy(card.result)
        card_result.setdefault("print_checks", {})[key] = check
        card_result["print_redraws"] = (card_result.get("print_redraws") or 0) + 1
        self.repo.complete(card.id, card_result)
        return {"card": card.design_number, "color": color, "action": action, "url": url, "attempts": attempt,
                "check": check}  # fmt: skip

    @staticmethod
    def finished(job, result: dict) -> dict:
        config = {**job.payload["config"], "colors": result.get("colors", job.payload["config"]["colors"])}
        result.update(
            vendor_codes=vendor_codes(job.design_number, config["colors"]),
            source_url=job.payload["source"].get("url", ""),
            algorithm=config["algorithm"],
            config=config,
            review_required=True,
        )
        if job.payload.get("merge_group"):
            result["merge_group"] = {
                "key": job.payload["merge_group"],
                "designs": job.payload["merge_group_size"],
                "position": job.payload["merge_position"],
                "limit": job.payload["merge_designs"],
            }
        return result

    async def remove_temporary(self, files: CardFiles) -> None:
        if self.keep_temporary or not files.result.get("temporary_files"):
            return
        await files.remove_temporary()
        # Keep the current stage: a rejected card must still read as rejected.
        files.persist(files.last_stage, files.result)

    async def save_article_prints(self, job, result: dict, files: CardFiles) -> dict:
        """Printable PNGs named by WB vendor code; job files stay resumable."""
        codes = vendor_codes(job.design_number, result.get("colors", job.payload["config"]["colors"]))
        result["vendor_codes"] = codes
        canonical = result.setdefault("article_prints", {})
        for color, code in codes.items():
            if color in canonical:
                continue
            name = f"prints/{color}.png" if color in result.get("print_variants", {}) else "print.png"
            canonical[color] = await files.put_shared("prints", f"{code}.png", await files.get("prints", name))
            files.save(f"article_print_ready:{color}", result)
        result.setdefault("print_variants", {}).update(canonical)
        files.save("article_prints_ready", result)
        return canonical

    async def fetch_photo(self, url: str) -> bytes:
        if self.fetch_override:
            return await self.fetch_override(url)
        return await self.downloader.fetch(url)

    async def with_photo_timeout(self, request: Awaitable[bytes]) -> bytes:
        return await asyncio.wait_for(request, self.photo_timeout)

    def observed_images(self):
        for card in self.repo.all(PRODUCT):
            yield from card.payload.get("source", {}).get("images", [])
