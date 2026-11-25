"""Publishing finished WB cards to Ozon: same articles, same titles, same descriptions, one offer per size.

The designs that WB merged onto one card are merged onto one Ozon card too, so a queue job is a whole WB merge
group. Only cards already on WB are offered, and a group that Ozon refuses does not hold up the rest.
"""

import collections
import copy

from printflow.domain.errors import PermanentError
from printflow.domain.models import JobKind, JobStatus
from printflow.wb_studio.config import load_config
from printflow.wb_studio.domain.models import PRODUCT
from printflow.wb_studio.domain.ozon_card import group_items

BATCH = 100  # Ozon takes at most 100 offers per import


class OzonPublications:
    def __init__(self, repository, env, ozon):
        self.repo = repository
        self.env = env
        self.ozon = ozon

    def settings(self) -> dict:
        ozon = load_config().get("ozon")
        if not ozon:
            raise PermanentError("В config.json нет блока ozon")
        return ozon

    def queue(self, view: str = "all") -> list[dict]:
        """Rows for the Ozon page: every card on WB with the state of its Ozon publication."""
        return self.repo.ozon_rows(view if view in ("waiting", "sent", "all") else "all")

    def groups(self, rows: list[dict]) -> dict[str, list[dict]]:
        """Cards by their WB merge group; a card without a group publishes on its own."""
        grouped = collections.defaultdict(list)
        for row in rows:
            grouped[row["group"] or f"single:{row['id']}"].append(row)
        return grouped

    def parts(self, members: list[dict], per_card: int) -> list[list[dict]]:
        """A WB group holds up to ten designs; an Ozon card takes `per_card` of them, so the group is cut up."""
        ordered = sorted(members, key=lambda row: row["design_number"])
        size = max(1, per_card)
        return [ordered[start : start + size] for start in range(0, len(ordered), size)]

    def enqueue(self, ids: list[str] | None = None, limit: int | None = None) -> dict:
        """One job per Ozon card: a WB merge group, cut into parts of `group_designs` designs."""
        self.ozon.check()
        per_card = int(self.settings().get("group_designs") or 0) or 10
        rows = self.repo.ozon_rows("all")
        if ids:
            wanted = {row["group"] or f"single:{row['id']}" for row in rows if row["id"] in set(ids)}
        else:
            free = [row for row in rows if not row["ozon"]]
            order = sorted(self.groups(free).items(), key=lambda item: min(r["design_number"] for r in item[1]))
            wanted = [key for key, _ in order]
            if limit:
                wanted = wanted[: max(0, limit)]
        groups = self.groups(rows)
        queued, skipped = [], []
        for key in wanted:
            members = [row for row in groups.get(key, []) if not row["ozon"]]
            if not members:
                skipped.append({"group": key, "reason": "уже отправлена"})
                continue
            for part, rows_of_card in enumerate(self.parts(members, per_card), start=1):
                cards = []
                for row in rows_of_card:
                    card = self.repo.get(row["id"])
                    if (not card or card.product != PRODUCT or card.kind != JobKind.WB_CARD
                            or card.status != JobStatus.DONE
                            or not (card.result.get("vendor_codes") or {}) or not (card.result.get("images") or {})):
                        skipped.append({"id": row["id"], "reason": "карточка не готова"})
                        continue
                    cards.append(card)
                if not cards:
                    continue
                name = f"{key}#{part}"
                job, created = self.repo.create(
                    {"kind": JobKind.OZON_PUBLISH.value, "group": name, "card_ids": [card.id for card in cards],
                     "numbers": [card.design_number for card in cards],
                     "theme": cards[0].payload.get("theme")},
                    product=PRODUCT, external_id=f"ozon:{name}",
                )  # fmt: skip
                if created:
                    queued.append({"group": name, "job": job.id, "cards": len(cards),
                                   "numbers": [card.design_number for card in cards]})
                else:
                    skipped.append({"group": name, "reason": "уже в очереди"})
        return {"queued": queued, "skipped": skipped}

    def draft(self, card) -> dict:
        """What one card gives Ozon: its articles, its texts, its photos."""
        result = card.result or {}
        text = result.get("text") or {}
        return {
            "number": card.design_number,
            "theme": card.payload.get("theme", ""),
            "title": text.get("title", ""),
            "description": text.get("description", ""),
            "audience": (result.get("analysis") or {}).get("audience", "unisex"),
            "codes": result.get("vendor_codes") or {},
            "images": result.get("images") or {},
        }

    async def publish(self, job, save):
        """The queue job: build every offer of the group, import it in batches, bind the certificate."""
        state = copy.deepcopy(job.result or {})
        if state.get("complete"):
            return state
        cards = [self.repo.get(card_id) for card_id in job.payload["card_ids"]]
        if not all(cards):
            raise PermanentError("Карточки группы не найдены")
        ozon = self.settings()
        if not state.get("tasks"):
            items = group_items([self.draft(card) for card in cards], ozon, ozon["sizes"], job.payload.get("group", ""))
            state["offers_sent"] = [item["offer_id"] for item in items]
            state["batches"] = [items[start : start + BATCH] for start in range(0, len(items), BATCH)]
            save("ozon_items_ready", state)
            state["tasks"] = []
            for batch in state.pop("batches"):
                state["tasks"].append(await self.ozon.import_items(batch))
                save("ozon_import_sent", state)
        offers = []
        for task in state["tasks"]:
            offers += (await self.ozon.wait_task(task))["items"]
        state["offers"] = offers
        state["created"] = sum(1 for item in offers if item["product_id"])
        state["failed"] = sum(1 for item in offers if not item["product_id"])
        save("ozon_imported", state)
        # Clothing without a quality document stays blocked, so the new products are bound right away.
        certificate = ozon.get("certificate_id")
        if certificate and state["created"]:
            products = [item["product_id"] for item in offers if item["product_id"]]
            state["certificate_id"] = certificate
            # Ozon issues SKUs a couple of minutes after the import and refuses to bind anything before that.
            state["without_sku"] = await self.ozon.wait_skus(products)
            # Only products that have a SKU can be bound: one refused product used to make Ozon reject the
            # whole batch, and the job then repeated for ever (2026-11-18). What Ozon refused is written down
            # with its reason instead, and the rest of the group still gets its document.
            states = await self.ozon.states(products)
            ready = [product for product in products if states.get(product, {}).get("sku")]
            state["declined"] = {states[product]["offer_id"] or str(product): states[product]["errors"]
                                 for product in products
                                 if not states.get(product, {}).get("sku") and states.get(product, {}).get("errors")}
            state["certified"] = await self.ozon.bind_certificate(certificate, ready) if ready else 0
        state["complete"] = True
        save("ozon_done", state)
        if state["created"] == 0:
            reasons = "; ".join(f"{item['offer_id']}: {', '.join(item['errors'])}" for item in offers[:3])
            raise PermanentError(f"Ozon отказал по всем артикулам группы. {reasons}"[:500])
        return state
