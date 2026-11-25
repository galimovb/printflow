"""A print of the main store's catalogue: our frames on a card that our generation never made."""

import asyncio
import unittest
from unittest.mock import patch

from support import FakeStorage, TempDir, new_repository
from test_wb_photos import PHOTO_GENERATOR, FakeApi, FakePublisher
from test_wb_redraw import RedrawImages, image
from test_wb_template_mockup import Templates

from printflow.domain.errors import PermanentError
from printflow.wb_studio.application.studio import Studio
from printflow.wb_studio.domain.models import PRODUCT
from printflow.wb_studio.infrastructure.catalog import PrintCatalog

PRINT = "TEE-000008427-002"


def item(print_id=PRINT, colors="WB", units=2596):
    return {"id": print_id, "title": f"Футболка с принтом {print_id}", "effective_topic": "Кошки",
            "cluster_name": "кот / кошка", "ordered_units_90d": units,
            "images": [{"mockup_id": print_id + letter} for letter in colors]}  # fmt: skip


class FakeCatalog(PrintCatalog):
    """The catalogue API with a fixed page of prints; records what was asked of it."""

    def __init__(self, items=None, total=None):
        self.items = items if items is not None else [item(f"TEE-00000842{n}-002") for n in range(5)]
        self.asked = []
        super().__init__({}, request=self.answer)

    async def answer(self, path, params):
        self.asked.append((path, params))
        if path == "/api/summary":
            return {"total": len(self.items), "topics": [{"name": "Кошки", "count": 558}], "clusters": []}
        page, limit = int(params.get("page", 1)), int(params.get("limit", 96))
        chosen = [i for i in self.items if not params.get("topic") or i["effective_topic"] == params["topic"]]
        start = (page - 1) * limit
        return {"total": len(chosen), "page": page, "limit": limit, "items": chosen[start:start + limit]}


def studio_with_catalog(tmp, *, prints=(PRINT + "W", PRINT + "B"), catalog=None, api=None):
    storage = FakeStorage({f"tee-prints/{code}.png" for code in prints})
    for code in prints:  # the catalogue's clean print files are real images
        storage.objects[f"tee-prints/{code}.png"] = image()
    repo = new_repository(tmp)
    studio = Studio(repo, storage, {}, templates=Templates(), catalog=catalog or FakeCatalog())
    studio.photos.publisher = FakePublisher(api or FakeApi())
    return studio, repo, storage


async def approve_and_run(studio, repo, job, first):
    """The drawn gallery is approved by hand, and the repeated run is what reaches WB."""
    repo.complete(job.id, first)
    studio.decide_photos([job.id], True)
    return await run_job(studio, repo, repo.get(job.id))


async def run_job(studio, repo, job):
    def save(stage, value):
        repo.save_progress(job.id, stage=stage, result=value)

    generator = RedrawImages(selected=(0, 2), audience="male")
    with patch(PHOTO_GENERATOR, return_value=generator):
        return await studio.redraw_photos(repo.get(job.id), save), generator


