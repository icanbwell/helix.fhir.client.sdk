import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, cast

import async_timeout
from aiohttp import ClientError, ClientResponse, ClientResponseError, ClientSession, ClientTimeout, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy, MultiMapping
from opentelemetry import trace

from helix_fhir_client_sdk.function_types import (
    RefreshTokenFunction,
    RefreshTokenResult,
    TraceRequestFunction,
)
from helix_fhir_client_sdk.open_telemetry.attribute_names import FhirClientSdkOpenTelemetryAttributeNames
from helix_fhir_client_sdk.open_telemetry.span_error_status import SpanErrorStatus
from helix_fhir_client_sdk.open_telemetry.span_names import FhirClientSdkOpenTelemetrySpanNames
from helix_fhir_client_sdk.utilities.header_redactor import HeaderRedactor
from helix_fhir_client_sdk.utilities.retryable_aiohttp_response import (
    RetryableAioHttpResponse,
)
from helix_fhir_client_sdk.utilities.retryable_aiohttp_url_result import (
    RetryableAioHttpUrlResult,
)
from helix_fhir_client_sdk.utilities.url_redactor import UrlRedactor

TRACER = trace.get_tracer(__name__)
logger = logging.getLogger(__name__)


class RetryableAioHttpClient:
    def __init__(
        self,
        *,
        retries: int = 3,
        timeout_retries: int | None = None,
        timeout_in_seconds: float | None = None,
        read_timeout_in_seconds: float | None = None,
        backoff_factor: float = 0.5,
        retry_status_codes: list[int] | None = None,
        refresh_token_func: RefreshTokenFunction | None,
        tracer_request_func: TraceRequestFunction | None,
        fn_get_session: Callable[[], ClientSession] | None = None,
        caller_managed_session: bool = False,
        exclude_status_codes_from_retry: list[int] | None = None,
        use_data_streaming: bool | None,
        byte_identical_json: bool = False,
        compress: bool | None = False,
        send_data_as_chunked: bool | None = None,
        throw_exception_on_error: bool = True,
        log_all_url_results: bool = False,
        access_token: str | None,
        access_token_expiry_date: datetime | None,
        maximum_time_to_retry_on_429: float | None = 60 * 60,
    ) -> None:
        """
        RetryableClient provides a way to make HTTP calls with automatic retry and automatic refreshing of access tokens.

        Session Lifecycle Management:
        - If caller_managed_session is False (default): The SDK manages the session lifecycle.
          The session will be automatically closed when exiting the context manager.
        - If caller_managed_session is True: The caller is responsible for managing the session lifecycle.
          The SDK will NOT close the session - the caller must close it themselves.

        :param retries: Number of retry attempts for failed requests
        :param timeout_retries: Number of retry attempts for a request that timed out, at most ``retries``.
                                None (default) retries timeouts like any other transient error. A request
                                that hangs once usually hangs again, so a lower value stops one stuck
                                request from holding the caller for ``retries + 1`` full read timeouts.
        :param timeout_in_seconds: Timeout for HTTP requests
        :param read_timeout_in_seconds: Socket read timeout (aiohttp ``sock_read``) for each request, applied
                                        per request so it holds whichever session is used, including one
                                        shared with other clients. None (default) keeps the session's timeout.
        :param backoff_factor: Factor for exponential backoff between retries
        :param retry_status_codes: HTTP status codes that trigger a retry
        :param refresh_token_func: Function to refresh authentication tokens
        :param tracer_request_func: Function to trace/log requests
        :param fn_get_session: Optional callable that returns a ClientSession. If None, a basic
                               ClientSession will be created internally.
        :param caller_managed_session: If True, the caller is responsible for closing the session.
                                       If False (default), the SDK will close the session on exit.
        :param exclude_status_codes_from_retry: Status codes to exclude from retry logic
        :param use_data_streaming: Whether to stream response data
        :param byte_identical_json: Parse response JSON with the standard library instead of orjson
        :param compress: Whether to compress request data
        :param send_data_as_chunked: Whether to use chunked transfer encoding
        :param throw_exception_on_error: Whether to raise exceptions on HTTP errors
        :param log_all_url_results: Whether to log all URL results
        :param access_token: Access token for authentication
        :param access_token_expiry_date: Expiry date of the access token
        :param maximum_time_to_retry_on_429: Longest wait in seconds this client accepts from a 429 response before
                                             retrying. A 429 whose wait (Retry-After) is longer fails right away,
                                             like a 429 with no retry left, instead of holding the caller for as
                                             long as the server asks (servers have sent waits of several days).
                                             None means no limit. Default is one hour.
        """
        self.retries: int = retries
        if timeout_retries is not None and timeout_retries < 0:
            raise ValueError(f"timeout_retries must be 0 or greater, got {timeout_retries}")
        self.timeout_retries: int | None = timeout_retries
        self.timeout_in_seconds: float | None = timeout_in_seconds
        if read_timeout_in_seconds is not None and read_timeout_in_seconds <= 0:
            raise ValueError(f"read_timeout_in_seconds must be greater than 0, got {read_timeout_in_seconds}")
        self.read_timeout_in_seconds: float | None = read_timeout_in_seconds
        self.backoff_factor: float = backoff_factor
        self.retry_status_codes: list[int] | None = (
            retry_status_codes if retry_status_codes is not None else [500, 502, 503, 504]
        )
        self.refresh_token_func_async: RefreshTokenFunction | None = refresh_token_func
        self.trace_function_async: TraceRequestFunction | None = tracer_request_func
        self._caller_managed_session: bool = caller_managed_session
        # If no session factory provided, use a default one that creates a basic ClientSession
        self.fn_get_session: Callable[[], ClientSession] = (
            fn_get_session if fn_get_session is not None else lambda: ClientSession()
        )
        self.exclude_status_codes_from_retry: list[int] | None = exclude_status_codes_from_retry
        self.use_data_streaming: bool | None = use_data_streaming
        self.byte_identical_json: bool = byte_identical_json
        self.send_data_as_chunked: bool | None = send_data_as_chunked
        self.compress: bool | None = compress
        self.session: ClientSession | None = None
        self._throw_exception_on_error: bool = throw_exception_on_error
        self.log_all_url_results: bool = log_all_url_results
        self.access_token: str | None = access_token
        self.access_token_expiry_date: datetime | None = access_token_expiry_date
        if maximum_time_to_retry_on_429 is not None and maximum_time_to_retry_on_429 < 0:
            raise ValueError(f"maximum_time_to_retry_on_429 must be 0 or greater, got {maximum_time_to_retry_on_429}")
        self.maximum_time_to_retry_on_429: float | None = maximum_time_to_retry_on_429

    async def __aenter__(self) -> "RetryableAioHttpClient":
        self.session = self.fn_get_session()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: type[BaseException] | None | None,
    ) -> None:
        # Only close the session if SDK created it (fn_get_session was not provided)
        # If the caller provided fn_get_session, they are responsible for closing the session
        if not self._caller_managed_session and self.session is not None:
            await self.session.close()

    @staticmethod
    async def get_safe_response_text_async(*, response: ClientResponse | None) -> str:
        """
        This method is responsible for getting the response text from the response object.

        :param response: The response object from the FHIR server.
        """
        try:
            return await response.text() if (response and response.status != 504) else ""
        except TimeoutError:
            # a body that stops arriving is a timed-out request: let the caller retry it
            raise
        except Exception as e:
            return str(e)

    @staticmethod
    def _with_sock_read(*, timeout: ClientTimeout, sock_read: float) -> ClientTimeout:
        """
        Returns the session's timeout with only the socket read timeout replaced, because a
        per-request timeout replaces the session's timeout as a whole in aiohttp.
        """
        return ClientTimeout(
            total=timeout.total,
            connect=timeout.connect,
            sock_read=sock_read,
            sock_connect=timeout.sock_connect,
            ceil_threshold=timeout.ceil_threshold,
        )

    @staticmethod
    def get_headers_as_dict(*, headers: Mapping[str, str] | None) -> dict[str, str]:
        """
        Converts response headers into a plain dict, joining repeated header values with a comma.

        :param headers: the headers (a multidict such as ClientResponseError.headers, or a plain mapping)
        :return: dict of header name to comma-joined values (empty dict if there are no headers)
        """
        if not headers:
            return {}
        if isinstance(headers, MultiMapping):
            return {k: ",".join(headers.getall(k)) for k in headers.keys()}
        # plain mapping: join any repeated keys defensively
        result: dict[str, str] = {}
        for k, v in headers.items():
            result[k] = f"{result[k]},{v}" if k in result else str(v)
        return result

    @staticmethod
    def _redact_request_info(request_info: RequestInfo) -> RequestInfo:
        """
        Returns a copy of the request info in which the values of the credential headers are redacted
        (see HeaderRedactor). The repr of ClientResponseError shows its request info, headers included.

        :param request_info: the request info of a response
        :return: the redacted copy
        """
        redacted_headers: CIMultiDict[str] = CIMultiDict(
            (name, HeaderRedactor.REDACTED if HeaderRedactor.is_credential_header(name=name) else value)
            for name, value in request_info.headers.items()
        )
        return RequestInfo(
            url=request_info.url,
            method=request_info.method,
            headers=CIMultiDictProxy(redacted_headers),
            real_url=request_info.real_url,
        )

    async def fetch(
        self,
        *,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None,
        resource_type: str | None = None,
        **kwargs: Any,
    ) -> RetryableAioHttpResponse:
        retry_attempts: int = -1
        timeout_attempts: int = 0
        # set when a 429 asks for a longer wait than maximum_time_to_retry_on_429: stop retrying
        retry_after_exceeds_maximum: bool = False
        results_by_url: list[RetryableAioHttpUrlResult] = []
        access_token: str | None = self.access_token
        expiry_date: datetime | None = self.access_token_expiry_date

        # run with retry
        while retry_attempts < self.retries:
            retry_attempts += 1
            # headers of this attempt's response, kept on the error paths below (e.g. X-Request-ID)
            response_headers: dict[str, str] = {}
            try:
                if headers:
                    kwargs["headers"] = headers
                # if there is no data, then remove from kwargs so as not to confuse aiohttp
                if "data" in kwargs and kwargs["data"] is None:
                    del kwargs["data"]
                # compression and chunked can only be enabled if there is content sent
                if "data" in kwargs and kwargs["data"] is not None:
                    if self.send_data_as_chunked:
                        kwargs["chunked"] = self.send_data_as_chunked
                    if self.compress:
                        kwargs["compress"] = self.compress
                assert self.session is not None
                if self.read_timeout_in_seconds is not None and "timeout" not in kwargs:
                    kwargs["timeout"] = self._with_sock_read(
                        timeout=self.session.timeout, sock_read=self.read_timeout_in_seconds
                    )
                # aiohttp puts the full URL, with its query values, in its exception messages,
                # so the span records only the type of an exception (see SpanErrorStatus)
                with (
                    TRACER.start_as_current_span(
                        FhirClientSdkOpenTelemetrySpanNames.HTTP_GET,
                        record_exception=False,
                        set_status_on_exception=False,
                    ) as span,
                    SpanErrorStatus.on_exception(span=span),
                ):
                    # a URL template and the host only: the path and the query of the URL can
                    # carry patient identifiers and tokens
                    span.set_attribute(
                        FhirClientSdkOpenTelemetryAttributeNames.URL,
                        UrlRedactor.get_url_template(url=url),
                    )
                    server_address: str | None = UrlRedactor.get_host(url=url)
                    if server_address:
                        span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.SERVER_ADDRESS, server_address)
                    span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.ATTEMPT, retry_attempts + 1)
                    if resource_type:
                        span.set_attribute(
                            FhirClientSdkOpenTelemetryAttributeNames.RESOURCE,
                            resource_type,
                        )
                    async with async_timeout.timeout(self.timeout_in_seconds):
                        start_time: float = time.time()
                        response: ClientResponse = await self.session.request(
                            method,
                            url,
                            **kwargs,
                        )
                        span.set_attribute(
                            FhirClientSdkOpenTelemetryAttributeNames.HTTP_RESPONSE_STATUS_CODE, response.status
                        )
                        # Append the result to the list of results
                        if self.log_all_url_results:
                            results_by_url.append(
                                RetryableAioHttpUrlResult(
                                    ok=response.ok,
                                    url=url,
                                    status_code=response.status,
                                    retry_count=retry_attempts,
                                    start_time=start_time,
                                    end_time=time.time(),
                                )
                            )
                        response_headers = {k: ",".join(response.headers.getall(k)) for k in response.headers.keys()}
                        response_headers_multi_mapping: MultiMapping[str] = cast(MultiMapping[str], response.headers)

                        if self.trace_function_async:
                            request_headers: dict[str, str] = {
                                k: ",".join(response.request_info.headers.getall(k))
                                for k in response.request_info.headers.keys()
                            }
                            await self.trace_function_async(
                                ok=response.ok,
                                url=url,
                                status_code=response.status,
                                access_token=access_token,
                                expiry_date=expiry_date,
                                retry_count=retry_attempts,
                                start_time=start_time,
                                end_time=time.time(),
                                request_headers=request_headers,
                                response_headers=response_headers,
                            )

                        if response.ok:
                            # If the response is successful, return the response
                            return RetryableAioHttpResponse(
                                ok=response.ok,
                                status=response.status,
                                response_headers=response_headers,
                                response_text=(
                                    await self.get_safe_response_text_async(response=response)
                                    if not self.use_data_streaming
                                    else ""
                                ),
                                content=response.content,
                                use_data_streaming=self.use_data_streaming,
                                byte_identical_json=self.byte_identical_json,
                                results_by_url=results_by_url,
                                access_token=access_token,
                                access_token_expiry_date=expiry_date,
                                retry_count=retry_attempts,
                            )
                        elif (
                            self.exclude_status_codes_from_retry
                            and response.status in self.exclude_status_codes_from_retry
                        ):
                            return RetryableAioHttpResponse(
                                ok=response.ok,
                                status=response.status,
                                response_headers=response_headers,
                                response_text=await self.get_safe_response_text_async(response=response),
                                content=response.content,
                                use_data_streaming=self.use_data_streaming,
                                byte_identical_json=self.byte_identical_json,
                                results_by_url=results_by_url,
                                access_token=access_token,
                                access_token_expiry_date=expiry_date,
                                retry_count=retry_attempts,
                            )
                        elif response.status == 400:
                            return RetryableAioHttpResponse(
                                ok=response.ok,
                                status=response.status,
                                response_headers=response_headers,
                                response_text=await self.get_safe_response_text_async(response=response),
                                content=response.content,
                                use_data_streaming=self.use_data_streaming,
                                byte_identical_json=self.byte_identical_json,
                                results_by_url=results_by_url,
                                access_token=access_token,
                                access_token_expiry_date=expiry_date,
                                retry_count=retry_attempts,
                            )
                        elif response.status in [403, 404]:
                            return RetryableAioHttpResponse(
                                ok=response.ok,
                                status=response.status,
                                response_headers=response_headers,
                                response_text=await self.get_safe_response_text_async(response=response),
                                content=response.content,
                                use_data_streaming=self.use_data_streaming,
                                byte_identical_json=self.byte_identical_json,
                                results_by_url=results_by_url,
                                access_token=access_token,
                                access_token_expiry_date=expiry_date,
                                retry_count=retry_attempts,
                            )
                        elif response.status == 429:
                            wait_seconds: float = self._get_429_wait_seconds(response=response, full_url=url)
                            retry_after_exceeds_maximum = (
                                self.maximum_time_to_retry_on_429 is not None
                                and wait_seconds > self.maximum_time_to_retry_on_429
                            )
                            retry_after_text: str = str(response.headers.get("Retry-After", ""))
                            # keep "Retry-After=<n>s" for numeric values: Groundcover queries extract it
                            retry_after_log: str = (
                                f"{retry_after_text}s" if retry_after_text.isnumeric() else retry_after_text
                            )
                            if retry_after_exceeds_maximum:
                                logger.warning(
                                    f"Received 429 (Too Many Requests) for {UrlRedactor.get_host(url=url) or 'an unknown host'}."
                                    f" Retry-After={retry_after_log}: wait of {wait_seconds:.1f}s is longer than"
                                    f" maximum_time_to_retry_on_429={self.maximum_time_to_retry_on_429}s. Not retrying."
                                )
                            if retry_attempts >= self.retries or retry_after_exceeds_maximum:
                                # no retry is left (or the wait is too long), so do not wait for Retry-After;
                                # the exhausted-retry handling below keeps the server's headers (e.g. X-Request-ID)
                                raise ClientResponseError(
                                    status=response.status,
                                    message="Too Many Requests",
                                    headers=response_headers_multi_mapping,
                                    history=response.history,
                                    request_info=self._redact_request_info(response.request_info),
                                )
                            if wait_seconds > 0:
                                logger.warning(
                                    f"Received 429 (Too Many Requests) for {UrlRedactor.get_host(url=url) or 'an unknown host'}."
                                    f" Retry-After={retry_after_log}. Sleeping for {wait_seconds:.1f}s."
                                )
                                await asyncio.sleep(wait_seconds)
                        elif response.status == 401 and self.refresh_token_func_async:
                            # Call the token refresh function if status code is 401
                            refresh_token_result: RefreshTokenResult = await self.refresh_token_func_async(
                                current_token=access_token,
                                expiry_date=expiry_date,
                                url=url,
                                status_code=response.status,
                                retry_count=retry_attempts,
                            )
                            if refresh_token_result.abort_request or refresh_token_result.access_token is None:
                                # keep the server's headers (e.g. X-Request-ID) and body so callers can
                                # correlate the failure with the source server's logs; a 401 often has no
                                # body, so fall back to "Unauthorized" to keep the error text non-empty
                                return RetryableAioHttpResponse(
                                    ok=False,
                                    status=401,
                                    response_headers=response_headers,
                                    response_text=(
                                        await self.get_safe_response_text_async(response=response) or "Unauthorized"
                                    ),
                                    content=response.content,
                                    use_data_streaming=self.use_data_streaming,
                                    byte_identical_json=self.byte_identical_json,
                                    results_by_url=results_by_url,
                                    access_token=access_token,
                                    access_token_expiry_date=expiry_date,
                                    retry_count=retry_attempts,
                                )
                            else:  # we got a valid token
                                access_token = refresh_token_result.access_token
                                expiry_date = refresh_token_result.expiry_date
                                if not headers:
                                    headers = {}
                                headers["Authorization"] = f"Bearer {access_token}"
                                if retry_attempts >= self.retries:
                                    raise ClientResponseError(
                                        status=response.status,
                                        message="Unauthorized",
                                        headers=response_headers_multi_mapping,
                                        history=response.history,
                                        request_info=self._redact_request_info(response.request_info),
                                    )
                                await asyncio.sleep(self.backoff_factor * (2 ** (retry_attempts - 1)))
                        elif self.retry_status_codes and response.status in self.retry_status_codes:
                            raise ClientResponseError(
                                status=response.status,
                                message="Retryable status code received",
                                headers=response_headers_multi_mapping,
                                history=response.history,
                                request_info=self._redact_request_info(response.request_info),
                            )
                        else:
                            if self._throw_exception_on_error:
                                raise ClientResponseError(
                                    status=response.status,
                                    message="Non-retryable status code received",
                                    headers=response_headers_multi_mapping,
                                    history=response.history,
                                    request_info=self._redact_request_info(response.request_info),
                                )
                            else:
                                return RetryableAioHttpResponse(
                                    ok=response.ok,
                                    status=response.status,
                                    response_headers=response_headers,
                                    response_text=await self.get_safe_response_text_async(response=response),
                                    content=response.content,
                                    use_data_streaming=self.use_data_streaming,
                                    byte_identical_json=self.byte_identical_json,
                                    results_by_url=results_by_url,
                                    access_token=access_token,
                                    access_token_expiry_date=expiry_date,
                                    retry_count=retry_attempts,
                                )
            except (TimeoutError, ClientError, ClientResponseError) as e:
                # aiohttp's read and connect timeouts subclass TimeoutError
                if isinstance(e, TimeoutError):
                    timeout_attempts += 1
                if (
                    retry_attempts >= self.retries
                    or retry_after_exceeds_maximum
                    or (self.timeout_retries is not None and timeout_attempts > self.timeout_retries)
                ):
                    if self._throw_exception_on_error:
                        if isinstance(e, ClientResponseError):
                            # aiohttp also raises these errors itself, with the request headers in their
                            # request info: TooManyRedirects, ClientHttpProxyError, and any error status
                            # when the session uses raise_for_status
                            e.request_info = self._redact_request_info(e.request_info)
                            e.args = tuple(
                                self._redact_request_info(arg) if isinstance(arg, RequestInfo) else arg
                                for arg in e.args
                            )
                        raise
                    else:
                        # keep the server's headers (e.g. X-Request-ID) when the error came from an HTTP response
                        return RetryableAioHttpResponse(
                            ok=False,
                            status=500,
                            response_headers=(
                                self.get_headers_as_dict(headers=e.headers)
                                if isinstance(e, ClientResponseError) and e.headers
                                else response_headers
                            ),
                            response_text=str(e),
                            content=None,
                            use_data_streaming=self.use_data_streaming,
                            byte_identical_json=self.byte_identical_json,
                            results_by_url=results_by_url,
                            access_token=access_token,
                            access_token_expiry_date=expiry_date,
                            retry_count=retry_attempts,
                        )
                await asyncio.sleep(self.backoff_factor * (2 ** (retry_attempts - 1)))
            except Exception as e:
                if self._throw_exception_on_error:
                    raise
                else:
                    # keep the headers when the error came after a response (e.g. the refresh or trace function raised)
                    return RetryableAioHttpResponse(
                        ok=False,
                        status=500,
                        response_headers=response_headers,
                        response_text=str(e),
                        content=None,
                        use_data_streaming=self.use_data_streaming,
                        byte_identical_json=self.byte_identical_json,
                        results_by_url=results_by_url,
                        access_token=access_token,
                        access_token_expiry_date=expiry_date,
                        retry_count=retry_attempts,
                    )

        # Raise an exception if all retries fail
        raise Exception("All retries failed")

    async def get(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        resource_type: str | None = None,
        **kwargs: Any,
    ) -> RetryableAioHttpResponse:
        return await self.fetch(url=url, method="GET", headers=headers, resource_type=resource_type, **kwargs)

    async def post(
        self,
        *,
        url: str,
        headers: dict[str, str] | None,
        data: str | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> RetryableAioHttpResponse:
        if data is not None:
            kwargs["data"] = data
        elif json is not None:
            kwargs["json"] = json
        return await self.fetch(url=url, method="POST", headers=headers, **kwargs)

    async def patch(
        self,
        *,
        url: str,
        headers: dict[str, str] | None,
        data: str | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> RetryableAioHttpResponse:
        if data is not None:
            kwargs["data"] = data
        elif json is not None:
            kwargs["json"] = json
        return await self.fetch(url=url, method="PATCH", headers=headers, **kwargs)

    async def put(
        self,
        *,
        url: str,
        headers: dict[str, str] | None,
        data: str | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> RetryableAioHttpResponse:
        if data is not None:
            kwargs["data"] = data
        elif json is not None:
            kwargs["json"] = json
        return await self.fetch(url=url, method="PUT", headers=headers, **kwargs)

    async def delete(self, *, headers: dict[str, str] | None, url: str, **kwargs: Any) -> RetryableAioHttpResponse:
        return await self.fetch(url=url, headers=headers, method="DELETE", **kwargs)

    @staticmethod
    def _get_429_wait_seconds(*, response: ClientResponse, full_url: str) -> float:
        """
        Returns how many seconds a 429 response asks the client to wait before retrying.

        Reads the Retry-After header, either a number of seconds or an HTTP date
        (https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Retry-After). A date already in the past
        gives 0. A missing or unparseable header gives 60 seconds.
        """
        # log only the host: the path and the query of the URL can carry patient identifiers and tokens
        host: str = UrlRedactor.get_host(url=full_url) or "an unknown host"
        retry_after_text: str = str(response.headers.get("Retry-After", ""))
        if not retry_after_text:
            logger.warning(f"Received 429 (Too Many Requests) for {host}. No Retry-After header. Using 60s.")
            return 60.0
        # noinspection PyBroadException
        try:
            if retry_after_text.isnumeric():  # it is a number of seconds
                return float(int(retry_after_text))
            wait_till: datetime = datetime.strptime(retry_after_text, "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=UTC)
            time_diff: float = (wait_till - datetime.now(UTC)).total_seconds()
            if time_diff <= 0:
                logger.warning(
                    f"Received 429 (Too Many Requests) for {host}."
                    f" Retry-After={retry_after_text} is already in the past. Not waiting."
                )
                return 0.0
            return time_diff
        except Exception as e:
            logger.warning(
                f"Received 429 (Too Many Requests) for {host}."
                f" Failed to parse Retry-After header ({retry_after_text!r}): {e}. Using 60s."
            )
            return 60.0
