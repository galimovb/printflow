import asyncio, unittest
from support import TempDir, new_repository
from support_mousepad import FakeStorage
from printflow.domain.errors import PermanentError, RetryLater
from printflow.domain.models import JobKind, JobStatus
from printflow.wb_studio.application.studio import Studio
from printflow.wb_studio.config import load_config
from printflow.wb_studio.domain.ozon_card import SIZE_VALUES, card_items, group_items, offer_id, product_name
from printflow.wb_studio.infrastructure.ozon import Ozon

KEYS = {'NADEL_STORE_OZON_CLIENT_ID': '3567313', 'NADEL_STORE_OZON_CLIENT_SECRET': 'key'}
OZON = load_config()['ozon']


def card(number=7):
    return {'number': number, 'theme': 'мустанг', 'title': f'Футболка с принтом «Мустанг {number}»',
            'description': 'Описание с WB, один в один.', 'audience': 'unisex',
            'codes': {'white': f'TEE-{number:09}-100W', 'black': f'TEE-{number:09}-100B'},
            'images': {c: [f'https://s3/{number}/{c}/{i}.jpg' for i in range(6)] for c in ('white', 'black')}}


def finished(number=7):
    """A WB card as the queue leaves it: codes, texts and frames."""
    return {'vendor_codes': card(number)['codes'], 'images': card(number)['images'],
            'text': {'title': card(number)['title'], 'description': card(number)['description']},
            'analysis': {'audience': 'unisex'}}


class FakeOzon(Ozon):
    """The Seller API without the network: remembers what was imported, answers like a finished task."""

    def __init__(self, env=None, fail: set[str] | None = None):
        super().__init__(env or KEYS)
        self.imported, self.fail, self.tasks, self.bound, self.sku_waits = [], fail or set(), 0, [], []

    async def bind_certificate(self, certificate_id, product_ids):
        self.bound.append((certificate_id, list(product_ids)))
        return len(product_ids)

    async def wait_skus(self, product_ids, **kwargs):
        self.sku_waits.append(list(product_ids))
        return []

    async def states(self, product_ids):
        """Everything imported here has a SKU and no complaints, unless a test says otherwise."""
        return {int(product): {"sku": True, "offer_id": "", "errors": []} for product in product_ids}

    async def import_items(self, items):
        self.imported.append(items)
        self.tasks += 1
        return self.tasks

    async def wait_task(self, task_id, **kwargs):
        items = self.imported[task_id - 1]
        return {'done': True, 'items': [
            {'offer_id': item['offer_id'], 'product_id': 0 if item['offer_id'] in self.fail else 100 + index,
             'status': 'failed' if item['offer_id'] in self.fail else 'imported',
             'errors': ['Артикул уже есть'] if item['offer_id'] in self.fail else []}
            for index, item in enumerate(items)]}