class CatalogRedrawTest(unittest.TestCase):
    def test_a_catalogue_print_gets_new_photos_on_wb(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, storage = studio_with_catalog(tmp)
                out = await studio.enqueue_catalog_redraw([PRINT])
                self.assertEqual(len(out["queued"]), 1)
                job = repo.get(out["queued"][0]["job"])
                drawn, generator = await run_job(studio, repo, job)
                result, _ = await approve_and_run(studio, repo, job, drawn)
                # both colors of the print are on WB, so both galleries are replaced
                self.assertEqual(result["photos"], {"white": 6, "black": 6})
                self.assertEqual(sorted(result["cards"]), ["black", "white"])
                self.assertEqual([code["vendor_code"] for code in result["cards"].values()],
                                 [PRINT + "W", PRINT + "B"])
                saved = studio.photos.publisher.api.saved
                self.assertEqual([path for path, _ in saved], ["/content/v3/media/save"] * 2)
                self.assertTrue(all(len(body["data"]) == 6 for _, body in saved))
                # nothing is extracted or analysed: the ready print file is taken from the bucket
                self.assertEqual({c[0] if isinstance(c, tuple) else c for c in generator.calls},
                                 {"plan", "collage", "check"})
                self.assertIn(f"tee-prints/{PRINT}W.png", storage.objects)

        asyncio.run(run())

    def test_the_gender_of_the_live_card_picks_the_series(self):
        async def run():
            for gender, audience in (("Мужской", "male"), ("Женский", "female"), ("", "unisex")):
                with self.subTest(gender=gender), TempDir() as tmp:
                    studio, repo, _ = studio_with_catalog(tmp, api=FakeApi(gender=gender))
                    out = await studio.enqueue_catalog_redraw([PRINT])
                    await run_job(studio, repo, repo.get(out["queued"][0]["job"]))
                    card = repo.get(out["queued"][0]["job"]).result["card"]
                    self.assertEqual(card["analysis"]["audience"], audience)

        asyncio.run(run())

    def test_a_print_that_is_not_on_wb_fails_with_a_reason(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp, api=FakeApi(missing={PRINT + "W", PRINT + "B"}))
                out = await studio.enqueue_catalog_redraw([PRINT])
                with self.assertRaises(PermanentError) as caught:
                    await run_job(studio, repo, repo.get(out["queued"][0]["job"]))
                self.assertIn("нет на WB", str(caught.exception))

        asyncio.run(run())

    def test_one_color_on_wb_is_enough(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp, api=FakeApi(missing={PRINT + "B"}))
                out = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(out["queued"][0]["job"])
                result, _ = await approve_and_run(studio, repo, job, (await run_job(studio, repo, job))[0])
                self.assertEqual(list(result["cards"]), ["white"])
                self.assertEqual(result["photos"], {"white": 6})

        asyncio.run(run())

    def test_a_missing_print_file_fails_the_job(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp, prints=(PRINT + "W",))
                out = await studio.enqueue_catalog_redraw([PRINT])
                with self.assertRaises(PermanentError) as caught:
                    await run_job(studio, repo, repo.get(out["queued"][0]["job"]))
                self.assertIn("Нет файла принта", str(caught.exception))

        asyncio.run(run())

    def test_a_filter_queues_the_first_prints_of_the_catalogue(self):
        async def run():
            with TempDir() as tmp:
                catalog = FakeCatalog()
                studio, repo, _ = studio_with_catalog(tmp, catalog=catalog)
                out = await studio.enqueue_catalog_redraw(None, 3, topic="Кошки", sort="sales_desc")
                self.assertEqual(len(out["queued"]), 3)
                self.assertEqual([row["item"] for row in out["queued"]],
                                 [i["id"] for i in catalog.items[:3]])
                self.assertEqual(catalog.asked[0][1]["topic"], "Кошки")
                jobs = [repo.get(row["job"]) for row in out["queued"]]
                self.assertTrue(all(job.payload["source"] == "catalog" for job in jobs))
                self.assertTrue(all(job.payload["colors"] == ["white", "black"] for job in jobs))

        asyncio.run(run())

    def test_the_page_marks_what_is_already_done(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                first = (await studio.catalog_page(topic="Кошки"))["items"]
                self.assertTrue(all(row["redraw"] is None and row["redraws"] == 0 for row in first))
                out = await studio.enqueue_catalog_redraw(None, 2)
                marked = (await studio.catalog_page())["items"]
                queued = {row["item"] for row in out["queued"]}
                for row in marked:
                    if row["id"] in queued:
                        self.assertEqual(row["redraw"]["status"], "pending")
                        self.assertEqual(row["redraws"], 1)
                    else:
                        self.assertIsNone(row["redraw"])

        asyncio.run(run())

    def test_a_print_in_the_queue_is_not_queued_again(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                await studio.enqueue_catalog_redraw([PRINT])
                again = await studio.enqueue_catalog_redraw([PRINT, PRINT + "W", PRINT.lower()])
                self.assertEqual(again["queued"], [])
                self.assertEqual(len(again["skipped"]), 1)
                self.assertIn("уже в очереди", again["skipped"][0]["reason"])

        asyncio.run(run())

    def test_a_finished_print_can_be_redrawn_once_more(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                first = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(first["queued"][0]["job"])
                result, _ = await run_job(studio, repo, job)
                repo.complete(job.id, result)
                again = await studio.enqueue_catalog_redraw([PRINT])
                self.assertEqual(len(again["queued"]), 1)
                self.assertEqual(repo.get(again["queued"][0]["job"]).payload["revision"], 2)
                second, _ = await run_job(studio, repo, repo.get(again["queued"][0]["job"]))
                card = repo.get(again["queued"][0]["job"]).result["card"]
                self.assertTrue(all("-r2.jpg" in url for url in card["images"]["white"]))

        asyncio.run(run())

    def test_queueing_needs_a_list_or_a_limit(self):
        async def run():
            with TempDir() as tmp:
                studio, _, _ = studio_with_catalog(tmp)
                with self.assertRaises(PermanentError):
                    await studio.enqueue_catalog_redraw(None, None)

        asyncio.run(run())


class ApprovalTest(unittest.TestCase):
    """Nothing reaches WB until a person approves the drawn gallery."""

    def test_the_drawn_gallery_waits_and_sends_nothing(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                out = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(out["queued"][0]["job"])
                result, _ = await run_job(studio, repo, job)
                repo.complete(job.id, result)
                self.assertEqual(result["approval"], "waiting")
                self.assertEqual(studio.photos.publisher.api.saved, [])
                self.assertEqual(sorted(result["images"]), ["black", "white"])
                rows = studio.photo_review("waiting")
                self.assertEqual([row["id"] for row in rows], [job.id])
                self.assertEqual(rows[0]["wb"]["white"]["photos_before"], 11)

        asyncio.run(run())

    def test_approval_sends_the_frames_without_drawing_them_again(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                out = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(out["queued"][0]["job"])
                repo.complete(job.id, (await run_job(studio, repo, job))[0])
                taken = studio.decide_photos([job.id], True)
                self.assertEqual(len(taken["queued"]), 1)
                self.assertEqual(repo.get(job.id).status.value, "pending")
                result, generator = await run_job(studio, repo, repo.get(job.id))
                self.assertEqual(result["approval"], "published")
                self.assertEqual([path for path, _ in studio.photos.publisher.api.saved],
                                 ["/content/v3/media/save"] * 2)
                # the frames were paid for once: the approved run only sends them
                self.assertEqual([c for c in generator.calls if (c[0] if isinstance(c, tuple) else c) == "collage"], [])

        asyncio.run(run())

    def test_a_rejected_gallery_never_reaches_wb(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                out = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(out["queued"][0]["job"])
                repo.complete(job.id, (await run_job(studio, repo, job))[0])
                taken = studio.decide_photos([job.id], False, "кадры не те")
                self.assertEqual(len(taken["rejected"]), 1)
                stored = repo.get(job.id)
                self.assertEqual((stored.status.value, stored.result["approval"]), ("done", "rejected"))
                self.assertEqual(stored.result["rejection"], "кадры не те")
                self.assertEqual(studio.photos.publisher.api.saved, [])
                self.assertEqual(studio.photo_review("waiting"), [])

        asyncio.run(run())

    def test_a_decision_is_taken_once(self):
        async def run():
            with TempDir() as tmp:
                studio, repo, _ = studio_with_catalog(tmp)
                out = await studio.enqueue_catalog_redraw([PRINT])
                job = repo.get(out["queued"][0]["job"])
                repo.complete(job.id, (await run_job(studio, repo, job))[0])
                studio.decide_photos([job.id], True)
                again = studio.decide_photos([job.id, "0" * 32], True)
                self.assertEqual(again["queued"], [])
                self.assertEqual([row["reason"] for row in again["skipped"]],
                                 ["Эта перерисовка не ждёт решения", "Задача не найдена"])

        asyncio.run(run())


class CheapRedrawTest(unittest.TestCase):
    """A redraw is drawn cheaply: low collage and smaller reference shirts, card generation untouched."""

    def test_the_collage_goes_out_low_with_a_smaller_input(self):
        with TempDir() as tmp:
            studio, _, _ = studio_with_catalog(tmp)
            studio.photos.env = {"PRINTFLOW_WB_TEMPLATE_QUALITY": "medium", "PRINTFLOW_WB_FRAME_INPUT_SIDE": "768"}
            cheap = studio.photos.cheap()
            self.assertEqual(cheap["PRINTFLOW_WB_TEMPLATE_QUALITY"], "low")
            self.assertEqual(cheap["PRINTFLOW_WB_FRAME_INPUT_SIDE"], "512")

    def test_the_settings_can_be_raised_by_environment(self):
        with TempDir() as tmp:
            studio, _, _ = studio_with_catalog(tmp)
            studio.photos.env = {"PRINTFLOW_WB_REDRAW_QUALITY": "medium", "PRINTFLOW_WB_REDRAW_INPUT_SIDE": "768"}
            cheap = studio.photos.cheap()
            self.assertEqual(cheap["PRINTFLOW_WB_TEMPLATE_QUALITY"], "medium")
            self.assertEqual(cheap["PRINTFLOW_WB_FRAME_INPUT_SIDE"], "768")

    def test_card_generation_keeps_its_own_quality(self):
        with TempDir() as tmp:
            studio, _, _ = studio_with_catalog(tmp)
            studio.photos.env = {"PRINTFLOW_WB_TEMPLATE_QUALITY": "medium"}
            # the studio environment itself is not touched by the redraw override
            self.assertEqual(studio.cards.env.get("PRINTFLOW_WB_TEMPLATE_QUALITY"), None)
            self.assertEqual(studio.photos.env["PRINTFLOW_WB_TEMPLATE_QUALITY"], "medium")


class CatalogClientTest(unittest.TestCase):
    def test_take_walks_the_pages(self):
        catalog = FakeCatalog(items=[item(f"TEE-0000000{n:02}-002") for n in range(10)])
        taken = asyncio.run(catalog.take(limit=7))
        self.assertEqual(len(taken), 7)
        self.assertEqual(taken[0]["id"], "TEE-000000000-002")

    def test_the_page_limit_of_the_catalogue_is_respected(self):
        catalog = FakeCatalog()
        asyncio.run(catalog.prints(limit=500))
        self.assertEqual(catalog.asked[-1][1]["limit"], 96)


if __name__ == "__main__":
    unittest.main()
