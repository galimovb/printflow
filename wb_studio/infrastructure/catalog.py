"""The print catalogue of the main store: the list of prints the photo redraw is chosen from.

Its prints are the shop's own articles (TEE-000008427-002), each with one or two color files in the prints
bucket (TEE-000008427-002W.png). The catalogue knows nothing about WB; whether an article is on WB is
answered by WB itself, and what is already redrawn is kept in our own queue, not there.
"""

import httpx

from printflow.domain.errors import PermanentError, RetryLater

BASE = "http://77.91.112.122:8095"
PAGE_LIMIT = 96  # the catalogue refuses a larger page


class PrintCatalog:
    def __init__(self, env, request=None, timeout: float = 60.0):
        self.base = (env.get("PRINTFLOW_PRINT_CATALOG_URL") or BASE).rstrip("/")
        self.timeout = timeout
        self._request = request  # tests pass their own

    async def request(self, path: str, params: dict | None = None) -> dict:
        if self._request:
            return await self._request(path, params or {})
        async with httpx.AsyncClient(timeout=self.timeout, base_url=self.base) as http:
            try:
                response = await http.get(path, params=params or {})
            except httpx.TransportError as error:
                raise RetryLater(f"Каталог принтов недоступен: {error}", 60) from error
        if response.status_code >= 500:
            raise RetryLater(f"Каталог принтов: {response.status_code}", 60)
        if response.status_code >= 400:
            raise PermanentError(f"Каталог принтов {path}: {response.status_code} {response.text[:200]}")
        return response.json()

    async def summary(self) -> dict:
        """Totals, themes and clusters: what the filters of the page are built from."""
        return await self.request("/api/summary")

    async def prints(self, *, q: str = "", topic: str = "", cluster: str = "", status: str = "",
                     sort: str = "sales_desc", page: int = 1, limit: int = PAGE_LIMIT) -> dict:  # fmt: skip
        params = {"q": q, "topic": topic, "cluster": cluster, "status": status,
                  "sort": sort, "page": max(1, page), "limit": min(PAGE_LIMIT, max(1, limit))}  # fmt: skip
        return await self.request("/api/prints", {key: value for key, value in params.items() if value != ""})

    async def take(self, *, limit: int, **filters) -> list[dict]:
        """The first `limit` prints of a filter, page by page: what a bulk redraw is queued from."""
        taken: list[dict] = []
        page = 1
        while len(taken) < limit:
            data = await self.prints(page=page, limit=PAGE_LIMIT, **filters)
            items = data.get("items") or []
            if not items:
                break
            taken += items
            if len(taken) >= int(data.get("total") or 0):
                break
            page += 1
        return taken[:limit]
