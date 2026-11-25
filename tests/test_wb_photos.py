"""wb_photos: the gallery of a card that is already on WB is drawn again, and nothing else is."""

import asyncio
import unittest
from unittest.mock import patch

from support import TempDir
from test_wb_redraw import GENERATOR, RedrawImages, listing, queued_card
from test_wb_template_mockup import Templates

from printflow.domain.errors import PermanentError
from printflow.domain.models import JobKind
from printflow.wb_studio.domain.models import PRODUCT

PHOTO_GENERATOR = "printflow.wb_studio.application.photos.Generator"


class SeedTemplates(Templates):
    """The fake library plus the seeds it was asked with: a redraw must not ask for the same ones."""

    def __init__(self):
        super().__init__()
        self.seeds = []

    def pick(self, audience, seed):
        self.seeds.append(seed)
        return super().pick(audience, seed)

    def candidates(self, audience, seed, count=8):
        self.seeds.append(seed)
        return super().candidates(audience, seed, count)


class FakeApi:
    """WB content API: the card is found by its vendor code and its gallery is replaced."""

    def __init__(self, missing=(), gender="Мужской"):
        self.saved = []
        self.missing = set(missing)
        self.gender = gender

    async def lookup(self, vendor):
        if vendor in self.missing:
            return None
        return {"vendorCode": vendor, "nmID": 900000 + len(vendor), "photos": ["a"] * 11,
                "characteristics": [{"name": "Пол", "value": [self.gender]}]}

    async def request(self, path, body):
        self.saved.append((path, body))
        return {}


class FakePublisher:
    def __init__(self, api=None):
        self.api = api or FakeApi()


async def card_on_wb(tmp, templates=None, publish=True):
    """A finished template_mockup card, marked as sent to WB exactly like a real publication does."""
    templates = templates or Templates()
    studio, repo, job, save = await queued_card(tmp, [listing(6)], "template_mockup", templates=templates)
    generator = RedrawImages(selected=(0, 2), audience="male", shirt_color="white")
    with patch(GENERATOR, return_value=generator):
        repo.complete(job.id, await studio.card(job, save))  # the queue finishes a card; here the test does
    if publish:
        repo.create({"kind": JobKind.WB_PUBLISH.value, "card_id": job.id, "card_ids": [job.id], "drafts": []},
                    product=PRODUCT, external_id="wb-publish:" + job.id)  # fmt: skip
    studio.photos.publisher = FakePublisher()
    return studio, repo, repo.get(job.id), generator, templates


async def redraw(studio, repo, card, generator, templates, approve=True):
    """Draw the gallery and, as a person would, approve it: only then is it sent to WB."""
    queued = studio.enqueue_photo_redraw([str(card.design_number)])
    job = repo.get(queued["queued"][0]["job"])

    def save(stage, value):
        repo.save_progress(job.id, stage=stage, result=value)

    templates.photos.clear()
    generator.calls.clear()
    with patch(PHOTO_GENERATOR, return_value=generator):
        result = await studio.redraw_photos(job, save)
        repo.complete(job.id, result)
        if approve:
            studio.decide_photos([job.id], True)
            result = await studio.redraw_photos(repo.get(job.id), save)
            repo.complete(job.id, result)
    return result, queued


