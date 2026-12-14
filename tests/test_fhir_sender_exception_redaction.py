"""DCON-6540: FhirSenderException redacts credentials and identifier variables when it is created."""

import json
from typing import Any

import pytest
from aiohttp import ClientResponseError, InvalidUrlClientError, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from helix_fhir_client_sdk.exceptions.fhir_sender_exception import FhirSenderException
from helix_fhir_client_sdk.filters.identifier_filter import IdentifierFilter

ACCESS_TOKEN = "synthetic-access-token-0001"
REDACTED = "[REDACTED]"
BASE_URL = "http://fhir.example.test/4_0_0"
SEARCH_URL = f"{BASE_URL}/Observation?patient=patient-test-001"
READ_URL = f"{BASE_URL}/Patient/patient-test-001/$everything"
NEXT_PAGE_URL = f"{BASE_URL}/Observation?_getpages=synthetic-page-cursor-0001"
VALUES_THAT_MUST_NOT_LEAK = ("patient-test-001", "synthetic-page-cursor-0001", "?")


def _client_response_error(*, url: str) -> ClientResponseError:
    return ClientResponseError(
        request_info=RequestInfo(
            url=URL(url), method="GET", headers=CIMultiDictProxy(CIMultiDict()), real_url=URL(url)
        ),
        history=(),
        status=500,
        message="Retryable status code received",
    )


@pytest.mark.parametrize(
    "url, message, original_exception, expected_url_template",
    [
        pytest.param(
            SEARCH_URL, "", _client_response_error(url=SEARCH_URL), f"{BASE_URL}/Observation", id="aiohttp-error"
        ),
        pytest.param(READ_URL, "", TimeoutError(), f"{BASE_URL}/Patient/{{id}}/$everything", id="timeout"),
        pytest.param(
            READ_URL,
            f"Unknown Error: 500 Server Error for url: {READ_URL}",
            Exception(f"500 Server Error for url: {READ_URL}"),
            f"{BASE_URL}/Patient/{{id}}/$everything",
            id="url-in-the-message",
        ),
        pytest.param(
            NEXT_PAGE_URL, "", Exception(f"failed: {NEXT_PAGE_URL}"), f"{BASE_URL}/Observation", id="next-page"
        ),
    ],
)
def test_exception_message_shows_a_url_template_and_url_keeps_the_raw_url(
    url: str, message: str, original_exception: Exception, expected_url_template: str
) -> None:
    # Act
    exception = FhirSenderException(
        message=message, url=url, exception=original_exception, request_id="request-test-001"
    )

    # Assert
    assert f"URL: {expected_url_template}" in str(exception)
    assert [value for value in VALUES_THAT_MUST_NOT_LEAK if value in str(exception)] == []
    assert [value for value in VALUES_THAT_MUST_NOT_LEAK if value in repr(exception)] == []
    # consumers read the raw URL
    assert exception.url == url


def _raise_sender_exception_for(*, url: str) -> None:
    # the way the merge mixin raises it: message=f"Unknown Error: {e}", exception=e, from e
    try:
        raise InvalidUrlClientError(url)
    except InvalidUrlClientError as e:
        raise FhirSenderException(message=f"Unknown Error: {e}", url=url, exception=e) from e


@pytest.mark.parametrize(
    "url",
    ["[http://host]", "http://[::1/path", "http://host]/x", "https://[bad", "http://[not-an-ip]/x"],
)
def test_exception_with_a_url_that_urlsplit_rejects_keeps_the_original_error(url: str) -> None:
    # Act
    with pytest.raises(FhirSenderException) as exception_info:
        _raise_sender_exception_for(url=url)
    text = str(exception_info.value)

    # Assert: no ValueError from the redaction, the text without URLs stays, and the original error stays
    exception = exception_info.value
    assert text.startswith("Unknown Error: ")
    assert "Type: InvalidUrlClientError" in text
    assert isinstance(exception.original_exception, InvalidUrlClientError)
    assert exception.__cause__ is exception.original_exception
    assert exception.url == url


