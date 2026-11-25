"""Ozon Seller API, only what the WB-to-Ozon publication needs: import a batch and watch its task.

Keys come from the cabinet chosen in the environment (NADEL_STORE by default), never from the shopper or
mousepad products: those are other accounts.
"""

import asyncio

import httpx

from printflow.domain.errors import PermanentError, RetryLater

BASE = "https://api-seller.ozon.ru"
PREFIX = "NADEL_STORE_OZON"


class Ozon:
    def __init__(self, env, prefix: str = PREFIX, request=None, timeout: float = 120.0):
        self.client_id = (env.get(f"{prefix}_CLIENT_ID") or "").strip()
        self.key = (env.get(f"{prefix}_CLIENT_SECRET") or env.get(f"{prefix}_API_KEY") or "").strip()
        self.timeout = timeout
        self._request = request  # tests pass their own

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.key)

    def check(self) -> None:
        if not self.configured:
            raise PermanentError(f"Нет ключей Ozon: {PREFIX}_CLIENT_ID и {PREFIX}_CLIENT_SECRET")

    async def request(self, path: str, body: dict) -> dict:
        self.check()
        if self._request:
            return await self._request(path, body)
        headers = {"Client-Id": self.client_id, "Api-Key": self.key, "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=self.timeout, base_url=BASE, headers=headers) as http:
            response = await http.post(path, json=body)
        if response.status_code == 429:
            raise RetryLater("Ozon: превышен лимит запросов", 60)
        if response.status_code >= 500:
            raise RetryLater(f"Ozon {path}: {response.status_code}", 30)
        if response.status_code >= 400:
            raise PermanentError(f"Ozon {path}: {response.status_code} {response.text[:300]}")
        return response.json()

    async def import_items(self, items: list[dict]) -> int:
        """POST /v3/product/import — up to 100 offers; the answer is the task to watch."""
        if not items:
            raise PermanentError("Ozon import: пустой список товаров")
        data = await self.request("/v3/product/import", {"items": items})
        task = (data.get("result") or {}).get("task_id")
        if not task:
            raise PermanentError(f"Ozon import: нет task_id в ответе ({str(data)[:200]})")
        return int(task)

    async def task_state(self, task_id: int) -> dict:
        """What the import did with every offer: imported, its product_id, or why it was refused."""
        data = await self.request("/v1/product/import/info", {"task_id": task_id})
        items = ((data.get("result") or {}).get("items")) or []
        done = all(str(item.get("status", "")).lower() in ("imported", "failed") for item in items) and bool(items)
        return {
            "done": done,
            "items": [
                {
                    "offer_id": item.get("offer_id", ""),
                    "product_id": item.get("product_id") or 0,
                    "status": item.get("status", ""),
                    "errors": [str(error.get("message") or error.get("code") or "") for error in (item.get("errors") or [])],
                }
                for item in items
            ],
        }

    async def wait_task(self, task_id: int, *, tries: int = 20, pause: float = 5.0) -> dict:
        """Ozon fills a task in a few seconds; a task still running after the tries is left for the next attempt."""
        state = {"done": False, "items": []}
        for _ in range(tries):
            state = await self.task_state(task_id)
            if state["done"]:
                return state
            await asyncio.sleep(pause)
        raise RetryLater(f"Ozon: задача {task_id} ещё выполняется", 60)

    async def states(self, product_ids: list[int]) -> dict[int, dict]:
        """Per product: does it have a SKU, and if not, what Ozon objects to.

        A product Ozon refused (hieroglyphs in the text, a content ban, somebody else's brand) is never
        created and never gets a SKU; waiting for it is pointless, so its reasons are read here.
        """
        out: dict[int, dict] = {}
        ids = [int(product) for product in product_ids if product]
        for start in range(0, len(ids), 100):  # Ozon takes at most 100 per call
            chunk = ids[start:start + 100]
            data = await self.request("/v3/product/info/list", {"product_id": [str(p) for p in chunk]})
            for item in data.get("items") or []:
                errors = [str(error.get("code") or "") for error in (item.get("errors") or [])]
                out[int(item["id"])] = {
                    "sku": any(source.get("sku") for source in (item.get("sources") or [])),
                    "offer_id": item.get("offer_id", ""),
                    "errors": errors,
                }
        return out

    async def wait_skus(self, product_ids: list[int], *, tries: int = 6, pause: float = 10.0) -> list[int]:
        """Wait out the minute or two Ozon needs to issue SKUs; refused products are not waited for."""
        waiting = [int(product) for product in product_ids if product]
        for attempt in range(tries):
            states = await self.states(waiting)
            waiting = [product for product in waiting
                       if not states.get(product, {}).get("sku") and not states.get(product, {}).get("errors")]
            if not waiting:
                return []
            if attempt < tries - 1:
                await asyncio.sleep(pause)
        return waiting

    async def bind_certificate(self, certificate_id: int, product_ids: list[int]) -> int:
        """Without a quality document Ozon blocks clothing: «Не подтверждены документы качества».

        Binding the same product again is harmless, so a repeated job simply binds it once more.
        """
        ids = [int(product) for product in product_ids if product]
        for start in range(0, len(ids), 100):  # Ozon takes at most 100 products per call
            try:
                await self.request("/v1/product/certificate/bind",
                                   {"certificate_id": int(certificate_id), "product_id": ids[start:start + 100]})
            except PermanentError as error:
                # A full document is not a wait: a certificate holds at most 50 000 products, and once it is
                # full every retry fails the same way. It cost a week of a looping queue that blamed the SKU
                # (2026-11-18), so the quota is reported as what it is and the job stops.
                if "доступно 0" in str(error) or "не больше" in str(error):
                    raise PermanentError(
                        f"Сертификат {certificate_id} заполнен: Ozon больше не принимает в него товары. "
                        "Выберите другой документ качества в config.json (ozon.certificate_id)."
                    ) from error
                # A product whose SKU Ozon has not issued yet cannot be bound; the queue comes back to it.
                if "без SKU" in str(error) or "FailedPrecondition" in str(error):
                    raise RetryLater("Ozon ещё не выдал SKU новым товарам: сертификат привяжем следующей попыткой", 120) from error
                raise
        return len(ids)

    async def limits(self) -> dict:
        return await self.request("/v4/product/info/limit", {})
