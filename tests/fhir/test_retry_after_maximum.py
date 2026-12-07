"""
DCON-6871: a 429 asking for a wait longer than FhirClient.maximum_time_to_retry_on_429() fails fast

A source FHIR server answered 429 with Retry-After of about 1.1 million seconds (~12.8 days)
and the client slept for all of it, so the caller hung until it was cancelled. End to end
through FhirClient.get_raw_resources_async(), with HTTP mocked at the boundary (aioresponses):
the client's own maximum_time_to_retry_on_429 setting must reach the request, so the GET ends
after one request instead of waiting.
"""

import asyncio
import re

import pytest
from aioresponses import aioresponses

from helix_fhir_client_sdk.fhir_client import FhirClient

BASE_URL = "http://fhir-server/4_0_0"
PATIENT_URL = re.compile(r"^http://fhir-server/4_0_0/Patient.*$")


@pytest.mark.parametrize(
    "retry_after, maximum_time_to_retry_on_429",
    [
        pytest.param("1108935", None, id="default-maximum"),
        pytest.param("10", 5, id="maximum-set-on-fhir-client"),
    ],
)
async def test_get_with_429_wait_over_maximum_returns_without_waiting(
    retry_after: str, maximum_time_to_retry_on_429: int | None
) -> None:
    fhir_client = FhirClient().url(BASE_URL).resource("Patient").throw_exception_on_error(False)
    if maximum_time_to_retry_on_429 is not None:
        fhir_client = fhir_client.maximum_time_to_retry_on_429(maximum_time_to_retry_on_429)

    with aioresponses() as mocked:
        mocked.get(PATIENT_URL, status=429, headers={"Retry-After": retry_after}, repeat=True)

        result = await asyncio.wait_for(fhir_client.get_raw_resources_async(), timeout=10)

        # count only the Patient GETs; the client also makes its own auth discovery calls
        request_count: int = sum(
            len(calls)
            for (method, url), calls in mocked.requests.items()
            if method == "GET" and PATIENT_URL.match(str(url))
        )

    assert result["status"] != 200
    assert request_count == 1
