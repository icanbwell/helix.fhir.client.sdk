# test_retryable_aiohttp_client.py
import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import ClientConnectionError, ClientResponseError, ClientSession, ClientTimeout, SocketTimeoutError, web
from aiohttp.test_utils import TestServer
from aioresponses import aioresponses
from multidict import CIMultiDict, CIMultiDictProxy

from helix_fhir_client_sdk.function_types import RefreshTokenResult
from helix_fhir_client_sdk.graph.test.test_simulate_graph_processor_mixin import (
    get_payload_function,
)
from helix_fhir_client_sdk.open_telemetry.attribute_names import (
    FhirClientSdkOpenTelemetryAttributeNames,
)
from helix_fhir_client_sdk.utilities import retryable_aiohttp_client
from helix_fhir_client_sdk.utilities.retryable_aiohttp_client import (
    RetryableAioHttpClient,
)


class _FakeSpanContextManager:
    """Stands in for TRACER.start_as_current_span()'s real context manager,
    since this package intentionally depends only on opentelemetry-api (a
    library concern) and not opentelemetry-sdk (the exporter/test-utility
    package an application would provide) — so there is no real Span/
    TracerProvider available to assert against in this repo's own tests.
    """

    def __init__(self, span: MagicMock) -> None:
        self._span = span

    def __enter__(self) -> MagicMock:
        return self._span

    def __exit__(self, *exc_info: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_get_success() -> None:
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com", headers=None)
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
async def test_retry_on_500() -> None:
    async with RetryableAioHttpClient(
        retries=2,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=500)
            with pytest.raises(ClientConnectionError):
                await client.get(url="http://test.com", headers=None)


@pytest.mark.asyncio
async def test_non_retryable_status_code() -> None:
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=400)
            response = await client.get(url="http://test.com", headers=None)
            assert not response.ok
            assert response.status == 400


@pytest.mark.asyncio
async def test_token_refresh_on_401() -> None:
    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        return RefreshTokenResult(access_token="new_token", expiry_date=None, abort_request=False)

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=401)
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com", headers={"Authorization": "Bearer old_token"})
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
async def test_handle_429() -> None:
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=429, headers={"Retry-After": "1"})
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com", headers=None)
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("throw_exception_on_error", [False, True])
async def test_handle_429_retries_exhausted_keeps_response_headers(throw_exception_on_error: bool) -> None:
    """When every attempt gets 429, the last attempt does not wait and the server's headers are kept."""
    request_id = "/8FF8FDBF04C44383D71A07CDACED9FD5+ref1_tOkq"

    async with RetryableAioHttpClient(
        retries=1,
        throw_exception_on_error=throw_exception_on_error,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
        refresh_token_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=429, headers={"Retry-After": "0", "X-Request-ID": request_id})
            # a long Retry-After on the last attempt: waiting for it would hit the timeout below
            m.get("http://test.com", status=429, headers={"Retry-After": "3600", "X-Request-ID": request_id})

            if throw_exception_on_error:
                with pytest.raises(ClientResponseError) as exc_info:
                    await asyncio.wait_for(client.get(url="http://test.com", headers=None), timeout=10)
                assert exc_info.value.status == 429
                assert exc_info.value.headers is not None
                assert exc_info.value.headers.get("X-Request-ID") == request_id
            else:
                response = await asyncio.wait_for(client.get(url="http://test.com", headers=None), timeout=10)
                assert not response.ok
                assert response.status == 500
                assert response.response_headers.get("X-Request-ID") == request_id


