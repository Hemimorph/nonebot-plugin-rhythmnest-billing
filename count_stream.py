import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class CountStreamResult:
    output: str
    cache_age_minutes: int | None = None


class CountStreamClient:
    def __init__(
        self,
        endpoint: str | None,
        cache_ttl_minutes: float = 15,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cache_ttl_minutes < 0:
            raise ValueError("cache_ttl_minutes must not be negative")
        self._endpoint = endpoint.strip() if endpoint else None
        self._cache_ttl_seconds = cache_ttl_minutes * 60
        self._clock = clock
        self._cached_output: str | None = None
        self._cached_at: float | None = None
        self._fetch_lock = asyncio.Lock()
        self._owns_http_client = http_client is None
        self._http_client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=timeout)
        )

    async def aclose(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    async def fetch(self) -> CountStreamResult | None:
        if not self._endpoint:
            return None

        cached_result = self._get_cached_result()
        if cached_result is not None:
            return cached_result

        async with self._fetch_lock:
            cached_result = self._get_cached_result()
            if cached_result is not None:
                return cached_result
            return await self._fetch_and_cache()

    def _get_cached_result(self) -> CountStreamResult | None:
        if self._cached_output is None or self._cached_at is None:
            return None
        now = self._clock()
        cache_age_seconds = max(0.0, now - self._cached_at)
        if cache_age_seconds >= self._cache_ttl_seconds:
            return None
        return CountStreamResult(
            output=self._cached_output,
            cache_age_minutes=int(cache_age_seconds // 60),
        )

    async def _fetch_and_cache(self) -> CountStreamResult | None:
        assert self._endpoint is not None
        async with self._http_client.stream(
            "GET",
            self._endpoint,
            headers={"Accept": "text/plain"},
        ) as response:
            response.raise_for_status()
            chunks = [chunk async for chunk in response.aiter_text()]

        output = "".join(chunks).strip()
        if not output:
            return None
        self._cached_output = output
        self._cached_at = self._clock()
        return CountStreamResult(output=output)


def append_model_count_output(
    message: str,
    result: CountStreamResult | None,
) -> str:
    if result is None:
        return message
    if result.cache_age_minutes is None:
        heading = "大模型输出："
    else:
        heading = f"大模型输出（缓存于{result.cache_age_minutes}分钟前）："
    return f"{message}\n\n{heading}\n\n{result.output}"


__all__ = (
    "CountStreamClient",
    "CountStreamResult",
    "append_model_count_output",
)
