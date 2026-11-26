"""WB studio on the PrintFlow queue and S3.

discover -> one WB_CARD job per product -> review -> WB_PUBLISH per merge group.
Studio only wires the three services together and is what the queue, the API and the scripts talk to.
"""

import asyncio

from printflow.wb_studio.infrastructure.catalog import PrintCatalog
from printflow.wb_studio.infrastructure.ozon import Ozon
from printflow.wb_studio.infrastructure.wb.publisher import Publisher
from printflow.wb_studio.infrastructure.wb.search import discover

from .campaigns import Campaigns
from .cards import CardService
from .ozon import OzonPublications
from .photos import PhotoRedraws
from .publication import Publications
from .sets import ShirtSets
from .supervisor import supervise

__all__ = ["Studio"]


class Studio:
    def __init__(
        self,
        repository,
        storage,
        env,
        *,
        search=discover,
        generator=None,
        publisher=None,
        fetch=None,
        models=None,
        templates=None,
        ozon=None,
        catalog=None,
    ):
        self.repo = repository
        self.storage = storage
        self.env = env
        self.publisher = publisher or Publisher(env.get("PRINTFLOW_WB_API_KEY") or env.get("WB_API_KEY", ""))
        self.campaigns = Campaigns(repository, env, search)
        self.cards = CardService(
            repository, storage, env, generator=generator, fetch=fetch, models=models, templates=templates
        )
        self.publications = Publications(repository, env, self.publisher)
        self.ozon = OzonPublications(repository, env, ozon or Ozon(env))
        self.photos = PhotoRedraws(repository, self.cards, self.publisher, env, catalog or PrintCatalog(env))
        self.sets = ShirtSets(repository, self.cards, env)

        # Queue handlers and the API.
        self.configuration = self.campaigns.configuration
        self.campaign = self.campaigns.campaign
        self.urls = self.campaigns.urls
        self.sources = self.campaigns.sources
        self.discovery = self.campaigns.discovery
        self.enqueue_cards = self.campaigns.enqueue_cards
        self.top_up_campaigns = self.campaigns.top_up
        self.card = self.cards.card
        self.redraw_print_file = self.cards.print_file
        self.storage_buckets = self.cards.storage_buckets
        self.enqueue_publication = self.publications.enqueue_publication
        self.create_publication = self.publications.create_publication
        self.publish_finished_groups = self.publications.publish_finished_groups
        self.review_queue = self.publications.review_queue
        self.decide = self.publications.decide
        self.prints_queue = self.publications.prints_queue
        self.redraw_prints = self.publications.redraw_prints
        self.publish_approved = self.publications.publish_approved
        self.publish = self.publications.publish
        self.photo_queue = self.photos.rows
        self.catalog_summary = self.photos.catalog_summary
        self.catalog_page = self.photos.catalog_page
        self.enqueue_catalog_redraw = self.photos.enqueue_catalog
        self.photo_review = self.photos.review_rows
        self.decide_photos = self.photos.decide
        self.enqueue_photo_redraw = self.photos.enqueue
        self.redraw_photos = self.photos.redraw
        self.ozon_queue = self.ozon.queue
        self.enqueue_ozon = self.ozon.enqueue
        self.publish_to_ozon = self.ozon.publish
        self.set_themes = self.sets.themes
        self.set_prints = self.sets.prints
        self.enqueue_set = self.sets.enqueue
        self.set_rows = self.sets.rows
        self.make_set = self.sets.make

    async def supervise(self, stop: asyncio.Event, publish: bool, interval: float = 60) -> None:
        await supervise(self.campaigns, self.publications, stop, publish, interval)