def _http_date_in(*, seconds: float) -> str:
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds), usegmt=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("throw_exception_on_error", [False, True])
@pytest.mark.parametrize(
    "retry_after, maximum_time_to_retry_on_429",
    [
        # a source server locked the client out for ~12.8 days; the default one-hour maximum applies
        pytest.param("1108935", 60 * 60, id="seconds-over-default-maximum"),
        pytest.param(_http_date_in(seconds=13 * 24 * 60 * 60), 60 * 60, id="http-date-over-default-maximum"),
        pytest.param("2", 1, id="seconds-over-custom-maximum"),
        # no Retry-After means a 60 second wait, which is over a 30 second maximum
        pytest.param(None, 30, id="missing-header-over-custom-maximum"),
    ],
)
async def test_handle_429_wait_over_maximum_fails_without_waiting_or_retrying(
    retry_after: str | None, maximum_time_to_retry_on_429: float, throw_exception_on_error: bool
) -> None:
    """A 429 asking for a longer wait than maximum_time_to_retry_on_429 fails at once, with retries left."""
    request_id = "synthetic-request-id"
    headers: dict[str, str] = {"X-Request-ID": request_id}
    if retry_after is not None:
        headers["Retry-After"] = retry_after

    async with RetryableAioHttpClient(
        retries=3,
        maximum_time_to_retry_on_429=maximum_time_to_retry_on_429,
        throw_exception_on_error=throw_exception_on_error,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
        refresh_token_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=429, headers=headers, repeat=True)

            if throw_exception_on_error:
                with pytest.raises(ClientResponseError) as exc_info:
                    await asyncio.wait_for(client.get(url="http://test.com", headers=None), timeout=5)
                assert exc_info.value.status == 429
                assert exc_info.value.headers is not None
                assert exc_info.value.headers.get("X-Request-ID") == request_id
            else:
                response = await asyncio.wait_for(client.get(url="http://test.com", headers=None), timeout=5)
                assert not response.ok
                assert response.status == 500
                assert response.response_headers.get("X-Request-ID") == request_id

            assert sum(len(calls) for calls in m.requests.values()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retry_after, maximum_time_to_retry_on_429, expected_sleeps",
    [
        pytest.param("1", 60 * 60, [1.0], id="seconds-under-default-maximum"),
        pytest.param("1", 1, [1.0], id="seconds-equal-to-maximum"),
        pytest.param("1108935", None, [1108935.0], id="no-maximum-keeps-old-behavior"),
        pytest.param(_http_date_in(seconds=-60), 0, [], id="http-date-in-the-past-does-not-wait"),
    ],
)
async def test_handle_429_wait_within_maximum_waits_then_retries(
    retry_after: str,
    maximum_time_to_retry_on_429: float | None,
    expected_sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 whose wait is within maximum_time_to_retry_on_429 (or with no maximum) waits for it, then retries."""
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    async with RetryableAioHttpClient(
        maximum_time_to_retry_on_429=maximum_time_to_retry_on_429,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=429, headers={"Retry-After": retry_after})
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com", headers=None)

    assert response.ok
    assert sleeps == expected_sleeps


def test_maximum_time_to_retry_on_429_rejects_negative() -> None:
    with pytest.raises(ValueError, match="maximum_time_to_retry_on_429"):
        RetryableAioHttpClient(
            maximum_time_to_retry_on_429=-1,
            use_data_streaming=False,
            access_token=None,
            access_token_expiry_date=None,
            refresh_token_func=None,
            tracer_request_func=None,
        )


# the regex Groundcover queries use to pull the wait out of the 429 warning
_GROUNDCOVER_RETRY_AFTER_REGEX = re.compile(r"Retry-After=(?P<ra>[0-9]+)s")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retry_after, expected_ra",
    [
        pytest.param("1108935", "1108935", id="seconds-over-maximum-not-retrying"),
        pytest.param("1", "1", id="seconds-within-maximum-sleeping"),
        pytest.param(_http_date_in(seconds=13 * 24 * 60 * 60), None, id="http-date-has-no-seconds-suffix"),
    ],
)
async def test_handle_429_log_keeps_retry_after_seconds_format(
    retry_after: str,
    expected_ra: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 429 warning keeps `Retry-After=<n>s` for a number of seconds, which Groundcover queries extract."""

    async def no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    caplog.set_level(logging.WARNING, logger=retryable_aiohttp_client.__name__)

    async with RetryableAioHttpClient(
        maximum_time_to_retry_on_429=60 * 60,
        throw_exception_on_error=False,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=429, headers={"Retry-After": retry_after})
            m.get("http://test.com", status=200, payload={"key": "value"})
            await client.get(url="http://test.com", headers=None)

    warnings = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Received 429")]
    assert len(warnings) == 1
    match = _GROUNDCOVER_RETRY_AFTER_REGEX.search(warnings[0])
    assert (match.group("ra") if match else None) == expected_ra


@pytest.mark.asyncio
async def test_chunked_transfer_encoding() -> None:
    async with RetryableAioHttpClient(
        use_data_streaming=True,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get(
                "http://test.com",
                status=200,
                body="4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n",
                headers={"Transfer-Encoding": "chunked"},
            )
            response = await client.get(url="http://test.com", headers=None)
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == "4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n"


async def test_no_exception_on_error() -> None:
    """Test merge_async call when throw_exception_on_error is false.

    Error responses have their body eagerly captured (the stream is already
    drained by the time get_text_async() is called), so the real error text
    must be returned even though use_data_streaming is True.
    """
    async with RetryableAioHttpClient(
        use_data_streaming=True,
        throw_exception_on_error=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get(
                "http://test.com",
                status=400,
                body="Error",
                headers={"Transfer-Encoding": "chunked"},
            )
            response = await client.get(url="http://test.com", headers=None)
            assert not response.ok
            assert response.status == 400
            assert await response.get_text_async() == "Error"


@pytest.mark.asyncio
async def test_put_method_success() -> None:
    """Test successful PUT request."""
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.put("http://test.com", status=200, payload={"key": "value"})
            response = await client.put(
                url="http://test.com",
                headers={"Content-Type": "application/json"},
                json={"data": "test"},
            )
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
async def test_patch_method_success() -> None:
    """Test successful PATCH request."""
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.patch("http://test.com", status=200, payload={"key": "updated"})
            response = await client.patch(
                url="http://test.com",
                headers={"Content-Type": "application/json"},
                json={"data": "update"},
            )
            assert response.ok
            assert response.status == 200
            assert await response.get_text_async() == '{"key": "updated"}'


@pytest.mark.asyncio
async def test_delete_method_success() -> None:
    """Test successful DELETE request."""
    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.delete("http://test.com", status=204)
            response = await client.delete(url="http://test.com", headers={})
            assert response.ok
            assert response.status == 204


@pytest.mark.asyncio
async def test_token_refresh_max_retries() -> None:
    """Test token refresh fails after maximum retries."""
    retry_attempts = 0

    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        nonlocal retry_attempts
        retry_attempts += 1
        return RefreshTokenResult(access_token=f"token_{retry_count}", expiry_date=None, abort_request=False)

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        retries=2,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            # Simulate multiple 401 responses
            m.get("http://test.com", status=401)
            m.get("http://test.com", status=401)
            m.get("http://test.com", status=401)

            with pytest.raises(Exception) as excinfo:
                await client.get(url="http://test.com", headers={"Authorization": "Bearer old_token"})

            assert "Unauthorized" in str(excinfo.value)
            assert retry_attempts == 3


@pytest.mark.asyncio
async def test_custom_session_creation() -> None:
    """Test custom session creation function."""
    session_created = False

    def custom_session_creator() -> ClientSession:
        nonlocal session_created
        session_created = True
        return ClientSession()

    async with RetryableAioHttpClient(
        fn_get_session=custom_session_creator,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com")

            assert session_created
            assert response.ok
            assert response.status == 200


@pytest.mark.asyncio
async def test_exclude_status_codes_from_retry() -> None:
    """Test excluding specific status codes from retry."""
    async with RetryableAioHttpClient(
        retries=3,
        exclude_status_codes_from_retry=[502],
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=502)
            response = await client.get(url="http://test.com")

            assert not response.ok
            assert response.status == 502


@pytest.mark.asyncio
async def test_compression_and_chunked_transfer() -> None:
    """Test request with compression and chunked transfer."""
    async with RetryableAioHttpClient(
        use_data_streaming=True,
        compress=True,
        send_data_as_chunked=True,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.post(
                "http://test.com",
                status=200,
                body="Compressed and chunked data",
                headers={"Transfer-Encoding": "chunked", "Content-Encoding": "gzip"},
            )
            response = await client.post(
                url="http://test.com",
                headers={"Content-Type": "application/json"},
                json={"large": "payload"},
            )

            assert response.ok
            assert response.status == 200


@pytest.mark.asyncio
async def test_timeout_handling() -> None:
    """Test timeout handling with custom timeout."""
    async with RetryableAioHttpClient(
        timeout_in_seconds=0.1,  # Very short timeout
        retries=1,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get(
                "http://test.com",
                status=200,
                callback=get_payload_function({"resourceType": "Patient", "id": "1"}, delay=1),
            )

            with pytest.raises(TimeoutError):
                await client.get(url="http://test.com")


@pytest.mark.asyncio
async def test_token_refresh_with_new_token_success() -> None:
    """
    Detailed test for token refresh scenario:
    1. First request returns 401
    2. Token refresh function is called
    3. Subsequent request succeeds with new token
    """
    # Track token refresh calls
    refresh_call_count = 0

    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        nonlocal refresh_call_count
        refresh_call_count += 1
        return RefreshTokenResult(
            access_token=f"new_token_{refresh_call_count}",
            expiry_date=None,
            abort_request=False,
        )

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        retries=2,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            # First request fails with 401
            m.get(
                "http://test.com",
                status=401,
                headers={"WWW-Authenticate": "Bearer realm='example'"},
            )

            # Successful request after token refresh
            m.get("http://test.com", status=200, payload={"key": "value"})

            # Perform the request
            response = await client.get(url="http://test.com", headers={"Authorization": "Bearer old_token"})

            # Assertions
            assert response.ok
            assert response.status == 200
            assert refresh_call_count == 1
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
async def test_token_refresh_multiple_consecutive_401() -> None:
    """
    Test token refresh with multiple consecutive 401 responses
    Ensures proper handling of repeated unauthorized errors
    """
    refresh_call_count = 0
    tokens_generated = []

    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        nonlocal refresh_call_count, tokens_generated
        refresh_call_count += 1
        new_token = f"new_token_{refresh_call_count}"
        tokens_generated.append(new_token)
        return RefreshTokenResult(access_token=new_token, expiry_date=expiry_date, abort_request=False)

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        retries=3,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            # First two requests fail with 401
            m.get("http://test.com", status=401)
            m.get("http://test.com", status=401)

            # Third request succeeds
            m.get("http://test.com", status=200, payload={"key": "success"})

            # Perform the request
            response = await client.get(url="http://test.com", headers={"Authorization": "Bearer initial_token"})

            # Assertions
            assert response.ok
            assert response.status == 200
            assert refresh_call_count == 2  # Should attempt refresh twice
            assert len(tokens_generated) == 2
            assert await response.get_text_async() == '{"key": "success"}'


@pytest.mark.asyncio
async def test_token_refresh_with_invalid_refresh_function() -> None:
    """
    Test scenario where token refresh function fails
    Ensures proper error handling when token refresh is impossible
    """

    # noinspection PyUnusedLocal
    async def failing_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        raise ValueError("Unauthorized: Token refresh failed")

    async with RetryableAioHttpClient(
        refresh_token_func=failing_refresh_token,
        retries=1,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            # First request fails with 401
            m.get(
                "http://test.com",
                status=401,
                headers={"WWW-Authenticate": "Bearer realm='example'"},
            )

            # Expect an exception due to failed token refresh
            with pytest.raises(Exception) as excinfo:
                await client.get(url="http://test.com", headers={"Authorization": "Bearer old_token"})

            # Verify the exception contains relevant information
            assert "Unauthorized" in str(excinfo.value)


@pytest.mark.asyncio
async def test_token_refresh_with_different_headers() -> None:
    """
    Test token refresh with different header configurations
    Ensures headers are correctly updated after token refresh
    """
    refresh_call_count = 0

    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        nonlocal refresh_call_count
        refresh_call_count += 1
        return RefreshTokenResult(
            access_token=f"new_token_{refresh_call_count}",
            expiry_date=None,
            abort_request=False,
        )

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        tracer_request_func=None,
        retries=2,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
    ) as client:
        with aioresponses() as m:
            # First request fails with 401
            m.get(
                "http://test.com",
                status=401,
                headers={"WWW-Authenticate": "Bearer realm='example'"},
            )

            # Successful request after token refresh
            m.get("http://test.com", status=200, payload={"key": "value"})

            # Perform the request with additional headers
            response = await client.get(
                url="http://test.com",
                headers={
                    "Authorization": "Bearer old_token",
                    "X-Custom-Header": "test",
                },
            )

            # Assertions
            assert response.ok
            assert response.status == 200
            assert refresh_call_count == 1
            assert await response.get_text_async() == '{"key": "value"}'


@pytest.mark.asyncio
async def test_get_sets_resource_type_span_attribute_when_provided(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_span = MagicMock()
    monkeypatch.setattr(
        retryable_aiohttp_client.TRACER,
        "start_as_current_span",
        MagicMock(side_effect=lambda *_args, **_kwargs: _FakeSpanContextManager(mock_span)),
    )

    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com/Patient?_id=1", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com/Patient?_id=1", headers=None, resource_type="Patient")
            assert response.ok

    mock_span.set_attribute.assert_any_call(FhirClientSdkOpenTelemetryAttributeNames.RESOURCE, "Patient")
    # DCON-6540: the span keeps a URL template without query values
    mock_span.set_attribute.assert_any_call(FhirClientSdkOpenTelemetryAttributeNames.URL, "http://test.com/Patient")


@pytest.mark.asyncio
async def test_get_does_not_set_resource_type_span_attribute_when_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_span = MagicMock()
    monkeypatch.setattr(
        retryable_aiohttp_client.TRACER,
        "start_as_current_span",
        MagicMock(side_effect=lambda *_args, **_kwargs: _FakeSpanContextManager(mock_span)),
    )

    async with RetryableAioHttpClient(
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=200, payload={"key": "value"})
            response = await client.get(url="http://test.com", headers=None)
            assert response.ok

    resource_calls = [
        call
        for call in mock_span.set_attribute.call_args_list
        if call.args and call.args[0] == FhirClientSdkOpenTelemetryAttributeNames.RESOURCE
    ]
    assert resource_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, expected_text",
    [
        ("invalid_token", "invalid_token"),
        # a 401 often has no body; the error text must stay non-empty
        ("", "Unauthorized"),
    ],
)
async def test_token_refresh_abort_keeps_response_headers_and_body(body: str, expected_text: str) -> None:
    """When the refresh function aborts on a 401, the server's headers (e.g. X-Request-ID) and body are kept."""
    request_id = "/8FF8FDBF04C44383D71A07CDACED9FD5+ref1_tOkq"

    # noinspection PyUnusedLocal
    async def abort_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        return RefreshTokenResult(access_token=None, expiry_date=None, abort_request=True)

    async with RetryableAioHttpClient(
        refresh_token_func=abort_refresh_token,
        retries=2,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=401, body=body, headers={"X-Request-ID": request_id})

            response = await client.get(url="http://test.com", headers=None)

            assert not response.ok
            assert response.status == 401
            assert response.response_headers.get("X-Request-ID") == request_id
            assert response.response_headers.get("x-request-id") == request_id
            assert await response.get_text_async() == expected_text


@pytest.mark.asyncio
async def test_token_refresh_retries_exhausted_keeps_response_headers() -> None:
    """When 401 retries are exhausted and errors are not raised, the server's headers are kept (status stays 500)."""
    request_id = "/8FF8FDBF04C44383D71A07CDACED9FD5+ref1_tOkq"

    # noinspection PyUnusedLocal
    async def mock_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        return RefreshTokenResult(access_token=f"token_{retry_count}", expiry_date=None, abort_request=False)

    async with RetryableAioHttpClient(
        refresh_token_func=mock_refresh_token,
        retries=1,
        throw_exception_on_error=False,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=401, headers={"X-Request-ID": request_id})
            m.get("http://test.com", status=401, headers={"X-Request-ID": request_id})

            response = await client.get(url="http://test.com", headers=None)

            assert not response.ok
            assert response.status == 500
            assert response.response_headers.get("X-Request-ID") == request_id


@pytest.mark.asyncio
async def test_token_refresh_raising_keeps_response_headers() -> None:
    """When the refresh function raises after a 401 and errors are not raised, the server's headers are kept."""
    request_id = "/8FF8FDBF04C44383D71A07CDACED9FD5+ref1_tOkq"

    # noinspection PyUnusedLocal
    async def failing_refresh_token(
        url: str | None,
        status_code: int | None,
        current_token: str | None,
        expiry_date: datetime | None,
        retry_count: int | None,
    ) -> RefreshTokenResult:
        raise ValueError("token service unavailable")

    async with RetryableAioHttpClient(
        refresh_token_func=failing_refresh_token,
        retries=2,
        throw_exception_on_error=False,
        use_data_streaming=False,
        access_token=None,
        access_token_expiry_date=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", status=401, headers={"X-Request-ID": request_id})

            response = await client.get(url="http://test.com", headers=None)

            assert not response.ok
            assert response.status == 500
            assert response.response_headers.get("X-Request-ID") == request_id
            assert await response.get_text_async() == "token service unavailable"


@pytest.mark.parametrize(
    "headers, expected",
    [
        (None, {}),
        ({}, {}),
        ({"X-Request-ID": "abc"}, {"X-Request-ID": "abc"}),
        (CIMultiDict([("X-Request-ID", "abc")]), {"X-Request-ID": "abc"}),
        (CIMultiDictProxy(CIMultiDict([("Set-Cookie", "a"), ("Set-Cookie", "b")])), {"Set-Cookie": "a,b"}),
    ],
)
def test_get_headers_as_dict(headers: Mapping[str, str] | None, expected: dict[str, str]) -> None:
    assert RetryableAioHttpClient.get_headers_as_dict(headers=headers) == expected


@pytest.mark.parametrize(
    "timeout_retries,error,expected_attempts",
    [
        (None, TimeoutError(), 3),
        (0, TimeoutError(), 1),
        (1, TimeoutError(), 2),
        (5, TimeoutError(), 3),
        (0, SocketTimeoutError(), 1),
        (0, ClientConnectionError(), 3),
    ],
    ids=[
        "timeouts-retried-like-other-errors-by-default",
        "no-timeout-retries",
        "one-timeout-retry",
        "timeout-retries-capped-by-retries",
        "aiohttp-read-timeout-counts-as-timeout",
        "non-timeout-errors-keep-all-retries",
    ],
)
@pytest.mark.asyncio
async def test_timeout_retries_limit_attempts_for_timeouts(
    timeout_retries: int | None, error: Exception, expected_attempts: int
) -> None:
    # Arrange
    async with RetryableAioHttpClient(
        retries=2,
        timeout_retries=timeout_retries,
        backoff_factor=0,
        use_data_streaming=False,
        throw_exception_on_error=False,
        access_token=None,
        access_token_expiry_date=None,
        refresh_token_func=None,
        tracer_request_func=None,
    ) as client:
        with aioresponses() as m:
            m.get("http://test.com", exception=error, repeat=True)

            # Act
            response = await client.get(url="http://test.com", headers=None)

            # Assert
            attempts = sum(len(calls) for calls in m.requests.values())
            assert attempts == expected_attempts
            assert not response.ok
            assert response.status == 500


def test_negative_timeout_retries_is_rejected() -> None:
    with pytest.raises(ValueError, match="timeout_retries"):
        RetryableAioHttpClient(
            timeout_retries=-1,
            use_data_streaming=False,
            access_token=None,
            access_token_expiry_date=None,
            refresh_token_func=None,
            tracer_request_func=None,
        )


@pytest.mark.parametrize(
    "read_timeout_in_seconds,expected_sock_read",
    [(None, 240), (30, 30)],
    ids=["session-timeout-kept-by-default", "read-timeout-applied-per-request"],
)
@pytest.mark.asyncio
async def test_read_timeout_is_sent_with_each_request(
    read_timeout_in_seconds: float | None, expected_sock_read: float
) -> None:
    # Arrange
    session = ClientSession(timeout=ClientTimeout(total=3600, sock_read=240))
    try:
        async with RetryableAioHttpClient(
            read_timeout_in_seconds=read_timeout_in_seconds,
            fn_get_session=lambda: session,
            caller_managed_session=True,
            use_data_streaming=False,
            access_token=None,
            access_token_expiry_date=None,
            refresh_token_func=None,
            tracer_request_func=None,
        ) as client:
            with aioresponses() as m:
                m.get("http://test.com", status=200, body="{}")

                # Act
                await client.get(url="http://test.com")

                # Assert
                call = next(iter(m.requests.values()))[0]
                timeout: ClientTimeout = call.kwargs.get("timeout") or session.timeout
                assert timeout.sock_read == expected_sock_read
                assert timeout.total == 3600
                assert session.timeout.sock_read == 240
    finally:
        await session.close()


@pytest.mark.parametrize(
    "stall,timeout_retries,expected_attempts",
    [
        ("before-headers", 0, 1),
        ("before-headers", None, 3),
        ("mid-body", 0, 1),
        ("mid-body", 1, 2),
        ("mid-body", None, 3),
    ],
    ids=[
        "stall-before-headers-not-retried",
        "stall-before-headers-retried-by-default",
        "body-stall-not-retried",
        "body-stall-retried-once",
        "body-stall-retried-by-default",
    ],
)
@pytest.mark.asyncio
async def test_read_timeout_ends_a_stalled_request_on_a_shared_session(
    stall: str, timeout_retries: int | None, expected_attempts: int
) -> None:
    # Arrange: the session is shared and keeps a long read timeout; only the client's is short
    attempts = 0

    async def stalling_handler(request: web.Request) -> web.StreamResponse:
        nonlocal attempts
        attempts += 1
        if stall == "before-headers":
            await asyncio.sleep(5)
        response = web.StreamResponse(status=200, headers={"Content-Length": "100"})
        await response.prepare(request)
        await response.write(b'{"resourceType": ')
        await asyncio.sleep(5)
        return response

    app = web.Application()
    app.router.add_get("/Patient", stalling_handler)
    server = TestServer(app)
    await server.start_server()
    session = ClientSession(timeout=ClientTimeout(total=3600, sock_read=240))
    try:
        async with RetryableAioHttpClient(
            retries=2,
            timeout_retries=timeout_retries,
            read_timeout_in_seconds=0.2,
            backoff_factor=0,
            fn_get_session=lambda: session,
            caller_managed_session=True,
            use_data_streaming=False,
            throw_exception_on_error=False,
            access_token=None,
            access_token_expiry_date=None,
            refresh_token_func=None,
            tracer_request_func=None,
        ) as client:
            # Act
            response = await client.get(url=str(server.make_url("/Patient")))

        # Assert
        assert attempts == expected_attempts
        assert not response.ok
        assert response.status == 500
    finally:
        await session.close()
        await server.close()


def test_non_positive_read_timeout_is_rejected() -> None:
    with pytest.raises(ValueError, match="read_timeout_in_seconds"):
        RetryableAioHttpClient(
            read_timeout_in_seconds=0,
            use_data_streaming=False,
            access_token=None,
            access_token_expiry_date=None,
            refresh_token_func=None,
            tracer_request_func=None,
        )
