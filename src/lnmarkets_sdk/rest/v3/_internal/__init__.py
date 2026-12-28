"""Internal HTTP client - not part of public API."""

from collections.abc import Mapping

import httpx
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from .models import APIAuthContext, APIMethod
from .utils import create_auth_headers, flatten_query, prepare_params

# The connection failed somewhere behind the API, maybe after the request was
# processed: a trade can be open even though its POST got a 503. The other methods
# read or set a fixed value, so sending them twice cannot apply a change twice.
_UPSTREAM_FAILURE_STATUS = frozenset({502, 503, 504})

# Connection-phase transport errors only: the request never reached the server,
# so retrying cannot duplicate a side effect. Read/Write timeouts are excluded
# on purpose — the server may already have processed the request.
_RETRYABLE_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)


def _is_retryable(method: APIMethod, status_code: int) -> bool:
    # 429 is always safe: the rate limiter runs before the request is processed.
    return status_code == 429 or (
        method != "POST" and status_code in _UPSTREAM_FAILURE_STATUS
    )


class _RetryableStatus(Exception):
    """Internal signal: response carries a status code worth retrying."""

    def __init__(self, response: httpx.Response) -> None:
        super().__init__(f"Retryable status {response.status_code}")
        self.response = response


class BaseClient:
    """Internal HTTP client for making requests."""

    def __init__(
        self,
        base_url: str,
        timeout: float,
        auth: APIAuthContext | None = None,
        custom_headers: dict[str, str] | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 8.0,
    ) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.auth = auth
        self.custom_headers = custom_headers or {}
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self._client: httpx.AsyncClient | None = None
        # Exponential backoff with full jitter; `initial` doubles as the floor
        # so the first retry never fires faster than the rate-limit window.
        self._backoff = wait_exponential_jitter(
            initial=retry_base_delay, max=retry_max_delay
        )

    async def __aenter__(self) -> "BaseClient":
        """Enter async context manager."""
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={**self.custom_headers},
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        """Exit async context manager."""
        if self._client:
            await self._client.aclose()

    def _wait(self, retry_state: RetryCallState) -> float:
        """Backoff wait, honoring a 429 Retry-After header when present."""
        outcome = retry_state.outcome
        if outcome is not None and outcome.failed:
            exc = outcome.exception()
            if isinstance(exc, _RetryableStatus) and exc.response.status_code == 429:
                retry_after = exc.response.headers.get("Retry-After")
                if retry_after:
                    try:
                        # Never wait less than the base delay so a retry can't
                        # itself trip the rate limit.
                        return max(float(retry_after), self.retry_base_delay)
                    except ValueError:
                        pass  # HTTP-date form unsupported; fall back to backoff.
        return self._backoff(retry_state)

    async def request(
        self,
        method: APIMethod,
        path: str,
        params: BaseModel | Mapping[str, object] | None = None,
        credentials: bool = False,
    ) -> httpx.Response:
        """Make HTTP request and return response, retrying transient failures."""
        client = self._client
        if client is None:
            raise RuntimeError("Client must be used within async context manager")
        auth = self.auth if credentials else None
        if credentials and auth is None:
            raise ValueError("Authentication required but no credentials provided")

        in_query = method in ("GET", "DELETE")
        params_dict = prepare_params(params)
        if params_dict and in_query:
            params_dict = flatten_query(params_dict)

        async def _send() -> httpx.Response:
            request = client.build_request(
                method,
                path,
                params=params_dict if in_query else None,
                json=None if in_query else params_dict,
            )
            if auth is not None:
                # Sign the query and body as sent, with the API route even when
                # `hostname` adds a path prefix. Sign on every attempt so the
                # timestamp stays fresh across backoff delays.
                route = f"/v3{path.partition('?')[0]}"
                body = request.content.decode()
                if body:
                    request.headers["Content-Type"] = "application/json"
                query = request.url.query.decode()
                data = body or (f"?{query}" if query else "")
                request.headers.update(create_auth_headers(auth, method, route, data))
            response = await client.send(request)

            if _is_retryable(method, response.status_code):
                raise _RetryableStatus(response)
            return response

        if self.max_retries <= 0:
            try:
                return await _send()
            except _RetryableStatus as exc:
                return exc.response

        retryer = AsyncRetrying(
            stop=stop_after_attempt(self.max_retries + 1),
            wait=self._wait,
            retry=retry_if_exception_type((*_RETRYABLE_EXCEPTIONS, _RetryableStatus)),
            reraise=True,
        )
        try:
            return await retryer(_send)
        except _RetryableStatus as exc:
            # Retries exhausted: hand the final response to the normal
            # error-parsing path so callers still get an APIException.
            return exc.response
