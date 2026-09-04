from types import TracebackType

import httpx


class UnlockError(Exception):
    """Raised when an unlock key cannot be obtained safely."""


class UnlockClient:
    def __init__(
        self,
        endpoint: str | None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._endpoint = endpoint.strip() if endpoint else None
        self._owns_http_client = http_client is None
        self._http_client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=timeout)
        )

    async def __aenter__(self) -> "UnlockClient":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    async def fetch_key(self) -> str:
        if not self._endpoint:
            raise UnlockError("unlock_endpoint is not configured")

        try:
            response = await self._http_client.get(
                self._endpoint,
                headers={"Accept": "text/plain"},
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise UnlockError(f"unlock endpoint request failed: {error}") from error

        key = response.text.strip()
        if not key.isascii() or not key.isdigit():
            raise UnlockError("unlock endpoint returned a non-numeric key")
        return key


__all__ = ("UnlockClient", "UnlockError")