class OzonPayloadTest(unittest.TestCase):
    def test_every_size_of_both_colors_keeps_the_wb_article_title_and_description(self):
        items = card_items(card(), OZON, OZON['sizes'], group='G1')
        self.assertEqual(len(items), 14)
        self.assertEqual(items[0]['offer_id'], 'TEE-000000007-100W-XS')
        self.assertEqual(items[0]['name'], 'Футболка с принтом «Мустанг 7», белая, размер XS')
        annotation = next(a for a in items[0]['attributes'] if a['id'] == 4191)
        self.assertEqual(annotation['values'][0]['value'], 'Описание с WB, один в один.')
        self.assertEqual(items[0]['description_category_id'], 200000933)
        self.assertEqual(items[0]['type_id'], 93244)
        self.assertEqual(items[0]['images'], [f'https://s3/7/white/{i}.jpg' for i in range(6)])

    def test_both_colors_and_all_sizes_share_one_merge_group(self):
        groups = {next(a['values'][0]['value'] for a in item['attributes'] if a['id'] == 8292)
                  for item in card_items(card(), OZON, OZON['sizes'], group='G1')}
        self.assertEqual(len(groups), 1)

    def test_size_attribute_and_price_follow_the_size(self):
        items = {item['offer_id'].rsplit('-', 1)[1]: item for item in card_items(card(), OZON, ['M', 'XL'], group='G1')}
        self.assertEqual(next(a['values'] for a in items['M']['attributes'] if a['id'] == 4295), [SIZE_VALUES['M']])
        self.assertEqual(items['M']['price'], '2499')
        self.assertEqual(items['XL']['price'], '2700')

    def test_a_card_without_text_or_photos_is_refused_before_any_request(self):
        empty = card() | {'description': ''}
        with self.assertRaises(ValueError):
            card_items(empty, OZON, OZON['sizes'], group='G1')
        with self.assertRaises(ValueError):
            card_items(card() | {'images': {'white': [], 'black': []}}, OZON, OZON['sizes'], group='G1')
        with self.assertRaises(ValueError):
            card_items(card(), OZON, ['XXXL'], group='G1')

    def test_offer_id_and_name_stay_inside_ozon_limits(self):
        long = 'ы' * 600
        self.assertLessEqual(len(offer_id('TEE-000000007-100W', 'XS')), 50)
        self.assertLessEqual(len(product_name(long, 'white', 'XS')), 500)