class PhotoRedrawTest(unittest.TestCase):
    def test_only_the_photos_are_drawn_again(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, generator, templates = await card_on_wb(tmp)
                before = repo.get(card.id).result
                result, _ = await redraw(studio, repo, card, generator, templates)
                after = repo.get(card.id).result
                # no analysis, no extraction, no recolor, no print check: photo requests only
                self.assertEqual({call[0] if isinstance(call, tuple) else call for call in generator.calls},
                                 {"plan", "collage", "check"})
                self.assertEqual(after["print_variants"], before["print_variants"])
                self.assertEqual(after["text"], before["text"])
                self.assertEqual(after["vendor_codes"], before["vendor_codes"])
                self.assertEqual(after["photo_redraws"], 1)
                self.assertEqual(result["photos"], {"white": 6, "black": 6})
                # the gallery is new and the old one is kept
                self.assertNotEqual(after["images"], before["images"])
                self.assertEqual(after["previous_images"], before["images"])

        asyncio.run(run())

    def test_new_frames_are_stored_beside_the_old_ones_and_sent_to_wb(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, generator, templates = await card_on_wb(tmp)
                before = repo.get(card.id).result["images"]["white"]
                await redraw(studio, repo, card, generator, templates)
                after = repo.get(card.id).result["images"]["white"]
                self.assertTrue(all("-r1.jpg" in url for url in after), after)
                self.assertFalse(any(url in before for url in after))
                saved = studio.photos.publisher.api.saved
                self.assertEqual([path for path, _ in saved], ["/content/v3/media/save"] * 2)
                self.assertEqual([body["data"] for _, body in saved],
                                 [repo.get(card.id).result["images"][c] for c in ("white", "black")])

        asyncio.run(run())

    def test_a_second_redraw_asks_for_other_frames(self):
        async def run():
            with TempDir() as tmp:
                templates = SeedTemplates()
                studio, repo, card, generator, _ = await card_on_wb(tmp, templates=templates)
                templates.seeds.clear()
                await redraw(studio, repo, card, generator, templates)
                first = list(templates.seeds)
                templates.seeds.clear()
                await redraw(studio, repo, repo.get(card.id), generator, templates)
                self.assertEqual(repo.get(card.id).result["photo_redraws"], 2)
                self.assertTrue(all("-r2.jpg" in url for url in repo.get(card.id).result["images"]["white"]))
                self.assertTrue(first and templates.seeds)
                self.assertTrue(all(seed.endswith(":r1") for seed in first), first)
                self.assertTrue(all(seed.endswith(":r2") for seed in templates.seeds), templates.seeds)

        asyncio.run(run())

    def test_the_list_takes_numbers_articles_and_ids(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, _, _ = await card_on_wb(tmp)
                code = card.result["vendor_codes"]["white"]
                for item in (str(card.design_number), code, code.lower(), card.id):
                    with self.subTest(item=item):
                        self.assertEqual(studio.photos.resolve(item).id, card.id)
                out = studio.enqueue_photo_redraw([str(card.design_number), code, "   ", "нет такого", "999999"])
                self.assertEqual([row["id"] for row in out["queued"]], [card.id])
                self.assertEqual([row["reason"] for row in out["skipped"]],
                                 ["Повтор в списке", "Карточка не найдена", "Карточка не найдена",
                                  "Карточка не найдена"])

        asyncio.run(run())

    def test_a_card_that_is_not_on_wb_is_refused(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, _, _ = await card_on_wb(tmp, publish=False)
                out = studio.enqueue_photo_redraw([str(card.design_number)])
                self.assertEqual(out["queued"], [])
                self.assertIn("не выложена на WB", out["skipped"][0]["reason"])

        asyncio.run(run())

    def test_other_algorithms_are_refused(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, job, save = await queued_card(tmp, [listing(6)], "source_redraw")
                generator = RedrawImages(selected=(0, 2))
                with patch(GENERATOR, return_value=generator):
                    repo.complete(job.id, await studio.card(job, save))
                repo.create({"kind": JobKind.WB_PUBLISH.value, "card_ids": [job.id], "drafts": []},
                            product=PRODUCT, external_id="wb-publish:" + job.id)  # fmt: skip
                out = studio.enqueue_photo_redraw([str(repo.get(job.id).design_number)])
                self.assertEqual(out["queued"], [])
                self.assertIn("source_redraw", out["skipped"][0]["reason"])

        asyncio.run(run())

    def test_the_same_redraw_is_never_queued_twice(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, _, _ = await card_on_wb(tmp)
                first = studio.enqueue_photo_redraw([str(card.design_number)])
                again = studio.enqueue_photo_redraw([str(card.design_number)])
                self.assertEqual(len(first["queued"]), 1)
                self.assertEqual(again["queued"], [])
                self.assertEqual(again["skipped"][0]["job"], first["queued"][0]["job"])

        asyncio.run(run())

    def test_a_repeated_run_keeps_the_frames_already_drawn(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, generator, templates = await card_on_wb(tmp)
                queued = studio.enqueue_photo_redraw([str(card.design_number)])
                job = repo.get(queued["queued"][0]["job"])

                def save(stage, value):
                    repo.save_progress(job.id, stage=stage, result=value)

                generator.calls.clear()
                with patch(PHOTO_GENERATOR, return_value=generator):
                    waiting = await studio.redraw_photos(job, save)
                    repo.complete(job.id, waiting)
                drawn = [c for c in generator.calls if (c[0] if isinstance(c, tuple) else c) == "collage"]
                self.assertTrue(drawn)
                self.assertEqual(waiting["approval"], "waiting")
                self.assertEqual(studio.photos.publisher.api.saved, [])
                studio.decide_photos([job.id], True)
                generator.calls.clear()
                with patch(PHOTO_GENERATOR, return_value=generator):
                    await studio.redraw_photos(repo.get(job.id), save)
                # the frames are not paid for a second time
                self.assertEqual([c for c in generator.calls if (c[0] if isinstance(c, tuple) else c) == "collage"], [])
                self.assertEqual(len(studio.photos.publisher.api.saved), 2)

        asyncio.run(run())

    def test_a_missing_card_fails_the_job_for_good(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, card, _, _ = await card_on_wb(tmp)
                queued = studio.enqueue_photo_redraw([str(card.design_number)])
                job = repo.get(queued["queued"][0]["job"])
                job.payload["card_id"] = "0" * 32
                with self.assertRaises(PermanentError):
                    await studio.redraw_photos(job, lambda *_: None)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
