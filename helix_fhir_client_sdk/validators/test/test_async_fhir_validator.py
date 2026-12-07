# test_async_fhir_validator.py
import asyncio

import aiohttp
import pytest
from aiohttp import ClientResponseError, ClientSession
from aioresponses import aioresponses

from helix_fhir_client_sdk.exceptions.fhir_validation_exception import (
    FhirValidationException,
)
from helix_fhir_client_sdk.validators.async_fhir_validator import AsyncFhirValidator


@pytest.mark.asyncio
async def test_validate_fhir_resource_success() -> None:
    async def mock_get_session() -> ClientSession:
        return ClientSession()

    json_data = '{"resourceType": "Patient"}'
    resource_name = "Patient"
    validation_server_url = "http://validation-server.com"
    access_token = "test-token"

    async with aiohttp.ClientSession() as session:
        with aioresponses() as m:
            m.post(
                "http://validation-server.com/Patient/$validate",
                status=200,
                payload={"issue": []},
                headers={"X-Request-ID": "test-request-id"},
            )

            await AsyncFhirValidator.validate_fhir_resource(
                fn_get_session=lambda: session,
                json_data=json_data,
                resource_name=resource_name,
                validation_server_url=validation_server_url,
                access_token=access_token,
            )


@pytest.mark.asyncio
async def test_validate_fhir_resource_validation_error() -> None:
    json_data = '{"resourceType": "Patient"}'
    resource_name = "Patient"
    validation_server_url = "http://validation-server.com"
    access_token = "test-token"

    async with aiohttp.ClientSession() as session:
        with aioresponses() as m:
            m.post(
                "http://validation-server.com/Patient/$validate",
                status=200,
                payload={"issue": [{"severity": "error", "details": "Validation error"}]},
                headers={"X-Request-ID": "test-request-id"},
            )

            with pytest.raises(FhirValidationException):
                await AsyncFhirValidator.validate_fhir_resource(
                    fn_get_session=lambda: session,
                    json_data=json_data,
                    resource_name=resource_name,
                    validation_server_url=validation_server_url,
                    access_token=access_token,
                )


@pytest.mark.asyncio
async def test_validate_fhir_resource_server_error() -> None:
    json_data = '{"resourceType": "Patient"}'
    resource_name = "Patient"
    validation_server_url = "http://validation-server.com"
    access_token = "test-token"

    async with aiohttp.ClientSession() as session:
        with aioresponses() as m:
            m.post(
                "http://validation-server.com/Patient/$validate",
                status=500,
                body="Internal Server Error",
                headers={"X-Request-ID": "test-request-id"},
            )

            with pytest.raises(aiohttp.client_exceptions.ClientConnectionError):
                await AsyncFhirValidator.validate_fhir_resource(
                    fn_get_session=lambda: session,
                    json_data=json_data,
                    resource_name=resource_name,
                    validation_server_url=validation_server_url,
                    access_token=access_token,
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "maximum_time_to_retry_on_429, expect_failure, expected_sleeps",
    [
        pytest.param(None, False, [2.0], id="no-maximum-waits-then-retries"),
        pytest.param(1, True, [], id="wait-over-maximum-fails-without-waiting"),
    ],
)
async def test_validate_fhir_resource_honours_maximum_time_to_retry_on_429(
    maximum_time_to_retry_on_429: float | None,
    expect_failure: bool,
    expected_sleeps: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The validator passes maximum_time_to_retry_on_429 to its retry client instead of using the default."""
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    validate_url = "http://validation-server.com/Patient/$validate"

    async with aiohttp.ClientSession() as session:
        with aioresponses() as m:
            m.post(validate_url, status=429, headers={"Retry-After": "2"})
            m.post(validate_url, status=200, payload={"issue": []})

            async def validate() -> None:
                await AsyncFhirValidator.validate_fhir_resource(
                    fn_get_session=lambda: session,
                    json_data='{"resourceType": "Patient"}',
                    resource_name="Patient",
                    validation_server_url="http://validation-server.com",
                    access_token=None,
                    maximum_time_to_retry_on_429=maximum_time_to_retry_on_429,
                )

            if expect_failure:
                # a 429 that is not retried reaches the caller as the retry client's error, as on main
                with pytest.raises(ClientResponseError) as exc_info:
                    await validate()
                assert exc_info.value.status == 429
            else:
                await validate()

    assert sleeps == expected_sleeps
