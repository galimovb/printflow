"""wb_set: galleries of shirt sets — code frames, group photos on template people, the print check and retries."""
import asyncio
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from support import TempDir, new_repository  # noqa: E402

from printflow.domain.errors import PermanentError  # noqa: E402
from printflow.domain.models import JobKind  # noqa: E402
from printflow.wb_studio.application import sets as sets_module  # noqa: E402
from printflow.wb_studio.application.sets import ShirtSets, genders  # noqa: E402
from printflow.wb_studio.domain.models import PRODUCT  # noqa: E402
from printflow.wb_studio.infrastructure.rendering.set_slides import SIZE, theme_line  # noqa: E402


def png(size=(400, 300), color=(200, 30, 30, 255)):
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


class Storage:
    def __init__(self):
        self.objects = {}
        self.puts = []

    async def get(self, bucket, key):
        return self.objects.get(f"{bucket}/{key}") or png((512, 768), (120, 120, 120, 255))

    async def put(self, bucket, key, data, content_type):
        self.objects[f"{bucket}/{key}"] = data
        self.puts.append(key)
        return f"https://s3/{bucket}/{key}"


class Listing:
    def list_objects_v2(self, Bucket, Delimiter):
        return {"CommonPrefixes": [{"Prefix": "imports_1/"}]}


class Generator:
    """Draws a plain photo; the print check fails `spoil` times, then passes."""

    def __init__(self, spoil=0):
        self.spoil = spoil
        self.edits = []
        self.checks = 0
        self.frame_input_side = 512
        self.template_quality = "low"
        self.frame_model = "image"
        self.analysis_model = "vision"
        self.frame_check = True

    async def edit(self, files, prompt, **kwargs):
        self.edits.append((len(files), prompt))
        return png((1024, 1536), (90, 140, 200, 255))

    async def chat_json(self, content, **kwargs):
        self.checks += 1
        count = sum(1 for c in content if c["type"] == "image_url") - 1
        bad = self.checks <= self.spoil
        return {"people": [{"person": i, "ok": not (bad and i == 2), "reason": "буквы другие" if bad and i == 2 else ""}
                           for i in range(1, count + 1)]}


def cards(storage, generator):
    manifest = {"templates": [{"source_id": f"w{i}", "side": "front", "color": c, "key": f"imports_1/w{i}-{c}.png"}
                              for i in range(10) for c in ("white", "black")]}
    storage.objects["women/imports_1/manifest.json"] = json.dumps(manifest).encode()
    template_storage = SimpleNamespace(get=storage.get, client=Listing())
    templates = SimpleNamespace(buckets={"male": "men", "female": "women"}, series=20, storage=template_storage)

    async def timeout(request):
        return await request

    return SimpleNamespace(storage=storage, generator_override=generator, templates=templates,
                           photo_slots=asyncio.Semaphore(4), with_photo_timeout=timeout, mockups_bucket="mockups")


def items(count=3):
    colors = ["white", "black", "white"]
    return [{"card_id": f"c{i}", "number": i, "title": f"t{i}", "color": colors[i],
             "print": f"https://storage.yandexcloud.net/tee-prints/p{i}.png"} for i in range(count)]


