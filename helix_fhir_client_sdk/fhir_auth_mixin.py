from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import TYPE_CHECKING, Any, cast

from furl import furl
from opentelemetry import trace

from helix_fhir_client_sdk.function_types import (
    RefreshTokenFunction,
    RefreshTokenResult,
)
from helix_fhir_client_sdk.open_telemetry.span_names import FhirClientSdkOpenTelemetrySpanNames
from helix_fhir_client_sdk.responses.fhir_client_protocol import FhirClientProtocol
from helix_fhir_client_sdk.structures.get_access_token_result import (
    GetAccessTokenResult,
)
from helix_fhir_client_sdk.utilities.retryable_aiohttp_client import (
    RetryableAioHttpClient,
)
from helix_fhir_client_sdk.utilities.retryable_aiohttp_response import (
    RetryableAioHttpResponse,
)
from helix_fhir_client_sdk.well_known_configuration import (
    WellKnownConfigurationCacheEntry,
)

if TYPE_CHECKING:
    from helix_fhir_client_sdk.fhir_client import FhirClient


TRACER = trace.get_tracer(__name__)


class FhirAuthMixin(FhirClientProtocol):
    _time_to_live_in_secs_for_cache: int = 10 * 60

    # caches result from calls to well known configuration
    #   key is host name of fhir server, value is  auth_server_url
    _well_known_configuration_cache: dict[str, WellKnownConfigurationCacheEntry] = {}

    # used to lock access to above cache
    _well_known_configuration_cache_lock: Lock = Lock()

    def __init__(self) -> None:
        self._auth_server_url: str | None = None
        self._auth_wellknown_url: str | None = None
        self._auth_scopes: list[str] | None = None
        self._login_token: str | None = None
        self._client_id: str | None = None
        self._access_token: str | None = None
        self._access_token_expiry_date: datetime | None = None

    def auth_server_url(self, auth_server_url: str | None) -> FhirClient:
        """
        auth server url


        :param auth_server_url: server url to call to get the authentication token
        """
        self._auth_server_url = auth_server_url
        return cast("FhirClient", self)

    def auth_wellknown_url(self, auth_wellknown_url: str) -> FhirClient:
        """
        Specify the well known configuration url to get the auth server url

        :param auth_wellknown_url: well known configuration url
        """
        self._auth_wellknown_url = auth_wellknown_url
        return cast("FhirClient", self)

    def auth_scopes(self, auth_scopes: list[str]) -> FhirClient:
        """
        auth scopes


        :param auth_scopes: list of scopes to request permission for e.g., system/AllergyIntolerance.read
        """
        assert isinstance(auth_scopes, list), f"{type(auth_scopes)} is not a list"
        self._auth_scopes = auth_scopes
        return cast("FhirClient", self)

    def login_token(self, login_token: str) -> FhirClient:
        """
        login token


        :param login_token: login token to use
        """
        self._login_token = login_token
        return cast("FhirClient", self)

    async def get_auth_url_async(self) -> str | None:
        """
        Gets the auth server url


        :return: auth server url
        """
        if not self._auth_server_url:
            auth_url = os.environ.get("FHIR_AUTH_SERVER_URL")
            if auth_url:
                self.auth_server_url(auth_url)
            else:
                auth_server_url = await self._get_auth_server_url_from_well_known_configuration_async()
                self.auth_server_url(auth_server_url)

        return self._auth_server_url

    async def get_access_token_async(self) -> GetAccessTokenResult:
        """
        Gets current access token


        :return: access token if any
        """
        if self._access_token:
            return GetAccessTokenResult(
                access_token=self._access_token,
                expiry_date=self._access_token_expiry_date,
            )
        with TRACER.start_as_current_span(FhirClientSdkOpenTelemetrySpanNames.GET_ACCESS_TOKEN):
            refresh_token_result: RefreshTokenResult = await self._refresh_token_function(
                url=None, status_code=0, current_token=None, expiry_date=None, retry_count=0
            )
            assert isinstance(refresh_token_result, RefreshTokenResult)

            self.set_access_token(refresh_token_result.access_token)
            self.set_access_token_expiry_date(refresh_token_result.expiry_date)
            return GetAccessTokenResult(access_token=self._access_token, expiry_date=self._access_token_expiry_date)

    def authenticate_async_wrapper(self) -> RefreshTokenFunction:
        """
        Returns a function that authenticates with auth server


        :return: refresh token function
        """

        # noinspection PyUnusedLocal
        async def refresh_token(
            url: str | None,
            status_code: int | None,
            current_token: str | None,
            expiry_date: datetime | None,
            retry_count: int | None,
        ) -> RefreshTokenResult:
            """
            This function creates the session and then calls authenticate_async()

            :return: access token
            """

            return await self.authenticate_async()

        return refresh_token

    async def _get_auth_server_url_from_well_known_configuration_async(
        self,
    ) -> str | None:
        """
        Finds the auth server url via the well known configuration if it exists


        :return: auth server url or None
        """
        async with RetryableAioHttpClient(
            fn_get_session=self._fn_create_http_session or self.create_http_session,
            caller_managed_session=self._fn_create_http_session is not None,
            exclude_status_codes_from_retry=[404],
            throw_exception_on_error=False,
            use_data_streaming=False,
            compress=False,
            log_all_url_results=self._log_all_response_urls,
            access_token=self._access_token,
            access_token_expiry_date=self._access_token_expiry_date,
            refresh_token_func=self._refresh_token_function,
            tracer_request_func=self._trace_request_function,
            maximum_time_to_retry_on_429=self._maximum_time_to_retry_on_429,
        ) as client:
            if self._auth_wellknown_url:
                host_name: str = furl(self._auth_wellknown_url).host
                if host_name in self._well_known_configuration_cache:
                    entry: WellKnownConfigurationCacheEntry | None = self._well_known_configuration_cache.get(host_name)
                    if entry and (
                        (datetime.now(UTC) - entry.last_updated_utc).seconds < self._time_to_live_in_secs_for_cache
                    ):
                        cached_endpoint: str | None = entry.auth_url
                        if self._logger:
                            self._logger.debug(f"Returning auth_url from cache for {host_name}: {cached_endpoint}")
                        return cached_endpoint
                try:
                    response: RetryableAioHttpResponse = await client.get(url=self._auth_wellknown_url)
                    text_ = await response.get_text_async()
                    if response and response.status == 200 and text_:
                        content: dict[str, Any] = json.loads(text_)
                        token_endpoint: str | None = str(content["token_endpoint"])
                        with self._well_known_configuration_cache_lock:
                            self._well_known_configuration_cache[host_name] = WellKnownConfigurationCacheEntry(
                                auth_url=token_endpoint,
                                last_updated_utc=datetime.now(UTC),
                            )
                        if self._logger:
                            self._logger.info(f"Returning auth_url without cache for {host_name}: {token_endpoint}")
                        return token_endpoint
                    else:
                        with self._well_known_configuration_cache_lock:
                            self._well_known_configuration_cache[host_name] = WellKnownConfigurationCacheEntry(
                                auth_url=None,
                                last_updated_utc=datetime.now(UTC),
                            )
                        return None
                except Exception as e:
                    raise Exception(f"Error getting well known configuration from {self._auth_wellknown_url}") from e
            else:
                full_uri: furl = furl(furl(self._url).origin)
                host_name = full_uri.tostr()
                if host_name in self._well_known_configuration_cache:
                    entry = self._well_known_configuration_cache.get(host_name)
                    if entry and (
                        (datetime.now(UTC) - entry.last_updated_utc).seconds < self._time_to_live_in_secs_for_cache
                    ):
                        cached_endpoint = entry.auth_url
                        # self._internal_logger.info(
                        #     f"Returning auth_url from cache for {host_name}: {cached_endpoint}"
                        # )
                        return cached_endpoint
                full_uri /= ".well-known/smart-configuration"
                self._internal_logger.info(f"Calling {full_uri.tostr()}")
                try:
                    response = await client.get(url=full_uri.tostr())
                    text_ = await response.get_text_async()
                    if response and response.status == 200 and text_:
                        content = json.loads(text_)
                        token_endpoint = str(content["token_endpoint"])
                        with self._well_known_configuration_cache_lock:
                            self._well_known_configuration_cache[host_name] = WellKnownConfigurationCacheEntry(
                                auth_url=token_endpoint,
                                last_updated_utc=datetime.now(UTC),
                            )
                        return token_endpoint
                    else:
                        with self._well_known_configuration_cache_lock:
                            self._well_known_configuration_cache[host_name] = WellKnownConfigurationCacheEntry(
                                auth_url=None, last_updated_utc=datetime.now(UTC)
                            )
                        return None
                except Exception as e:
                    raise Exception(f"Error getting well known configuration from {full_uri.tostr()}") from e

    async def authenticate_async(
        self,
    ) -> RefreshTokenResult:
        auth_server_url: str | None = await self.get_auth_url_async()
        if not auth_server_url or not self._login_token:
            return RefreshTokenResult(access_token=None, expiry_date=None, abort_request=False)
        assert auth_server_url, "No auth server url was set"
        assert self._login_token, "No login token was set"
        payload: str = (
            "grant_type=client_credentials&scope=" + "%20".join(self._auth_scopes)
            if self._auth_scopes
            else "grant_type=client_credentials"
        )
        # noinspection SpellCheckingInspection
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Authorization": "Basic " + self._login_token,
            "Content-Type": "application/x-www-form-urlencoded",
        }

        async with RetryableAioHttpClient(
            fn_get_session=self._fn_create_http_session or self.create_http_session,
            caller_managed_session=self._fn_create_http_session is not None,
            use_data_streaming=False,
            compress=False,
            exclude_status_codes_from_retry=None,
            log_all_url_results=self._log_all_response_urls,
            access_token=self._access_token,
            access_token_expiry_date=self._access_token_expiry_date,
            refresh_token_func=self._refresh_token_function,
            tracer_request_func=self._trace_request_function,
            maximum_time_to_retry_on_429=self._maximum_time_to_retry_on_429,
        ) as client:
            response: RetryableAioHttpResponse = await client.post(url=auth_server_url, headers=headers, data=payload)
            # token = response.text.encode('utf8')
            token_text: str = await response.get_text_async()
            if not token_text:
                self._internal_logger.error(f"No token found in {token_text}")
                raise Exception(f"No access token found in {token_text}")

            token_json: dict[str, Any] = json.loads(token_text)

            if "access_token" not in token_json:
                self._internal_logger.error(f"No token found in {token_json}")
                raise Exception(f"No access token found in {token_json}")

            # Response to client credentials
            # {
            #   "access_token":"eyJz93a...k4laUWw",
            #   "token_type":"Bearer",
            #   "expires_in":86400
            # }
            access_token: str = token_json["access_token"]
            self.set_access_token(access_token)
            # The number of seconds until the token expires (e.g., 3600 seconds = 1 hour).
            expiry_time_in_seconds: int | None = token_json.get("expires_in")

            expiry_date: datetime | None = (
                (datetime.now(UTC) + timedelta(seconds=expiry_time_in_seconds)) if expiry_time_in_seconds else None
            )

            self.set_access_token_expiry_date(expiry_date)
            return RefreshTokenResult(access_token=access_token, expiry_date=expiry_date, abort_request=False)

    @staticmethod
    def _create_login_token(client_id: str, client_secret: str) -> str:
        """
        Creates a login token given client_id and client_secret


        :return: login token
        """
        token: str = base64.b64encode(f"{client_id}:{client_secret}".encode("ascii")).decode("ascii")
        return token

    def client_credentials(self, client_id: str, client_secret: str) -> FhirClient:
        """
        Sets client credentials to use when calling the FHIR server


        :param client_id: client_id
        :param client_secret: client_secret
        :return: self
        """
        self._client_id = client_id
        self._login_token = self._create_login_token(client_id=client_id, client_secret=client_secret)
        if self._logger:
            self._logger.info(f"Generated login token for client_id={client_id}")
        return cast("FhirClient", self)
