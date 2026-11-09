from furl import furl
from opentelemetry import trace

from helix_fhir_client_sdk.open_telemetry.attribute_names import FhirClientSdkOpenTelemetryAttributeNames
from helix_fhir_client_sdk.open_telemetry.span_error_status import SpanErrorStatus
from helix_fhir_client_sdk.open_telemetry.span_names import FhirClientSdkOpenTelemetrySpanNames
from helix_fhir_client_sdk.responses.fhir_client_protocol import FhirClientProtocol
from helix_fhir_client_sdk.responses.fhir_delete_response import FhirDeleteResponse
from helix_fhir_client_sdk.structures.get_access_token_result import (
    GetAccessTokenResult,
)
from helix_fhir_client_sdk.utilities.async_runner import AsyncRunner
from helix_fhir_client_sdk.utilities.fast_json import loads
from helix_fhir_client_sdk.utilities.retryable_aiohttp_client import (
    RetryableAioHttpClient,
)
from helix_fhir_client_sdk.utilities.retryable_aiohttp_response import (
    RetryableAioHttpResponse,
)

TRACER = trace.get_tracer(__name__)


class FhirDeleteMixin(FhirClientProtocol):
    async def delete_async(self) -> FhirDeleteResponse:
        """
        Delete the resources

        """
        id_list = self._id
        if isinstance(id_list, list):
            id_list = ",".join(id_list)
        if not id_list:
            raise ValueError("delete requires the ID of FHIR object to delete")
        if not self._resource:
            raise ValueError("delete requires a FHIR resource type")

        with TRACER.start_as_current_span(
            FhirClientSdkOpenTelemetrySpanNames.DELETE, record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.URL, self._url or "")
            span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.RESOURCE, self._resource or "")
            try:
                full_uri: furl = furl(self._url)
                full_uri /= self._resource
                full_uri /= id_list
                # setup retry
                # set up headers
                headers: dict[str, str] = {}
                headers.update(self._additional_request_headers)
                self._internal_logger.debug(f"Request headers: {headers}")

                access_token_result: GetAccessTokenResult = await self.get_access_token_async()
                access_token: str | None = access_token_result.access_token
                # set access token in request if present
                if access_token:
                    headers["Authorization"] = f"Bearer {access_token}"

                async with RetryableAioHttpClient(
                    fn_get_session=self._fn_create_http_session or self.create_http_session,
                    caller_managed_session=self._fn_create_http_session is not None,
                    refresh_token_func=self._refresh_token_function,
                    retries=self._retry_count,
                    maximum_time_to_retry_on_429=self._maximum_time_to_retry_on_429,
                    exclude_status_codes_from_retry=self._exclude_status_codes_from_retry,
                    use_data_streaming=self._use_data_streaming,
                    byte_identical_json=self._byte_identical_json,
                    compress=False,
                    throw_exception_on_error=self._throw_exception_on_error,
                    log_all_url_results=self._log_all_response_urls,
                    access_token=self._access_token,
                    access_token_expiry_date=self._access_token_expiry_date,
                    tracer_request_func=self._trace_request_function,
                ) as client:
                    response: RetryableAioHttpResponse = await client.delete(url=full_uri.tostr(), headers=headers)
                    request_id = response.response_headers.get("X-Request-ID", None)
                    self._internal_logger.debug(f"X-Request-ID={request_id}")
                    if response.status == 200:
                        if self._logger:
                            self._logger.info(f"Successfully deleted: {full_uri}")

                    return FhirDeleteResponse(
                        request_id=request_id,
                        url=full_uri.tostr(),
                        responses=await response.get_text_async(),
                        error=f"{response.status}" if not response.status == 200 else None,
                        access_token=access_token,
                        status=response.status,
                        resource_type=self._resource,
                    )
            except Exception as e:
                # the type of the exception only: its message contains the request URL (see SpanErrorStatus)
                SpanErrorStatus.set(span=span, exception=e)
                raise

    def delete(self) -> FhirDeleteResponse:
        """
        Delete the resources

        """
        result: FhirDeleteResponse = AsyncRunner.run(self.delete_async())
        return result

    async def delete_by_query_async(self, *, additional_parameters: list[str] | None = None) -> FhirDeleteResponse:
        """
        Delete the resources using the specified query if any


        :param additional_parameters: additional parameters to add to the query
        :return: response
        """
        if not self._resource:
            raise ValueError("delete requires a FHIR resource type")
        full_uri: furl = furl(self._url)
        full_uri /= self._resource
        full_url = await self.build_url(
            id_above=None,
            page_number=None,
            ids=None,
            additional_parameters=additional_parameters,
            resource_type=self._resource,
        )
        # setup retry
        # set up headers
        headers: dict[str, str] = {}
        headers.update(self._additional_request_headers)
        self._internal_logger.debug(f"Request headers: {headers}")

        access_token_result: GetAccessTokenResult = await self.get_access_token_async()
        access_token: str | None = access_token_result.access_token
        # set access token in request if present
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

        async with RetryableAioHttpClient(
            fn_get_session=self._fn_create_http_session or self.create_http_session,
            caller_managed_session=self._fn_create_http_session is not None,
            refresh_token_func=self._refresh_token_function,
            retries=self._retry_count,
            maximum_time_to_retry_on_429=self._maximum_time_to_retry_on_429,
            exclude_status_codes_from_retry=self._exclude_status_codes_from_retry,
            use_data_streaming=self._use_data_streaming,
            byte_identical_json=self._byte_identical_json,
            compress=False,
            throw_exception_on_error=self._throw_exception_on_error,
            log_all_url_results=self._log_all_response_urls,
            access_token=self._access_token,
            access_token_expiry_date=self._access_token_expiry_date,
            tracer_request_func=self._trace_request_function,
        ) as client:
            response: RetryableAioHttpResponse = await client.delete(url=full_url, headers=headers)
            request_id = response.response_headers.get("X-Request-ID", None)
            self._internal_logger.debug(f"X-Request-ID={request_id}")
            if response.status == 200:
                if self._logger:
                    self._logger.info(f"Successfully deleted: {full_uri}")

            deleted_count: int | None = None
            response_text = await response.get_text_async()
            if response_text and response_text.startswith("{"):
                # '{"deleted":0}'
                deleted_info = loads(response_text, byte_identical=self._byte_identical_json)
                deleted_count = deleted_info.get("deleted", None)

            return FhirDeleteResponse(
                request_id=request_id,
                url=full_url,
                responses=response_text,
                error=f"{response.status}" if not response.status == 200 else None,
                access_token=access_token,
                status=response.status,
                count=deleted_count,
                resource_type=self._resource,
            )