class SetsTest(unittest.TestCase):
    def job(self, repo, audience="mixed", count=3):
        job, _ = repo.create({"kind": JobKind.WB_SET.value, "set_id": "s1", "theme": "футболка с котами",
                              "audience": audience, "items": items(count)}, product=PRODUCT,
                             external_id=f"set:s1:{audience}")
        return job

    def run_make(self, service, repo, job):
        saved = []

        def save(stage, value):
            saved.append(stage)
            repo.save_progress(job.id, stage=stage, result=value)

        return asyncio.run(service.make(repo.get(job.id), save)), saved

    def test_people_of_each_variant(self):
        self.assertEqual(genders("male", 3), ["male"] * 3)
        self.assertEqual(genders("female", 2), ["female"] * 2)
        self.assertEqual(genders("mixed", 3), ["female", "male", "female"])
        self.assertEqual(genders("mixed", 2), ["female", "male"])

    def test_theme_on_the_cover(self):
        self.assertEqual(theme_line("футболка с котами"), "С котами")
        self.assertEqual(theme_line("Футболка оверсайз космос"), "Космос")
        self.assertEqual(theme_line("лена"), "Лена")

    def test_a_gallery_of_six_frames(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            storage, generator = Storage(), Generator()
            service = ShirtSets(repo, cards(storage, generator), {})
            result, _ = self.run_make(service, repo, self.job(repo))
            self.assertEqual(len(result["images"]), 6)
            self.assertTrue(all(result["images"]))
            self.assertEqual(len(generator.edits), 2)  # frames 2 and 4 only; 1, 3, 5, 6 are not drawn by a model
            first, second = result["people"]["1"], result["people"]["3"]
            self.assertEqual(len(set(first + second)), 6, "every person of the gallery is someone else")
            self.assertEqual([p.split(":")[0] for p in first], ["female", "male", "female"])
            cover = Image.open(io.BytesIO(storage.objects["mockups/sets/s1/mixed/01.jpg"]))
            self.assertEqual(cover.size, SIZE)
            group = Image.open(io.BytesIO(storage.objects["mockups/sets/s1/mixed/02.jpg"]))
            self.assertEqual(group.size, SIZE)

    def test_a_retry_keeps_what_is_done(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            storage, generator = Storage(), Generator()
            service = ShirtSets(repo, cards(storage, generator), {})
            job = self.job(repo, "male", 2)
            result, _ = self.run_make(service, repo, job)
            repo.complete(job.id, result)
            again, _ = self.run_make(service, repo, job)
            self.assertEqual(len(generator.edits), 2, "nothing drawn twice")
            self.assertEqual(again["images"], result["images"])

    def test_a_spoiled_print_is_drawn_once_more(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            generator = Generator(spoil=1)
            service = ShirtSets(repo, cards(Storage(), generator), {})
            result, saved = self.run_make(service, repo, self.job(repo))
            self.assertEqual(len(generator.edits), 3)
            self.assertIn("буквы другие", generator.edits[1][1], "the redraw is told what was wrong")
            self.assertIn("frame_rejected", saved)
            self.assertEqual(result["problems"], {})

    def test_spoiled_twice_fails_the_job(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            service = ShirtSets(repo, cards(Storage(), Generator(spoil=5)), {})
            with self.assertRaises(PermanentError):
                self.run_make(service, repo, self.job(repo))

    def test_enqueue_one_job_per_variant(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            service = ShirtSets(repo, cards(Storage(), Generator()), {})
            theme = [{"card_id": f"c{i}", "number": i, "title": "", "prints": {"white": "https://x/a/w.png",
                                                                              "black": "https://x/a/b.png"}}
                     for i in range(3)]
            service.prints = lambda name: theme if name == "кошки" else []
            done = service.enqueue("кошки", [{"card_id": "c0", "color": "white"}, {"card_id": "c1", "color": "black"}],
                                   ["male", "female", "mixed", "male"])
            self.assertEqual([q["audience"] for q in done["queued"]], ["male", "female", "mixed"])
            jobs = [j for j in repo.all(PRODUCT) if j.kind == JobKind.WB_SET]
            self.assertEqual({j.payload["set_id"] for j in jobs}, {done["set_id"]})
            with self.assertRaises(PermanentError):
                service.enqueue("кошки", [{"card_id": "c0", "color": "white"}], ["male"])
            with self.assertRaises(PermanentError):
                service.enqueue("кошки", [{"card_id": "c0", "color": "white"}, {"card_id": "c0", "color": "black"}],
                                ["male"])
            with self.assertRaises(PermanentError):
                service.enqueue("кошки", [{"card_id": "c0", "color": "white"}, {"card_id": "c9", "color": "white"}],
                                ["male"])
            rows = service.rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(rows[0]["variants"]), 3)


if __name__ == "__main__":
    unittest.main()