class OzonQueueTest(unittest.TestCase):
    def studio(self, repo, ozon):
        return Studio(repo, FakeStorage(), KEYS, ozon=ozon)

    def published_card(self, repo, group=''):
        """A card that is already on WB: a finished wb_card plus the publication that sent it."""
        payload = {'kind': 'wb_card', 'theme': 'мустанг'}
        if group:
            payload['merge_group'] = group
        job, _ = repo.create(payload, product='tee_wb', numbered=True)
        repo.complete(job.id, finished(job.design_number))
        repo.create({'kind': 'wb_publish', 'card_ids': [job.id]}, product='tee_wb')
        return repo.get(job.id)

    def test_only_cards_on_wb_are_offered_and_each_gets_one_job(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            on_wb = self.published_card(repo)
            waiting, _ = repo.create({'kind': 'wb_card', 'theme': 'другая'}, product='tee_wb', numbered=True)
            repo.complete(waiting.id, finished(waiting.design_number))
            studio = self.studio(repo, FakeOzon())
            rows = studio.ozon_queue('all')
            self.assertEqual([row['id'] for row in rows], [on_wb.id])
            queued = studio.enqueue_ozon(None, None)
            self.assertEqual(len(queued['queued']), 1)
            again = studio.enqueue_ozon(None, None)
            self.assertEqual(len(again['queued']), 0)

    def test_designs_of_one_wb_card_go_into_one_ozon_publication(self):
        async def run():
            with TempDir() as tmp:
                repo = new_repository(tmp)
                members = [self.published_card(repo, group='PFWG-1') for _ in range(3)]
                self.published_card(repo, group='PFWG-2')
                ozon = FakeOzon()
                studio = self.studio(repo, ozon)
                queued = studio.enqueue_ozon(None, None)
                self.assertEqual(len(queued['queued']), 2)  # one job per WB merge group
                first = next(item for item in queued['queued'] if item['group'] == 'PFWG-1#1')
                self.assertEqual(first['cards'], 3)
                job = next(j for j in repo.all('tee_wb')
                           if j.kind == JobKind.OZON_PUBLISH and j.payload['group'] == 'PFWG-1#1')
                result = await studio.publish_to_ozon(job, lambda *_: None)
                self.assertEqual(result['created'], 3 * 14)
                sent = [item for batch in ozon.imported for item in batch]
                groups = {next(a['values'][0]['value'] for a in item['attributes'] if a['id'] == 8292)
                          for item in sent}
                self.assertEqual(len(groups), 1)  # three designs, one Ozon card
                variants = {next(a['values'][0]['value'] for a in item['attributes'] if a['id'] == 10097)
                            for item in sent}
                self.assertEqual(variants, {'1 белая', '1 чёрная', '2 белая', '2 чёрная', '3 белая', '3 чёрная'})
                repo.complete(job.id, result)
                row = next(r for r in studio.ozon_queue('sent') if r['id'] == members[0].id)
                self.assertEqual(row['ozon']['created'], 14)  # the row counts this card's own offers
        asyncio.run(run())

    def test_a_wb_group_is_cut_into_cards_of_six_designs(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            for _ in range(10):  # a full WB merge group
                self.published_card(repo, group='PFWG-10')
            studio = self.studio(repo, FakeOzon())
            queued = studio.enqueue_ozon(None, None)
            self.assertEqual(sorted(item['cards'] for item in queued['queued']), [4, 6])
            self.assertEqual({item['group'] for item in queued['queued']}, {'PFWG-10#1', 'PFWG-10#2'})

    def test_a_group_larger_than_one_import_goes_in_batches(self):
        async def run():
            with TempDir() as tmp:
                repo = new_repository(tmp)
                for _ in range(8):  # one card of six designs plus one of two: 84 and 28 offers
                    self.published_card(repo, group='PFWG-big')
                ozon = FakeOzon()
                studio = self.studio(repo, ozon)
                studio.enqueue_ozon(None, None)
                jobs = [j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH]
                results = [await studio.publish_to_ozon(job, lambda *_: None) for job in jobs]
                self.assertEqual(sorted(r['created'] for r in results), [28, 84])
        asyncio.run(run())

    def test_limit_takes_the_oldest_cards_first(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            cards = [self.published_card(repo) for _ in range(3)]
            studio = self.studio(repo, FakeOzon())
            queued = studio.enqueue_ozon(None, 2)
            self.assertEqual([item['numbers'][0] for item in queued['queued']],
                             sorted(c.design_number for c in cards)[:2])

    def test_publication_sends_every_offer_and_the_page_shows_what_came_back(self):
        async def run():
            with TempDir() as tmp:
                repo = new_repository(tmp)
                card_job = self.published_card(repo)
                ozon = FakeOzon()
                studio = self.studio(repo, ozon)
                studio.enqueue_ozon([card_job.id], None)
                job = next(j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH)
                result = await studio.publish_to_ozon(job, lambda *_: None)
                self.assertEqual(len(ozon.imported[0]), 14)
                self.assertEqual((result['created'], result['failed']), (14, 0))
                # Clothing stays blocked without a quality document, so every new product is bound at once.
                self.assertEqual(ozon.bound, [(OZON['certificate_id'],
                                               [item['product_id'] for item in result['offers']])])
                self.assertEqual(result['certified'], 14)
                # Ozon refuses to bind a product whose SKU is not issued yet, so the job waits for them first.
                self.assertEqual(ozon.sku_waits, [[item['product_id'] for item in result['offers']]])
                repo.complete(job.id, result)
                row = next(r for r in studio.ozon_queue('sent') if r['id'] == card_job.id)
                self.assertEqual(row['ozon']['created'], 14)
                self.assertEqual(row['ozon']['status'], JobStatus.DONE)
        asyncio.run(run())

    def test_a_card_refused_for_every_offer_fails_loudly(self):
        async def run():
            with TempDir() as tmp:
                repo = new_repository(tmp)
                card_job = self.published_card(repo)
                every = {offer_id(code, size) for code in finished(card_job.design_number)['vendor_codes'].values()
                         for size in OZON['sizes']}
                studio = self.studio(repo, FakeOzon(fail=every))
                studio.enqueue_ozon([card_job.id], None)
                job = next(j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH)
                with self.assertRaises(PermanentError):
                    await studio.publish_to_ozon(job, lambda *_: None)
        asyncio.run(run())

    def test_a_product_without_sku_yet_only_delays_the_job(self):
        async def run():
            class Slow(FakeOzon):
                async def request(self, path, body):
                    if "certificate/bind" not in path:
                        return {"items": []}
                    raise PermanentError('Ozon /v1/product/certificate/bind: 400 '
                                         '{"message":"FailedPrecondition: в списке присутствуют товары без SKU"}')

                async def bind_certificate(self, certificate_id, product_ids):
                    return await Ozon.bind_certificate(self, certificate_id, product_ids)

            with TempDir() as tmp:
                repo = new_repository(tmp)
                card_job = self.published_card(repo)
                studio = self.studio(repo, Slow())
                studio.enqueue_ozon([card_job.id], None)
                job = next(j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH)
                with self.assertRaises(RetryLater) as caught:
                    await studio.publish_to_ozon(job, lambda *_: None)
                self.assertGreater(caught.exception.delay_sec, 0)  # the queue needs a delay to come back
        asyncio.run(run())

    def test_a_full_certificate_stops_the_job_instead_of_looping(self):
        """A document that holds its 50 000 products never becomes bindable by waiting (2026-11-18)."""
        async def run():
            class Full(FakeOzon):
                async def request(self, path, body):
                    if "certificate/bind" not in path:
                        return {"items": []}
                    raise PermanentError('Ozon /v1/product/certificate/bind: 400 {"code":9,"message":'
                                         '"FailedPrecondition: Можно привязать не больше 50000 товаров '
                                         'к сертификату — доступно 0"}')

                async def bind_certificate(self, certificate_id, product_ids):
                    return await Ozon.bind_certificate(self, certificate_id, product_ids)

            with TempDir() as tmp:
                repo = new_repository(tmp)
                card_job = self.published_card(repo)
                studio = self.studio(repo, Full())
                studio.enqueue_ozon([card_job.id], None)
                job = next(j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH)
                with self.assertRaises(PermanentError) as caught:
                    await studio.publish_to_ozon(job, lambda *_: None)
                self.assertIn('заполнен', str(caught.exception))
        asyncio.run(run())

    def test_text_goes_to_ozon_without_hieroglyphs(self):
        """Ozon never creates a card whose text has kanji: DESCRIPTION_DECLINE, and no SKU ever (2026-11-18)."""
        from printflow.wb_studio.domain.ozon_card import plain_text

        self.assertEqual(plain_text("Иероглифы «東京» и «喰種», 100% cotton"), "Иероглифы и, 100% cotton")
        self.assertEqual(plain_text("строка\nвторая   строка 🙂"), "строка\nвторая строка")
        self.assertEqual(plain_text("Tokyo Ghoul 東京喰種"), "Tokyo Ghoul")

    def test_a_refused_product_does_not_hold_up_the_rest(self):
        """One product Ozon refused used to make it reject the whole batch, and the job repeated for ever."""
        async def run():
            class Picky(FakeOzon):
                async def states(self, product_ids):
                    ids = [int(product) for product in product_ids]
                    return {product: {"sku": index > 0, "offer_id": f"OFFER-{index}",
                                      "errors": [] if index > 0 else ["DESCRIPTION_DECLINE"]}
                            for index, product in enumerate(ids)}  # fmt: skip

            with TempDir() as tmp:
                repo = new_repository(tmp)
                card_job = self.published_card(repo)
                ozon = Picky()
                studio = self.studio(repo, ozon)
                studio.enqueue_ozon([card_job.id], None)
                job = next(j for j in repo.all('tee_wb') if j.kind == JobKind.OZON_PUBLISH)
                state = await studio.publish_to_ozon(job, lambda *_: None)
                bound = ozon.bound[0][1]
                self.assertEqual(state["declined"], {"OFFER-0": ["DESCRIPTION_DECLINE"]})
                self.assertEqual(len(bound), state["created"] - 1)  # everything but the refused one
        asyncio.run(run())

    def test_without_keys_nothing_is_queued(self):
        with TempDir() as tmp:
            repo = new_repository(tmp)
            self.published_card(repo)
            studio = Studio(repo, FakeStorage(), {})
            with self.assertRaises(PermanentError):
                studio.enqueue_ozon(None, 5)


if __name__ == '__main__':
    unittest.main()