@pytest.mark.parametrize(
    "header_name",
    [
        "Authorization",
        "authorization",
        "Proxy-Authorization",
        "Cookie",
        # vendor credentials that patient access sends as custom FHIR API headers
        "X-Api-Key",
        "Ocp-Apim-Subscription-Key",
        "X-Auth-Token",
        "X-JWT-Assertion",
        "X-IBM-Client-Id",
        "client_id",
        "ClientId",
        "X_Client_ID",
    ],
)
def test_credential_header_is_redacted_when_the_exception_is_created(header_name: str) -> None:
    # Arrange
    headers = {
        "Accept": "application/fhir+json",
        "Origin-Service": "test-service",
        header_name: f"Bearer {ACCESS_TOKEN}",
    }

    # Act
    exception = FhirSenderException(message="", headers=headers)

    # Assert
    assert exception.headers == {
        "Accept": "application/fhir+json",
        "Origin-Service": "test-service",
        header_name: REDACTED,
    }
    assert ACCESS_TOKEN not in json.dumps(exception.to_dict(), default=str)


@pytest.mark.parametrize("headers", [None, {}])
def test_no_headers_gives_empty_headers(headers: dict[str, str] | None) -> None:
    # Act
    exception = FhirSenderException(message="", headers=headers)

    # Assert
    assert exception.headers == {}


def test_exception_headers_are_a_redacted_copy_of_the_request_headers() -> None:
    # Arrange
    request_headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}

    # Act
    exception = FhirSenderException(message="", headers=request_headers)
    # the request queue writes the bearer token of the next request into the same dict
    request_headers["Authorization"] = "Bearer synthetic-access-token-0002"

    # Assert
    assert exception.headers == {"Authorization": REDACTED}


def test_creating_the_exception_does_not_change_the_callers_headers_or_variables() -> None:
    # Arrange: the variables hold references to the live attributes of the FHIR client
    request_headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    client_additional_headers = {"X-Api-Key": ACCESS_TOKEN}
    ids = ["patient-test-001"]
    variables: dict[str, Any] = {"_id": ids, "_additional_request_headers": client_additional_headers}

    # Act
    FhirSenderException(message="", headers=request_headers, variables=variables)

    # Assert
    assert request_headers == {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    assert variables == {"_id": ["patient-test-001"], "_additional_request_headers": {"X-Api-Key": ACCESS_TOKEN}}


@pytest.mark.parametrize(
    "variables, expected_variables",
    [
        pytest.param({"_id": "patient-test-001"}, {"_id": REDACTED}, id="id"),
        pytest.param({"_id": ["patient-test-001", "patient-test-002"]}, {"_id": REDACTED}, id="id-list"),
        pytest.param({"_obj_id": "patient-test-001"}, {"_obj_id": REDACTED}, id="obj-id"),
        pytest.param({"_client_id": "client-test-001"}, {"_client_id": REDACTED}, id="client-id"),
        pytest.param({"_action_payload": {"id": "p-1"}}, {"_action_payload": REDACTED}, id="action-payload"),
        pytest.param(
            {"_extra_context_to_return": {"id": "p-1"}}, {"_extra_context_to_return": REDACTED}, id="extra-context"
        ),
        pytest.param(
            {"_additional_parameters": ["patient=patient-test-001"]},
            {"_additional_parameters": REDACTED},
            id="additional-parameters",
        ),
        pytest.param(
            {"_filters": [IdentifierFilter(system="http://example.test/mrn", value="mrn-test-001")]},
            {"_filters": REDACTED},
            id="filters",
        ),
        pytest.param(
            {"_additional_request_headers": {"Authorization": f"Bearer {ACCESS_TOKEN}", "Origin-Service": "test"}},
            {"_additional_request_headers": {"Authorization": REDACTED, "Origin-Service": "test"}},
            id="additional-request-headers",
        ),
        pytest.param(
            {"_id": None, "_obj_id": "", "_filters": [], "_additional_parameters": None},
            {"_id": None, "_obj_id": "", "_filters": [], "_additional_parameters": None},
            id="empty-identifier-variables",
        ),
        pytest.param(
            {"_resource": "Patient", "_url": "http://fhir.example.test/4_0_0", "_retry_count": 2},
            {"_resource": "Patient", "_url": "http://fhir.example.test/4_0_0", "_retry_count": 2},
            id="other-variables",
        ),
        pytest.param(None, {}, id="no-variables"),
    ],
)
def test_identifier_variables_are_redacted_when_the_exception_is_created(
    variables: dict[str, Any] | None, expected_variables: dict[str, Any]
) -> None:
    # Act
    exception = FhirSenderException(message="", variables=variables)

    # Assert
    assert exception.variables == expected_variables
    assert exception.to_dict()["variables"] == expected_variables
