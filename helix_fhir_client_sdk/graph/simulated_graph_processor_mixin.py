import asyncio
import time
from abc import ABC
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging import Logger
from typing import Any, Literal, cast
from urllib.parse import quote

from compressedfhir.fhir.fhir_bundle_entry import FhirBundleEntry
from compressedfhir.fhir.fhir_bundle_entry_list import FhirBundleEntryList
from compressedfhir.fhir.fhir_resource import FhirResource
from opentelemetry import trace
from opentelemetry.trace import Span

from helix_fhir_client_sdk.dictionary_parser import DictionaryParser
from helix_fhir_client_sdk.graph.graph_definition import (
    GraphDefinition,
    GraphDefinitionLink,
    GraphDefinitionTarget,
)
from helix_fhir_client_sdk.graph.graph_link_parameters import GraphLinkParameters
from helix_fhir_client_sdk.graph.graph_retrieval_completed_event import (
    GraphRetrievalCompletedEvent,
)
from helix_fhir_client_sdk.graph.graph_retrieval_started_event import (
    GraphRetrievalStartedEvent,
)
from helix_fhir_client_sdk.graph.graph_target_parameters import GraphTargetParameters
from helix_fhir_client_sdk.graph.resource_type_completion_event import (
    ResourceTypeCompletionEvent,
)
from helix_fhir_client_sdk.graph.resource_type_started_event import (
    ResourceTypeStartedEvent,
)
from helix_fhir_client_sdk.graph.resource_type_target_outcome import (
    ResourceTypeTargetOutcome,
)
from helix_fhir_client_sdk.open_telemetry.attribute_names import FhirClientSdkOpenTelemetryAttributeNames
from helix_fhir_client_sdk.open_telemetry.span_error_status import SpanErrorStatus
from helix_fhir_client_sdk.open_telemetry.span_names import FhirClientSdkOpenTelemetrySpanNames
from helix_fhir_client_sdk.responses.fhir_client_protocol import FhirClientProtocol
from helix_fhir_client_sdk.responses.fhir_get_response import FhirGetResponse
from helix_fhir_client_sdk.responses.get.fhir_get_bundle_response import (
    FhirGetBundleResponse,
)
from helix_fhir_client_sdk.responses.get.fhir_get_error_response import (
    FhirGetErrorResponse,
)
from helix_fhir_client_sdk.responses.get.fhir_get_list_by_resource_type_response import (
    FhirGetListByResourceTypeResponse,
)
from helix_fhir_client_sdk.responses.get.fhir_get_list_response import (
    FhirGetListResponse,
)
from helix_fhir_client_sdk.responses.get.fhir_get_response_factory import (
    FhirGetResponseFactory,
)
from helix_fhir_client_sdk.utilities.async_parallel_processor.v1.async_parallel_processor import (
    AsyncParallelProcessor,
    ParallelFunctionContext,
)
from helix_fhir_client_sdk.utilities.cache.request_cache import RequestCache
from helix_fhir_client_sdk.utilities.cache.request_cache_entry import RequestCacheEntry
from helix_fhir_client_sdk.utilities.fhir_scope_parser import FhirScopeParser
from helix_fhir_client_sdk.utilities.hash_util import ResourceHash, stable_resource_hash_input

TRACER = trace.get_tracer(__name__)


def _validate_max_query_chars(max_query_chars: int | None) -> None:
    """Reject anything but None (no cap) or a positive int: 0 would silently disable the cap and a
    negative value would send every id in its own request."""
    if max_query_chars is None:
        return
    if isinstance(max_query_chars, bool) or not isinstance(max_query_chars, int) or max_query_chars <= 0:
        raise ValueError(f"max_query_chars must be None or a positive integer, got {max_query_chars!r}")


def _cache_keeps_entries(cache: RequestCache) -> bool:
    """True if the cache keeps its entries after the traversal, so a caller can save their raw_hash and compare it
    on a later run. A RequestCache with clear_cache_at_the_end set (the default, and the cache the SDK creates when
    no input_cache is passed) clears its entries when the traversal starts and ends, so no code can read their
    raw_hash. An object without the attribute, such as a subclass that skips RequestCache.__init__, a duck-typed
    cache or one unpickled from an older SDK, counts as keeping them, so it is hashed as before."""
    return not getattr(cache, "_clear_cache_at_the_end", False)


@dataclass(slots=True)
class _LinkFetchResult:
    """
    Return shape for process_link_async_parallel_function. `error` is set
    only when the link's own fetch raised a real Exception (never
    asyncio.CancelledError — that always propagates immediately instead)
    AND the caller opted into continue_on_resource_type_error, so the
    consumer loop in _process_simulate_graph_by_resource_type_async can
    classify and fire the matching completion event itself (with
    outcome="error") instead of process_link_async_parallel_function firing
    it and re-raising. `responses_by_target` holds the same responses
    grouped by the declared target type that fetched them, so each target
    can be classified on its own. Not part of this SDK's public API.
    """

    responses: list[FhirGetResponse]
    error: Exception | None = None
    responses_by_target: dict[str, list[FhirGetResponse]] = field(default_factory=dict)


@dataclass(slots=True)
class _GraphTraversalRollup:
    """
    Mutable accumulator for one simulate_graph_*() call's whole-graph
    GraphRetrievalCompletedEvent rollups. Passed by reference through a
    single call to process_simulate_graph_async() or
    _process_simulate_graph_by_resource_type_async() so both traversal
    methods can share one implementation of the per-link accounting
    (SimulatedGraphProcessorMixin._record_link_fetch_error/
    _record_link_batch_outcome) instead of each keeping its own copy as
    nested-closure-captured locals. Not part of this SDK's public API.
    """

    all_resource_types: set[str] = field(default_factory=set)
    total_resource_count: int = 0
    max_graph_depth: int = 0
    all_urls: set[str] = field(default_factory=set)
    total_error_count: int = 0
    total_rejected_count: int = 0


@dataclass(slots=True)
class _LinkGroupSpan:
    """
    The span of one link group (see SimulatedGraphProcessorMixin._link_group_span), and the seconds of the group
    that the traversal waited for its caller. Not part of this SDK's public API.
    """

    span: Span
    caller_seconds: float = 0.0

    def set_link_error(self, *, exception: BaseException) -> None:
        """
        Sets the ERROR status for a link error that the traversal continues past (see SpanErrorStatus).

        :param exception: the exception of the link
        """
        SpanErrorStatus.set(span=self.span, exception=exception)

    @contextmanager
    def waiting_for_caller(self) -> Iterator[None]:
        """
        Adds the time of the block to caller_seconds. The traversal runs each yield inside the group in this block,
        so the time is from the yield until the caller asks for the next response, or closes the traversal.

        While the traversal waits, the fetch tasks that it already started keep running only when the caller
        awaits: CPU work of the caller runs on the same event loop and stops them.
        """
        started: float = time.perf_counter()
        try:
            yield
        finally:
            self.caller_seconds += time.perf_counter() - started


class SimulatedGraphProcessorMixin(ABC, FhirClientProtocol):
    """
    A mixin class for advanced FHIR graph query processing.

    This class provides sophisticated methods for:
    - Simulating graph-based resource queries
    - Parallel processing of FHIR resources
    - Caching and optimizing resource retrieval
    - Handling complex graph traversal scenarios
    """

    # noinspection PyPep8Naming,PyUnusedLocal
    async def process_simulate_graph_async(
        self,
        *,
        id_: list[str] | str,
        graph_json: dict[str, Any],
        contained: bool,
        separate_bundle_resources: bool = False,
        restrict_to_scope: str | None = None,
        restrict_to_resources: list[str] | None = None,
        restrict_to_capability_statement: str | None = None,
        retrieve_and_restrict_to_capability_statement: bool | None = None,
        ifModifiedSince: datetime | None = None,
        eTag: str | None = None,
        logger: Logger | None,
        url: str | None,
        expand_fhir_bundle: bool | None,
        auth_scopes: list[str] | None,
        request_size: int | None = 1,
        max_query_chars: int | None = None,
        max_concurrent_tasks: int | None,
        sort_resources: bool | None,
        add_cached_bundles_to_result: bool = True,
        input_cache: RequestCache | None = None,
        compare_hash: bool = True,
        append_without_duplicate_removal: bool = False,
        on_resource_type_completed: (Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None) = None,
        on_resource_type_started: (Callable[[ResourceTypeStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_started: (Callable[[GraphRetrievalStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_completed: (Callable[[GraphRetrievalCompletedEvent], Awaitable[None]] | None) = None,
        client_person_id: str = "",
        connection_name: str = "",
        continue_on_resource_type_error: bool = False,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Asynchronously simulate a FHIR $graph query with advanced processing capabilities.

        This method is the core of graph-based resource traversal, supporting:
        - Parallel resource retrieval
        - Caching mechanisms
        - Scope-based filtering
        - Flexible resource bundling

        Key Processing Steps:
        1. Validate and parse graph definition
        2. Parse authentication scopes
        3. Retrieve start resources
        4. Process graph links and targets in parallel
        5. Handle caching and resource filtering

        Args:
            id_: Resource identifier(s) to query
            graph_json: Graph definition as a dictionary
            contained: Whether to nest related resources or return as top-level
            separate_bundle_resources: Flag to separate bundle resources
            restrict_to_scope: Optional scope restriction
            restrict_to_resources: Optional resource type restrictions
            request_size: Number of resources to fetch in a single request
            max_concurrent_tasks: Maximum parallel processing tasks
            sort_resources: Flag to sort retrieved resources
            auth_scopes: List of authentication scopes for resource access
            url: Optional URL for the FHIR server
            expand_fhir_bundle: Flag to expand FHIR bundle
            ifModifiedSince: Optional timestamp for conditional requests
            eTag: Optional ETag for conditional requests
            logger: Optional logger for debugging
            retrieve_and_restrict_to_capability_statement: Flag to retrieve and restrict to capability statement
            restrict_to_capability_statement: Optional capability statement restriction
            contained: Flag to include contained resources
            add_cached_bundles_to_result: Optional flag to add cached bundles to result
            input_cache: Optional cache for resource retrieval
            compare_hash: Flag to compare resource hashes for changes
            on_resource_type_completed: Optional async callback invoked once the start
                resource has been retrieved, and again each time one graph link's
                resources have been fully retrieved — independent of when/whether that
                data is actually yielded to this generator's own caller, since this method
                always accumulates every link's resources and yields once (see
                on_graph_retrieval_completed below). Fires with a
                ResourceTypeCompletionEvent. Defaults to None (no-op, zero behavior change).
            on_resource_type_started: Optional async callback invoked once per graph link
                (or the start resource) right before that link's resources begin
                retrieving. Fires with a ResourceTypeStartedEvent. Defaults to None (no-op,
                zero behavior change).
            on_graph_retrieval_started: Optional async callback invoked exactly once,
                before the start resource is fetched. Fires with a
                GraphRetrievalStartedEvent. Defaults to None (no-op, zero behavior change).
            on_graph_retrieval_completed: Optional async callback invoked exactly once,
                after the traversal finishes (including the zero-results early return),
                and also when an exception propagates from inside the traversal or the
                caller closes the generator early via an explicit aclose() (deterministic —
                fires within that same aclose() call). A bare `break` out of an `async for`
                is not deterministic: it merely drops the generator's refcount, deferring
                cleanup to asyncio's asyncgen finalizer hook, which schedules aclose() on
                some later event-loop turn rather than firing this callback promptly, or
                possibly not at all if the loop/process exits first. Callers that need this
                callback to fire promptly must call aclose() explicitly rather than relying
                on `break` alone. Fires with a GraphRetrievalCompletedEvent. Defaults to
                None (no-op, zero behavior change).
            client_person_id: Optional caller-supplied, opaque identifier for the person
                this call belongs to. Not interpreted by this SDK — echoed back on every
                fired event so a callback shared across multiple concurrent calls can tell
                them apart. Defaults to "".
            connection_name: Optional caller-supplied, opaque display name for the
                connection this call belongs to. Not interpreted by this SDK — echoed back
                on every fired event for the same reason as client_person_id. Defaults to
                "".
            continue_on_resource_type_error: Optional flag (default False, preserving
                today's exact behavior). When True, a link's own fetch failure fires
                on_resource_type_completed with outcome="error" and the traversal
                continues to the next link instead of re-raising. A raised start-resource
                fetch failure is always fatal, regardless of this flag; a returned-not-
                raised non-404 HTTP error status is reported as outcome="error" but does
                not abort the traversal (pre-existing behavior, unchanged by this flag).

        Yields:
            FhirGetResponse objects representing retrieved resources
        """
        # Validate graph definition input
        assert graph_json, "Graph JSON must be provided"
        graph_definition: GraphDefinition = GraphDefinition.from_dict(graph_json)
        assert isinstance(graph_definition, GraphDefinition)
        assert graph_definition.start, "Graph definition must have a start resource"

        # Parse authentication scopes for resource access control
        _validate_max_query_chars(max_query_chars)

        scope_parser: FhirScopeParser = FhirScopeParser(scopes=auth_scopes)

        # Ensure bundle resources are not separated by default
        self.separate_bundle_resources(False)

        # Log initial query parameters for debugging
        if logger:
            logger.info(
                f"FhirClient.simulate_graph_async() "
                f"id_={id_}, "
                f"contained={contained}, "
                f"separate_bundle_resources={separate_bundle_resources}, "
                f"request_size={request_size}, "
                f"max_concurrent_tasks={max_concurrent_tasks}, "
                f"expand_fhir_bundle={expand_fhir_bundle}, "
                f"ifModifiedSince={ifModifiedSince.isoformat() if ifModifiedSince else None}, "
                f"eTag={eTag}, "
            )

        # Normalize input to a list of IDs, handling comma-separated strings
        if not isinstance(id_, list):
            id_ = id_.split(",")

        # Track resources that don't support ID-based search
        id_search_unsupported_resources: list[str] = []
        cache: RequestCache = input_cache if input_cache is not None else RequestCache()

        # Aggregation state for the graph-level completion event. Initialized
        # here — before anything below that can raise — so the `finally`
        # block guarding on_graph_retrieval_completed can always build a
        # GraphRetrievalCompletedEvent from *some* valid state, even if an
        # exception propagates partway through the traversal or the caller
        # closes/abandons the generator early.
        rollup = _GraphTraversalRollup()

        async with cache:
            start: str = graph_definition.start
            try:
                if on_graph_retrieval_started:
                    await on_graph_retrieval_started(
                        GraphRetrievalStartedEvent(
                            start_resource_type=start,
                            url=url or "",
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                        )
                    )

                if on_resource_type_started:
                    await on_resource_type_started(
                        ResourceTypeStartedEvent(
                            resource_types=[start],
                            graph_depth=0,
                            url=url or "",
                            link_index=-1,
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                        )
                    )

                # Retrieve start resources based on graph definition
                parent_response: FhirGetResponse
                cache_hits: int
                try:
                    parent_response, cache_hits = await self._get_resources_by_parameters_async(
                        resource_type=start,
                        id_=id_,
                        cache=cache,
                        scope_parser=scope_parser,
                        logger=logger,
                        id_search_unsupported_resources=id_search_unsupported_resources,
                        add_cached_bundles_to_result=add_cached_bundles_to_result,
                        compare_hash=compare_hash,
                        max_concurrent_tasks=max_concurrent_tasks,
                    )
                except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
                    # See the identical except-clause in
                    # _process_simulate_graph_by_resource_type_async for why
                    # asyncio.CancelledError/GeneratorExit are caught
                    # explicitly here alongside Exception (both are
                    # BaseException, not Exception), and why this never
                    # suppresses the exception — it always re-raises.
                    is_real_error = isinstance(exc, Exception)
                    if is_real_error:
                        rollup.total_error_count += 1
                    if on_resource_type_completed:
                        await on_resource_type_completed(
                            ResourceTypeCompletionEvent(
                                resource_types=[start],
                                resource_count=0,
                                graph_depth=0,
                                urls=[],
                                link_index=-1,
                                client_person_id=client_person_id,
                                connection_name=connection_name,
                                outcome="error" if is_real_error else "empty",
                                error_type=type(exc).__name__ if is_real_error else None,
                                error_message=str(exc) if is_real_error else None,
                            )
                        )
                    raise

                # Classification must not be based directly on
                # parent_response.status/.successful: FhirGetResponse.append()
                # never recomputes those fields, so an aggregated multi-id
                # fetch (the combined ?_id=1,2 search failed and fell back to
                # one-by-one) inherits whichever sub-fetch's status/successful
                # landed first, not the response's actual content — e.g. id
                # "1" 404s and id "2" succeeds, and the aggregate still
                # reports status=404 despite carrying a real resource. So
                # "success" is unconditional whenever real (non-
                # OperationOutcome) content exists; status/successful, and
                # failing those the scope parser, are only consulted to
                # distinguish not_found/error/scope_denied/empty when there
                # is none — mirroring
                # _process_simulate_graph_by_resource_type_async's own
                # real_parent_resource_count check exactly. The zero-vs-
                # nonzero *branching* below uses this same content-based
                # count too: branching on the raw, OperationOutcome-inclusive
                # get_resource_count() would let a start resource that
                # returned nothing but an error placeholder (e.g. a 404) fall
                # through to link traversal against that bogus bundle entry.
                parent_response_resource_count = parent_response.get_resource_count()
                real_parent_resource_count = sum(
                    1
                    for entry in parent_response.get_bundle_entries()
                    if entry.resource is not None and entry.resource.get("resourceType") != "OperationOutcome"
                )
                start_resource_outcome: Literal["success", "empty", "not_found", "scope_denied", "error"] = (
                    "success"
                    if real_parent_resource_count > 0
                    else "not_found"
                    if parent_response.status == 404
                    else "error"
                    if not parent_response.successful
                    else "scope_denied"
                    if not scope_parser.scope_allows(resource_type=start)
                    else "empty"
                )
                start_resource_error_type = (
                    f"HttpStatus{parent_response.status}" if start_resource_outcome == "error" else None
                )
                start_resource_error_message = (
                    f"Fetch failed with HTTP status {parent_response.status}"
                    if start_resource_outcome == "error"
                    else None
                )

                # Track the actually-queried URL regardless of outcome — this
                # mirrors _process_simulate_graph_by_resource_type_async's own
                # unconditional URL tracking and keeps
                # GraphRetrievalCompletedEvent.urls consistent across all
                # three methods for the same server response.
                if parent_response.url:
                    rollup.all_urls.add(parent_response.url)

                # If no real resources came back, yield the (possibly
                # error/placeholder-only) response and stop — there is
                # nothing for a link to traverse from.
                if real_parent_resource_count == 0:
                    yield parent_response
                    if on_resource_type_completed:
                        await on_resource_type_completed(
                            ResourceTypeCompletionEvent(
                                resource_types=[start],
                                resource_count=parent_response_resource_count,
                                graph_depth=0,
                                urls=[parent_response.url] if parent_response.url else [],
                                link_index=-1,
                                client_person_id=client_person_id,
                                connection_name=connection_name,
                                outcome=start_resource_outcome,
                                error_type=start_resource_error_type,
                                error_message=start_resource_error_message,
                            )
                        )
                    if start_resource_outcome == "error":
                        rollup.total_error_count += 1
                    elif start_resource_outcome == "scope_denied":
                        rollup.total_rejected_count += 1
                    return  # no resources to process

                # Log parent resource retrieval details
                if logger:
                    logger.info(
                        f"FhirClient.simulate_graph_async() "
                        f"got parent resources: {parent_response_resource_count} "
                        f"cached:{cache_hits}"
                    )

                # Reaching here means real_parent_resource_count > 0, so
                # start_resource_outcome is always "success" by construction.
                rollup.all_resource_types.add(start)
                rollup.total_resource_count += parent_response_resource_count

                if on_resource_type_completed:
                    await on_resource_type_completed(
                        ResourceTypeCompletionEvent(
                            resource_types=[start],
                            resource_count=parent_response_resource_count,
                            graph_depth=0,
                            urls=[parent_response.url] if parent_response.url else [],
                            link_index=-1,
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                            outcome="success",
                            error_type=None,
                            error_message=None,
                        )
                    )

                # Prepare parent bundle entries for further processing
                parent_bundle_entries: FhirBundleEntryList = parent_response.get_bundle_entries()
                if logger:
                    logger.info(
                        f"FhirClient.simulate_graph_async() got parent resources: {parent_response_resource_count} "
                        + f"cached:{cache_hits}"
                    )

                # now process the graph links
                child_responses: list[FhirGetResponse] = []
                parent_link_map: list[tuple[list[GraphDefinitionLink], FhirBundleEntryList]] = []

                # Add initial graph links if defined
                if graph_definition.link and parent_bundle_entries:
                    parent_link_map.append((graph_definition.link, parent_bundle_entries))

                # Process graph links in parallel
                graph_depth = 0
                while len(parent_link_map):
                    new_parent_link_map: list[tuple[list[GraphDefinitionLink], FhirBundleEntryList]] = []

                    # Parallel processing of links for each parent bundle
                    for group_index, (link, parent_bundle_entries) in enumerate(parent_link_map):
                        context: ParallelFunctionContext
                        link_fetch_result: _LinkFetchResult
                        with self._link_group_span(
                            graph_depth=graph_depth, group_index=group_index, link_count=len(link)
                        ) as link_group_span:
                            async for context, link_fetch_result in AsyncParallelProcessor(  # type: ignore[misc]
                                name="process_link_async_parallel_function",
                                max_concurrent_tasks=max_concurrent_tasks,
                            ).process_rows_in_parallel(
                                rows=link,
                                process_row_fn=self.process_link_async_parallel_function,
                                parameters=GraphLinkParameters(
                                    parent_bundle_entries=parent_bundle_entries,
                                    logger=logger,
                                    cache=cache,
                                    scope_parser=scope_parser,
                                    max_concurrent_tasks=max_concurrent_tasks,
                                    on_resource_type_started=on_resource_type_started,
                                    on_resource_type_completed=on_resource_type_completed,
                                    graph_depth=graph_depth,
                                    url=url or "",
                                    client_person_id=client_person_id,
                                    connection_name=connection_name,
                                    continue_on_resource_type_error=continue_on_resource_type_error,
                                    on_link_fetch_error=lambda: self._record_link_fetch_error(rollup),
                                ),
                                log_level=self._log_level,
                                yield_context=True,
                                parent_link_map=new_parent_link_map,
                                request_size=request_size,
                                max_query_chars=max_query_chars,
                                id_search_unsupported_resources=id_search_unsupported_resources,
                                add_cached_bundles_to_result=add_cached_bundles_to_result,
                                ifModifiedSince=ifModifiedSince,
                            ):
                                if link_fetch_result.error is not None:
                                    # continue_on_resource_type_error: the traversal continues past this link
                                    link_group_span.set_link_error(exception=link_fetch_result.error)
                                link_responses = link_fetch_result.responses
                                link_queried_urls = [r.url for r in link_responses if r.url]
                                child_responses.extend(link_responses)

                                await self._record_link_batch_outcome(
                                    rollup=rollup,
                                    link_responses=link_responses,
                                    responses_by_target=link_fetch_result.responses_by_target,
                                    link_queried_urls=link_queried_urls,
                                    links=link,
                                    context=context,
                                    graph_depth=graph_depth,
                                    scope_parser=scope_parser,
                                    on_resource_type_completed=on_resource_type_completed,
                                    client_person_id=client_person_id,
                                    connection_name=connection_name,
                                    error=link_fetch_result.error,
                                )

                    # Update parent link map for next iteration
                    parent_link_map = new_parent_link_map
                    graph_depth += 1

                start_time = time.time()
                # Combine and process responses
                if not append_without_duplicate_removal:
                    parent_response = cast(FhirGetBundleResponse, parent_response.extend(child_responses))
                else:
                    parent_response = cast(
                        FhirGetBundleResponse,
                        parent_response._append_without_duplicate_removal(child_responses),
                    )
                if logger:
                    logger.info(f"Parent_response.extend time: {time.time() - start_time}")

                # Optional resource sorting
                if sort_resources:
                    parent_response = parent_response.sort_resources()

                # Prepare final response based on bundling preferences
                full_response: FhirGetResponse
                if separate_bundle_resources:
                    full_response = FhirGetListByResourceTypeResponse.from_response(other_response=parent_response)
                elif expand_fhir_bundle:
                    full_response = FhirGetListResponse.from_response(other_response=parent_response)
                else:
                    full_response = parent_response

                # Set response URL
                full_response.url = url or parent_response.url

                # Log cache performance
                if logger:
                    logger.info(
                        f"Request Cache for: id_={id_}, "
                        f"start={graph_definition.start}, "
                        f"hits: {cache.cache_hits}, "
                        f"misses: {cache.cache_misses}"
                    )

                # Yield the final response
                yield full_response
            finally:
                # Fires exactly once per call — see the identical `finally`
                # block in _process_simulate_graph_by_resource_type_async for
                # the full reasoning (normal completion, exception, or the
                # caller closing/abandoning this generator early).
                if on_graph_retrieval_completed:
                    await on_graph_retrieval_completed(
                        GraphRetrievalCompletedEvent(
                            resource_types=sorted(rollup.all_resource_types),
                            total_resource_count=rollup.total_resource_count,
                            max_graph_depth=rollup.max_graph_depth,
                            urls=sorted(rollup.all_urls),
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                            total_error_count=rollup.total_error_count,
                            total_rejected_count=rollup.total_rejected_count,
                        )
                    )

    # noinspection PyUnusedLocal
    async def process_link_async_parallel_function(
        self,
        context: ParallelFunctionContext,
        row: GraphDefinitionLink,
        parameters: GraphLinkParameters | None,
        additional_parameters: dict[str, Any] | None,
    ) -> _LinkFetchResult:
        """
        Parallel processing function for graph definition links.

        This method is designed to be used with AsyncParallelProcessor to process
        graph links concurrently, improving performance for complex FHIR resource
        graph traversals.

        Key Responsibilities:
        - Process individual graph links in parallel
        - Track and log processing details
        - Handle resource retrieval for each link
        - Manage parallel processing context

        Args:
            context: Parallel processing context information
            row: Current GraphDefinitionLink being processed
            parameters: Parameters for link processing
            additional_parameters: Extra parameters for extended processing

        Returns:
            List of FhirGetResponse objects retrieved during link processing
        """
        # Record the start time for performance tracking
        start_time: datetime = datetime.now()

        # Determine the target resource type(s) for logging and tracking
        target_resource_type: str | None = ", ".join([target.type_ for target in row.target]) if row.target else None

        # Validate input parameters
        assert parameters, "Processing parameters must be provided"

        if parameters.on_resource_type_started:
            started_resource_types = (
                sorted({target.type_ for target in row.target if target.type_}) if row.target else []
            )
            await parameters.on_resource_type_started(
                ResourceTypeStartedEvent(
                    resource_types=started_resource_types,
                    graph_depth=parameters.graph_depth,
                    url=parameters.url,
                    link_index=context.task_index,
                    client_person_id=parameters.client_person_id,
                    connection_name=parameters.connection_name,
                )
            )

        # Log debug information about the current link processing
        if parameters.logger:
            parameters.logger.debug(
                "Processing link"
                + f" | task_index: {context.task_index}/{context.total_task_count}"
                + (f" | path: {row.path}" if row.path else f" | target: {target_resource_type}")
                + f" | parallel_processor: {context.name}"
                + f" | start_time: {start_time}"
            )

        # Initialize result list to store retrieved responses
        result: list[FhirGetResponse] = []
        responses_by_target: dict[str, list[FhirGetResponse]] = {}

        # Process the link asynchronously and collect responses
        link_result: FhirGetResponse
        try:
            async for target_type, link_result in self._process_link_async(
                link=row,
                parent_bundle_entries=parameters.parent_bundle_entries,
                logger=parameters.logger,
                cache=parameters.cache,
                scope_parser=parameters.scope_parser,
                # Handle parent link map from additional parameters
                parent_link_map=(additional_parameters["parent_link_map"] if additional_parameters else []),
                # Determine request size, default to 1 if not specified
                request_size=(additional_parameters["request_size"] if additional_parameters else 1),
                max_query_chars=(additional_parameters.get("max_query_chars") if additional_parameters else None),
                # Track unsupported resources for ID-based search
                id_search_unsupported_resources=(
                    additional_parameters["id_search_unsupported_resources"] if additional_parameters else []
                ),
                max_concurrent_tasks=parameters.max_concurrent_tasks,
                add_cached_bundles_to_result=(
                    additional_parameters.get("add_cached_bundles_to_result", True) if additional_parameters else True
                ),
                ifModifiedSince=(additional_parameters.get("ifModifiedSince", None) if additional_parameters else None),
            ):
                # Collect each link result
                result.append(link_result)
                responses_by_target.setdefault(target_type, []).append(link_result)
        except asyncio.CancelledError:
            # Fire a matching completion event (if registered) before letting
            # the cancellation propagate, so a caller that already received
            # on_resource_type_started for this link doesn't get stuck
            # waiting forever for a completion event that will never come.
            # This is purely an additional signal — the cancellation is not
            # suppressed. Caught explicitly (it is a BaseException, not an
            # Exception) because a sibling link's failure cancels other
            # in-flight concurrent links via AsyncParallelProcessor's
            # cleanup — those cancelled links must still get a matching
            # completion event. Never classified as outcome="error", and
            # never subject to continue_on_resource_type_error — cancellation
            # means "shut down", not "this resource type failed", in either
            # mode (see GraphRetrievalCompletedEvent.total_error_count's
            # docstring).
            if parameters.on_resource_type_completed:
                failed_resource_types = sorted({t.type_ for t in row.target if t.type_}) if row.target else []
                await parameters.on_resource_type_completed(
                    ResourceTypeCompletionEvent(
                        resource_types=failed_resource_types,
                        resource_count=0,
                        graph_depth=parameters.graph_depth,
                        urls=[],
                        link_index=context.task_index,
                        client_person_id=parameters.client_person_id,
                        connection_name=parameters.connection_name,
                        outcome="empty",
                        error_type=None,
                        error_message=None,
                        target_outcomes=self._uniform_target_outcomes(
                            resource_types=failed_resource_types,
                            outcome="empty",
                            error_type=None,
                            error_message=None,
                        ),
                    )
                )
            raise
        except Exception as exc:
            if parameters.continue_on_resource_type_error:
                # Log it: in continue mode the exception is swallowed here, so
                # without this line a caller that registered no
                # on_resource_type_completed callback has no signal at all that
                # a resource type was skipped.
                if parameters.logger:
                    parameters.logger.warning(
                        "Resource type fetch failed, continuing traversal (continue_on_resource_type_error=True)"
                        + f" | task_index: {context.task_index} | target: {target_resource_type} | error: {exc}"
                    )
                # Defer firing the completion event to whichever consumer
                # loop called this function (_process_simulate_graph_by_resource_type_async
                # or process_simulate_graph_async both do), which classifies
                # outcome="error" from this returned error and fires exactly
                # one completion event for this link — firing here too would
                # double-fire it.
                return _LinkFetchResult(responses=[], error=exc)

            # Default behavior (continue_on_resource_type_error=False):
            # fire the matching completion event before letting the
            # exception propagate, exactly as before this flag existed.
            # Report the fetch failure from here — the one place that knows
            # this link's own fetch (and not, say, the caller's completion
            # callback further downstream) is what failed.
            if parameters.on_link_fetch_error:
                parameters.on_link_fetch_error()
            if parameters.on_resource_type_completed:
                failed_resource_types = sorted({t.type_ for t in row.target if t.type_}) if row.target else []
                await parameters.on_resource_type_completed(
                    ResourceTypeCompletionEvent(
                        resource_types=failed_resource_types,
                        resource_count=0,
                        graph_depth=parameters.graph_depth,
                        urls=[],
                        link_index=context.task_index,
                        client_person_id=parameters.client_person_id,
                        connection_name=parameters.connection_name,
                        outcome="error",
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        target_outcomes=self._uniform_target_outcomes(
                            resource_types=failed_resource_types,
                            outcome="error",
                            error_type=type(exc).__name__,
                            error_message=str(exc),
                        ),
                    )
                )
            raise

        # Record end time for performance tracking
        end_time: datetime = datetime.now()

        # Log detailed processing information
        if parameters.logger:
            parameters.logger.debug(
                "Finished Processing link"
                + f" | task_index: {context.task_index}/{context.total_task_count}"
                + (f" | path: {row.path}" if row.path else f" | target: {target_resource_type}")
                + f" | parallel_processor: {context.name}"
                + f" | end_time: {end_time}"
                + f" | duration: {end_time - start_time}"
                + f" | resource_count: {len(result)}"
            )

        # Return the list of retrieved responses
        return _LinkFetchResult(responses=result, responses_by_target=responses_by_target)

    async def _process_link_async(
        self,
        *,
        link: GraphDefinitionLink,
        parent_bundle_entries: FhirBundleEntryList | None,
        logger: Logger | None,
        cache: RequestCache,
        scope_parser: FhirScopeParser,
        parent_link_map: list[tuple[list[GraphDefinitionLink], FhirBundleEntryList]],
        request_size: int,
        max_query_chars: int | None = None,
        id_search_unsupported_resources: list[str],
        max_concurrent_tasks: int | None,
        add_cached_bundles_to_result: bool = True,
        ifModifiedSince: datetime | None,
    ) -> AsyncGenerator[tuple[str, FhirGetResponse], None]:
        """
        Process a GraphDefinition link object with advanced traversal capabilities.

        This method is a core component of the graph-based resource retrieval process,
        responsible for:
        - Identifying and processing link targets
        - Parallel processing of targets
        - Managing complex resource graph traversals

        Key Processing Steps:
        1. Extract targets from the link
        2. Use AsyncParallelProcessor to process targets concurrently
        3. Yield retrieved responses
        4. Manage parent link mapping for further traversal

        Args:
            link: GraphDefinitionLink to process
            parent_bundle_entries: List of parent bundle entries
            logger: Optional logger for debugging
            cache: Request cache for optimizing resource retrieval
            scope_parser: Scope-based access control parser
            parent_link_map: Mapping for tracking parent links in graph traversal
            request_size: Number of resources to retrieve in a single request
            id_search_unsupported_resources: List of resources with limited ID search
            max_concurrent_tasks: Maximum number of concurrent processing tasks
            add_cached_bundles_to_result: Flag to add cached bundles to result
            ifModifiedSince: Optional timestamp for conditional requests

        Yields:
            (target type, FhirGetResponse) for each response, so the caller
            knows which declared target fetched it
        """
        # Validate input link
        assert link, "GraphDefinitionLink must be provided"

        if self._logger:
            self._logger.debug(f"Processing link: {link.path} ")

        # Extract targets from the link
        targets: list[GraphDefinitionTarget] = link.target
        target_context: ParallelFunctionContext
        target_responses: list[FhirGetResponse]
        async for target_context, target_responses in AsyncParallelProcessor(  # type: ignore[assignment]
            name="process_target_async",
            max_concurrent_tasks=max_concurrent_tasks,
        ).process_rows_in_parallel(
            # Rows to process (targets from the link)
            rows=targets,
            # Parallel processing function for targets
            process_row_fn=self.process_target_async_parallel_function,
            # Parameters for target processing
            parameters=GraphTargetParameters(
                path=link.path,
                parent_bundle_entries=parent_bundle_entries,
                logger=logger,
                cache=cache,
                scope_parser=scope_parser,
                max_concurrent_tasks=max_concurrent_tasks,
            ),
            # Additional parameters for extended processing
            parent_link_map=parent_link_map,
            request_size=request_size,
            max_query_chars=max_query_chars,
            id_search_unsupported_resources=id_search_unsupported_resources,
            add_cached_bundles_to_result=add_cached_bundles_to_result,
            ifModifiedSince=ifModifiedSince,
            yield_context=True,
        ):
            target_type = targets[target_context.task_index].type_ or ""
            # Yield each target response individually
            for target_response in target_responses:
                yield target_type, target_response

    # noinspection PyUnusedLocal
    async def process_target_async_parallel_function(
        self,
        context: ParallelFunctionContext,
        row: GraphDefinitionTarget,
        parameters: GraphTargetParameters | None,
        additional_parameters: dict[str, Any] | None,
    ) -> list[FhirGetResponse]:
        """
        Parallel processing function for individual graph definition targets.

        This method is designed to:
        - Process a single target in the context of parallel processing
        - Retrieve resources for a specific target
        - Manage performance tracking and logging
        - Handle complex resource graph traversals

        Key Responsibilities:
        - Execute target-specific resource retrieval
        - Track processing performance
        - Log detailed processing information
        - Manage parallel processing context

        Args:
            context: Parallel processing context information
            row: Current GraphDefinitionTarget being processed
            parameters: Parameters for target processing
            additional_parameters: Extra parameters for extended processing

        Returns:
            List of FhirGetResponse objects retrieved for the target
        """
        # Validate input parameters
        assert parameters, "Processing parameters must be provided"

        # Initialize result list to store retrieved responses
        result: list[FhirGetResponse] = []

        # Process the target asynchronously and collect responses
        target_result: FhirGetResponse
        async for target_result in self._process_target_async(
            # Target to process
            target=row,
            # Path from the parent link
            path=parameters.path,
            # Parent bundle entries for context
            parent_bundle_entries=parameters.parent_bundle_entries,
            # Logging support
            logger=parameters.logger,
            # Caching mechanism
            cache=parameters.cache,
            # Scope-based access control
            scope_parser=parameters.scope_parser,
            # Parent link map for further graph traversal
            parent_link_map=(additional_parameters["parent_link_map"] if additional_parameters else []),
            # Request size configuration
            request_size=(additional_parameters["request_size"] if additional_parameters else 1),
            max_query_chars=(additional_parameters.get("max_query_chars") if additional_parameters else None),
            # Track resources with limited ID search capabilities
            id_search_unsupported_resources=(
                additional_parameters["id_search_unsupported_resources"] if additional_parameters else []
            ),
            add_cached_bundles_to_result=(
                additional_parameters.get("add_cached_bundles_to_result", True) if additional_parameters else True
            ),
            ifModifiedSince=(additional_parameters.get("ifModifiedSince", None) if additional_parameters else None),
            max_concurrent_tasks=parameters.max_concurrent_tasks,
        ):
            # Collect each target result
            result.append(target_result)

        # Return the list of retrieved responses
        return result

    async def _process_child_group(
        self,
        *,
        id_: list[str] | str | None = None,
        resource_type: str,
        parent_ids: list[str],
        parent_resource_type: str,
        parameters: list[str] | None = None,
        path: str | None,
        cache: RequestCache,
        scope_parser: FhirScopeParser,
        logger: Logger | None,
        id_search_unsupported_resources: list[str],
        add_cached_bundles_to_result: bool = True,
        max_concurrent_tasks: int | None = None,
    ) -> FhirGetResponse:
        """
        Retrieve a group of child resources with advanced retrieval and logging capabilities.

        This method is a core component of graph-based resource traversal, responsible for:
        - Fetching child resources based on parent context
        - Implementing caching and scope-based retrieval
        - Providing detailed logging and performance tracking

        Key Processing Steps:
        1. Retrieve resources using provided parameters
        2. Apply caching mechanism
        3. Log detailed retrieval information
        4. Handle various resource retrieval scenarios

        Args:
            id_: Optional resource identifier(s)
            resource_type: Type of resources to retrieve
            parent_ids: List of parent resource identifiers
            parent_resource_type: Type of parent resources
            parameters: Optional additional search parameters
            path: Optional path for resource retrieval
            cache: Request cache for optimizing resource retrieval
            scope_parser: Scope-based access control parser
            logger: Optional logger for debugging
            id_search_unsupported_resources: List of resources with limited ID search

        Returns:
            FhirGetResponse containing retrieved child resources
        """
        # Retrieve resources using async method with parameters
        (
            child_response,  # Retrieved child resources
            cache_hits,  # Number of cache hits during retrieval
        ) = await self._get_resources_by_parameters_async(
            # Resource type to retrieve
            resource_type=resource_type,
            # Resource identifiers
            id_=id_,
            # Additional search parameters
            parameters=parameters,
            # Caching mechanism
            cache=cache,
            # Scope-based access control
            scope_parser=scope_parser,
            # Optional logger
            logger=logger,
            # Track resources with limited ID search
            id_search_unsupported_resources=id_search_unsupported_resources,
            add_cached_bundles_to_result=add_cached_bundles_to_result,
            max_concurrent_tasks=max_concurrent_tasks,
        )

        # Log detailed retrieval information if logger is available
        if logger:
            logger.info(
                # Construct a detailed log message with retrieval context
                "Received child resources"
                + f" from parent {parent_resource_type}/{parent_ids}"
                + f" path:[{path}]. id_:{id_}. resource_type:{resource_type}"
                + f", count:{len(child_response.get_resource_type_and_ids())}"
                + f", cached:{cache_hits}"
                + f", {','.join(child_response.get_resource_type_and_ids())}"
            )

        # Return the retrieved child resources
        return child_response

    async def _fetch_child_groups_concurrently(
        self,
        *,
        batches: list[dict[str, Any]],
        max_concurrent_tasks: int | None,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Fetches every batch assembled by _process_target_async's three
        branches concurrently (bounded by max_concurrent_tasks) instead of
        awaiting each batch's fetch before assembling the next. Each batch
        dict is the exact kwargs for one _process_child_group() call. Batches
        are independent — each is its own group of parent ids/refs — so
        there is no ordering requirement between them (unlike
        _get_resources_by_id_one_by_one_async(), which merges its per-id
        fetches into a single response and does care about order).
        """
        if not batches:
            return

        async def _fetch_one_batch(
            *,
            context: ParallelFunctionContext,
            row: dict[str, Any],
            parameters: None,
            additional_parameters: dict[str, Any] | None,
        ) -> FhirGetResponse:
            return await self._process_child_group(**row)

        async for child_response in AsyncParallelProcessor(
            name="_process_target_async_child_group",
            max_concurrent_tasks=max_concurrent_tasks,
        ).process_rows_in_parallel(
            rows=batches,
            process_row_fn=_fetch_one_batch,
            parameters=None,
        ):
            yield child_response

    async def _process_target_async(
        self,
        *,
        target: GraphDefinitionTarget,
        path: str | None,
        parent_bundle_entries: FhirBundleEntryList | None,
        logger: Logger | None,
        cache: RequestCache,
        scope_parser: FhirScopeParser,
        parent_link_map: list[tuple[list[GraphDefinitionLink], list[FhirBundleEntry]]],
        request_size: int,
        max_query_chars: int | None = None,
        id_search_unsupported_resources: list[str],
        add_cached_bundles_to_result: bool = True,
        ifModifiedSince: datetime | None = None,
        max_concurrent_tasks: int | None = None,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Process a GraphDefinition target


        :param target: target to process
        :param path: path to process
        :param parent_bundle_entries: list of parent bundle entry
        :param logger: logger to use
        :param cache: cache to use
        :param scope_parser: scope parser to use
        :param add_cached_bundles_to_result: whether to add cached bundles to result
        :param request_size: number of resources to request at once
        :param id_search_unsupported_resources: list of resources that do not support id search
        :param ifModifiedSince: ifModifiedSince to use
        :param max_concurrent_tasks: maximum number of batches to fetch concurrently. If None,
                                       there is no limit. If 1, batches are fetched sequentially
                                       (this method's pre-existing behavior).
        :return: list of FhirGetResponse objects
        """
        children: list[FhirBundleEntry] = []
        target_type: str | None = target.type_
        assert target_type
        parent_resource_type: str = ""
        parent_ids: list[str] = []

        if self._logger:
            self._logger.debug(
                f"Processing target: {target_type} "
                f"from parent {parent_resource_type}/{parent_ids}"
                f" path:[{path}]"
                f"params: {target.params}"
            )

        # Each element is the exact kwargs for one _process_child_group()
        # call. Assembling this list first (no I/O — just bundle-entry
        # bookkeeping) and fetching every batch concurrently afterward via
        # _fetch_child_groups_concurrently, instead of awaiting each batch's
        # fetch before assembling the next, is what lets N independent
        # batches for one target become N requests in flight instead of N
        # sequential round trips.
        child_group_batches: list[dict[str, Any]] = []

        # Tracks every child id assigned to a batch so far, across ALL
        # batches for this target (not just the batch currently being
        # filled) — distinct from a batch's own child_ids, which is reset
        # once it fills. Without this, the same child id referenced by two
        # different parents (e.g. two Encounters naming the same
        # Practitioner) can land in two separate batches once request_size
        # rolls over, and since those batches are now fetched concurrently
        # rather than sequentially, both would race to fetch — and cache —
        # the same id at once instead of the second one finding it already
        # cached (the sequential code's behavior). Deduplicating up front
        # keeps every id in exactly one batch, which is strictly fewer
        # requests than before as well as concurrency-safe.
        seen_child_ids: set[str] = set()

        def over_query_budget(ids: list[str]) -> bool:
            """True when more than one id is batched and their comma-joined list passes max_query_chars.

            A single id is never split, so an id longer than the budget is still sent on its own.
            """
            return bool(max_query_chars) and len(ids) > 1 and len(",".join(ids)) > cast(int, max_query_chars)

        def child_batch(ids: list[str], batch_parent_ids: list[str]) -> dict[str, Any]:
            return {
                "resource_type": target_type,
                "id_": ids,
                "parent_ids": batch_parent_ids,
                "parent_resource_type": parent_resource_type,
                "path": path,
                "cache": cache,
                "scope_parser": scope_parser,
                "logger": logger,
                "id_search_unsupported_resources": id_search_unsupported_resources,
                "add_cached_bundles_to_result": add_cached_bundles_to_result,
                "max_concurrent_tasks": max_concurrent_tasks,
            }

        # forward link and iterate over list
        if path and "[x]" in path and parent_bundle_entries:
            child_ids = []
            for parent_bundle_entry in parent_bundle_entries:
                parent_resource = parent_bundle_entry.resource
                # raw_dict() reads the stored dict without copying it; dict() would re-serialize and
                # re-parse the whole parent once per link target. Only reference strings are read here,
                # and the empty or non-dict values that dict() would have stripped are skipped below.
                references: list[Any] | dict[str, Any] | str | None = (
                    DictionaryParser.get_nested_property(parent_resource.raw_dict(), path) if parent_resource else None
                )
                # remove null references
                if references and isinstance(references, list):
                    references = [r for r in references if r is not None]
                elif references is not None:
                    # `[x]` is a no-op on a non-repeating (0..1) element, so get_nested_property
                    # hands back a bare value instead of a list.  Wrap it so the loop below
                    # iterates the value itself rather than its characters (str) or keys (dict).
                    references = [references]

                if parent_resource and references and target_type:
                    parent_resource_type = parent_resource.get("resourceType", "")
                    parent_ids.append(parent_resource.get("id", ""))
                    for r in references:
                        reference_id = None
                        # TODO: consider removing assumption of "reference" and require as part of path instead
                        if isinstance(r, dict) and "reference" in r:
                            reference_id = r["reference"]
                        elif isinstance(r, str) and r.startswith("Binary/"):
                            reference_id = r
                        if reference_id:
                            reference_parts = reference_id.split("/")
                            if target_type in reference_parts:
                                if reference_parts[-1] and reference_parts[-1] not in seen_child_ids:
                                    child_ids.append(reference_parts[-1])
                                    seen_child_ids.add(reference_parts[-1])
                                # If we receive a reference like "example.com/Procedure/1234/"
                                elif (
                                    len(reference_parts) > 2
                                    and reference_parts[-2]
                                    and reference_parts[-2] not in seen_child_ids
                                ):
                                    child_ids.append(reference_parts[-2])
                                    seen_child_ids.add(reference_parts[-2])
                        if over_query_budget(child_ids):
                            # The id just added pushed the list past max_query_chars: send the
                            # batch without it and start the next batch with it.
                            overflow_id = child_ids.pop()
                            child_group_batches.append(child_batch(child_ids, parent_ids))
                            child_ids = [overflow_id]
                            parent_ids = parent_ids[-1:]
                        if request_size and len(child_ids) == request_size:
                            child_group_batches.append(
                                {
                                    "resource_type": target_type,
                                    "id_": child_ids,
                                    "parent_ids": parent_ids,
                                    "parent_resource_type": parent_resource_type,
                                    "path": path,
                                    "cache": cache,
                                    "scope_parser": scope_parser,
                                    "logger": logger,
                                    "id_search_unsupported_resources": id_search_unsupported_resources,
                                    "add_cached_bundles_to_result": add_cached_bundles_to_result,
                                    "max_concurrent_tasks": max_concurrent_tasks,
                                }
                            )
                            child_ids = []
                            parent_ids = []
            if child_ids:
                child_group_batches.append(
                    {
                        "resource_type": target_type,
                        "id_": child_ids,
                        "parent_ids": parent_ids,
                        "parent_resource_type": parent_resource_type,
                        "path": path,
                        "cache": cache,
                        "scope_parser": scope_parser,
                        "logger": logger,
                        "id_search_unsupported_resources": id_search_unsupported_resources,
                        "add_cached_bundles_to_result": add_cached_bundles_to_result,
                        "max_concurrent_tasks": max_concurrent_tasks,
                    }
                )
        elif path and parent_bundle_entries and target_type:
            child_ids = []
            for parent_bundle_entry in parent_bundle_entries:
                parent_resource = parent_bundle_entry.resource
                if parent_resource is not None:
                    with parent_resource.transaction():
                        reference = parent_resource.get(path, None)
                        if reference is not None and "reference" in reference:
                            parent_ids.append(parent_resource.get("id", ""))
                            parent_resource_type = parent_resource.get("resourceType", "")
                            # noinspection PyUnresolvedReferences
                            reference_id = reference["reference"]
                            reference_parts = reference_id.split("/")
                            if target_type in reference_parts:
                                if reference_parts[-1] and reference_parts[-1] not in seen_child_ids:
                                    child_ids.append(reference_parts[-1])
                                    seen_child_ids.add(reference_parts[-1])
                                # If we receive a reference like "example.com/Procedure/1234/"
                                elif (
                                    len(reference_parts) > 2
                                    and reference_parts[-2]
                                    and reference_parts[-2] not in seen_child_ids
                                ):
                                    child_ids.append(reference_parts[-2])
                                    seen_child_ids.add(reference_parts[-2])
                            if over_query_budget(child_ids):
                                # The id just added pushed the list past max_query_chars: send the
                                # batch without it and start the next batch with it.
                                overflow_id = child_ids.pop()
                                child_group_batches.append(child_batch(child_ids, parent_ids))
                                child_ids = [overflow_id]
                                parent_ids = parent_ids[-1:]
                            if request_size and len(child_ids) == request_size:
                                child_group_batches.append(
                                    {
                                        "resource_type": target_type,
                                        "id_": child_ids,
                                        "parent_ids": parent_ids,
                                        "parent_resource_type": parent_resource_type,
                                        "path": path,
                                        "cache": cache,
                                        "scope_parser": scope_parser,
                                        "logger": logger,
                                        "id_search_unsupported_resources": id_search_unsupported_resources,
                                        "add_cached_bundles_to_result": add_cached_bundles_to_result,
                                        "max_concurrent_tasks": max_concurrent_tasks,
                                    }
                                )
                                child_ids = []
                                parent_ids = []
            if child_ids:
                child_group_batches.append(
                    {
                        "resource_type": target_type,
                        "id_": child_ids,
                        "parent_ids": parent_ids,
                        "parent_resource_type": parent_resource_type,
                        "path": path,
                        "cache": cache,
                        "scope_parser": scope_parser,
                        "logger": logger,
                        "id_search_unsupported_resources": id_search_unsupported_resources,
                        "add_cached_bundles_to_result": add_cached_bundles_to_result,
                        "max_concurrent_tasks": max_concurrent_tasks,
                    }
                )

        elif target.params:  # reverse path
            # for a reverse link, get the ids of the current resource, put in a view and
            # add a stage to get that
            param_list: list[str] = target.params.split("&")
            ref_param = [p for p in param_list if p.endswith("{ref}")][0]
            # replace any parameters with {ifModifiedSince} or {ifModifiedSinceDateTime} with the actual value
            if ifModifiedSince:
                if_modified_since_date: datetime = ifModifiedSince
                # if ifModifiedSince is missing timezone then set it to utc
                if if_modified_since_date.tzinfo is None:
                    if_modified_since_date = ifModifiedSince.replace(tzinfo=UTC)
                else:
                    if_modified_since_date = ifModifiedSince.astimezone(UTC)
                # convert to isoformat
                if_modified_since_isoformat = quote(if_modified_since_date.date().isoformat())
                # {ifModifiedSinceDateTime} is the same UTC day at midnight as a full instant
                # (2023-10-01T00:00:00Z), for servers that reject a date without a time on a search
                # parameter, e.g. Cerner Encounter's date returns 400 "date: must have a time"
                if_modified_since_datetime_isoformat = quote(f"{if_modified_since_date.date().isoformat()}T00:00:00Z")
                param_list = [
                    p.replace("{ifModifiedSinceDateTime}", if_modified_since_datetime_isoformat).replace(
                        "{ifModifiedSince}", if_modified_since_isoformat
                    )
                    for p in param_list
                ]
            else:
                # remove any parameters with {ifModifiedSince} or {ifModifiedSinceDateTime}
                param_list = [
                    p for p in param_list if not p.endswith(("{ifModifiedSince}", "{ifModifiedSinceDateTime}"))
                ]
            # now get all the parameters that are not {ref}
            additional_parameters = [p for p in param_list if not p.endswith("{ref}")]
            # get the property name of the ref parameter
            property_name: str = ref_param.split("=")[0]
            # Same reasoning as seen_child_ids above, applied to the ids
            # being batched into this reverse link's own {ref}=a,b,c query
            # parameter: without a target-wide (not just current-batch) seen
            # set, a duplicate parent id split across two request_size
            # batches would let two concurrently-fetched batches issue the
            # exact same query.
            seen_parent_ids: set[str] = set()
            if parent_bundle_entries and property_name and target_type:
                for parent_bundle_entry in parent_bundle_entries:
                    parent_resource = parent_bundle_entry.resource
                    if parent_resource:
                        parent_id = quote(parent_resource.get("id", ""))
                        parent_resource_type = parent_resource.get("resourceType", "")
                        if parent_id and parent_id not in seen_parent_ids:
                            parent_ids.append(parent_id)
                            seen_parent_ids.add(parent_id)
                    if over_query_budget(parent_ids):
                        overflow_id = parent_ids.pop()
                        child_group_batches.append(
                            {
                                "resource_type": target_type,
                                "parent_ids": parent_ids,
                                "parent_resource_type": parent_resource_type,
                                "parameters": [f"{property_name}={','.join(parent_ids)}"] + additional_parameters,
                                "path": path,
                                "cache": cache,
                                "scope_parser": scope_parser,
                                "logger": logger,
                                "id_search_unsupported_resources": id_search_unsupported_resources,
                                "add_cached_bundles_to_result": add_cached_bundles_to_result,
                                "max_concurrent_tasks": max_concurrent_tasks,
                            }
                        )
                        parent_ids = [overflow_id]
                    if request_size and len(parent_ids) == request_size:
                        request_parameters = [f"{property_name}={','.join(parent_ids)}"] + additional_parameters
                        child_group_batches.append(
                            {
                                "resource_type": target_type,
                                "parent_ids": parent_ids,
                                "parent_resource_type": parent_resource_type,
                                "parameters": request_parameters,
                                "path": path,
                                "cache": cache,
                                "scope_parser": scope_parser,
                                "logger": logger,
                                "id_search_unsupported_resources": id_search_unsupported_resources,
                                "add_cached_bundles_to_result": add_cached_bundles_to_result,
                                "max_concurrent_tasks": max_concurrent_tasks,
                            }
                        )
                        parent_ids = []
                if parent_ids:
                    request_parameters = [f"{property_name}={','.join(parent_ids)}"] + additional_parameters
                    child_group_batches.append(
                        {
                            "resource_type": target_type,
                            "parent_ids": parent_ids,
                            "parent_resource_type": parent_resource_type,
                            "parameters": request_parameters,
                            "path": path,
                            "cache": cache,
                            "scope_parser": scope_parser,
                            "logger": logger,
                            "id_search_unsupported_resources": id_search_unsupported_resources,
                            "add_cached_bundles_to_result": add_cached_bundles_to_result,
                            "max_concurrent_tasks": max_concurrent_tasks,
                        }
                    )

        async for child_response in self._fetch_child_groups_concurrently(
            batches=child_group_batches, max_concurrent_tasks=max_concurrent_tasks
        ):
            yield child_response
            children.extend(child_response.get_bundle_entries())

        if target.link:
            parent_link_map.append((target.link, children))

    @staticmethod
    async def _cache_forbidden_ids_async(
        *, resource_type: str, ids: list[str], cache: RequestCache, logger: Logger | None
    ) -> None:
        """Caches each id as 403 so later references to it are answered from the cache instead of the server."""
        for forbidden_id in ids:
            cache_updated = await cache.add_async(
                resource_type=resource_type,
                resource_id=forbidden_id,
                bundle_entry=None,
                status=403,
                last_modified=datetime.now(UTC),
                etag=None,
                from_input_cache=False,
                raw_hash="",
            )
            if cache_updated and logger:
                logger.debug(f"Inserted 403 for {resource_type}/{forbidden_id} into cache (ByParam)")

    async def _get_resources_by_id_one_by_one_async(
        self,
        *,
        resource_type: str,
        ids: list[str],
        cache: RequestCache,
        additional_parameters: list[str] | None,
        logger: Logger | None,
        compare_hash: bool = True,
        max_concurrent_tasks: int | None = None,
    ) -> FhirGetResponse | None:
        # Renamed so the nested fetch function below (whose signature must match
        # the ParallelFunction protocol's own `additional_parameters` keyword,
        # a dict of framework kwargs unrelated to this method's FHIR query
        # parameters) doesn't shadow it.
        fhir_query_parameters = additional_parameters

        non_cached_id_list: list[str] = []

        # first check to see if we can find these in the cache
        if ids:
            for resource_id in ids:
                cache_entry: RequestCacheEntry | None = await cache.get_async(
                    resource_type=resource_type, resource_id=resource_id
                )
                if cache_entry:
                    if logger:
                        logger.info(f"{cache_entry.status} Returning {resource_type}/{resource_id} from cache (1by1)")
                else:
                    if logger:
                        logger.info(f"Cache entry not found for {resource_type}/{resource_id} (1by1)")
                    non_cached_id_list.append(resource_id)

        if not non_cached_id_list:
            return None

        async def _cache_one_by_one_success_entry_async(
            *, single_id: str, result2: FhirGetResponse, entry: FhirBundleEntry
        ) -> None:
            cache_updated = await cache.add_async(
                resource_type=resource_type,
                resource_id=single_id,
                bundle_entry=result2.get_bundle_entries()[0],
                status=result2.status,
                last_modified=result2.lastModified,
                etag=result2.etag,
                from_input_cache=False,
                raw_hash=ResourceHash().hash_value(stable_resource_hash_input(entry._resource))
                if compare_hash and _cache_keeps_entries(cache) and entry._resource
                else "",
            )
            if cache_updated and logger:
                logger.info(f"Inserted {resource_type}/{single_id} into cache (1by1)")

        async def _cache_one_by_one_result_async(*, single_id: str, result2: FhirGetResponse) -> None:
            if result2.successful:
                for entry in result2.get_bundle_entries():
                    await _cache_one_by_one_success_entry_async(single_id=single_id, result2=result2, entry=entry)
            else:
                cache_updated = await cache.add_async(
                    resource_type=resource_type,
                    resource_id=single_id,
                    bundle_entry=None,
                    status=result2.status,
                    last_modified=result2.lastModified,
                    etag=result2.etag,
                    from_input_cache=False,
                    raw_hash="",
                )
                if cache_updated and logger:
                    logger.info(f"Inserted {result2.status} for {resource_type}/{single_id} into cache (1by1)")

        async def _fetch_and_cache_one_id(
            *,
            context: ParallelFunctionContext,
            row: str,
            parameters: None,
            additional_parameters: dict[str, Any] | None,
        ) -> FhirGetResponse | None:
            single_id = row
            result_for_id: FhirGetResponse | None = None
            result2: FhirGetResponse
            async for result2 in self._get_with_session_async(
                page_number=None,
                ids=[single_id],
                additional_parameters=fhir_query_parameters,
                id_above=None,
                fn_handle_streaming_chunk=None,
                resource_type=resource_type,
            ):
                if result2.resource_type == "OperationOutcome":
                    result2 = FhirGetErrorResponse.from_response(other_response=result2)
                result_for_id = result_for_id.append(result2) if result_for_id else result2
                await _cache_one_by_one_result_async(single_id=single_id, result2=result2)
            if (
                result_for_id is not None
                and result_for_id.successful
                and await cache.peek_async(resource_type=resource_type, resource_id=single_id) is None
            ):
                # fetched successfully but the response held no resource: the id does not exist
                cache_updated = await cache.add_async(
                    resource_type=resource_type,
                    resource_id=single_id,
                    bundle_entry=None,
                    status=404,
                    last_modified=datetime.now(UTC),
                    etag=None,
                    from_input_cache=False,
                    raw_hash="",
                )
                if cache_updated and logger:
                    logger.info(f"Inserted 404 for {resource_type}/{single_id} into cache (1by1)")
            return result_for_id

        # Fetch every non-cached id concurrently (bounded by max_concurrent_tasks)
        # instead of one HTTP round trip at a time — this is the fallback path
        # used whenever the server doesn't support batch ?_id=a,b search for
        # resource_type, so it can otherwise dominate wall-clock time for a
        # population-level fetch. Results arrive in completion order, not
        # request order, so they're collected by id here and merged back in
        # `ids`' original order below — result.status/.successful must keep
        # reflecting the first id in that order, not whichever request happens
        # to finish first, matching this method's pre-existing behavior.
        results_by_id: dict[str, FhirGetResponse | None] = {}
        context: ParallelFunctionContext
        fetched: FhirGetResponse | None
        async for context, fetched in AsyncParallelProcessor(  # type: ignore[misc]
            name="_get_resources_by_id_one_by_one_async",
            max_concurrent_tasks=max_concurrent_tasks,
        ).process_rows_in_parallel(
            rows=non_cached_id_list,
            process_row_fn=_fetch_and_cache_one_id,
            parameters=None,
            yield_context=True,
        ):
            results_by_id[non_cached_id_list[context.task_index]] = fetched

        result: FhirGetResponse | None = None
        for single_id in non_cached_id_list:
            fetched = results_by_id.get(single_id)
            if fetched is None:
                continue
            result = result.append(fetched) if result else fetched
        return result

    async def _get_resources_by_parameters_async(
        self,
        *,
        id_: list[str] | str | None = None,
        resource_type: str,
        parameters: list[str] | None = None,
        cache: RequestCache,
        scope_parser: FhirScopeParser,
        logger: Logger | None,
        id_search_unsupported_resources: list[str],
        add_cached_bundles_to_result: bool = True,
        compare_hash: bool = True,
        max_concurrent_tasks: int | None = None,
    ) -> tuple[FhirGetResponse, int]:
        assert resource_type
        if not scope_parser.scope_allows(resource_type=resource_type):
            if logger:
                logger.debug(f"Skipping resource {resource_type} due to scope")
            return (
                FhirGetResponseFactory.create(
                    request_id=None,
                    url="",
                    id_=None,
                    resource_type=resource_type,
                    response_text="",
                    response_headers=None,
                    status=200,
                    access_token=self._access_token,
                    next_url=None,
                    total_count=0,
                    extra_context_to_return=None,
                    error=None,
                    results_by_url=[],
                    storage_mode=self._storage_mode,
                    byte_identical_json=self._byte_identical_json,
                    create_operation_outcome_for_error=self._create_operation_outcome_for_error,
                ),
                0,
            )

        id_list: list[str] | None
        if id_ and not isinstance(id_, list):
            id_list = [id_]
        else:
            id_list = cast(list[str] | None, id_)

        non_cached_id_list: list[str] = []
        # get any cached resources
        if id_list:
            for resource_id in id_list:
                cache_entry: RequestCacheEntry | None = await cache.get_async(
                    resource_type=resource_type, resource_id=resource_id
                )
                if cache_entry:
                    # if there is an entry then it means we tried to get it in the past
                    # so don't get it again whether we were successful or not
                    if logger:
                        logger.info(
                            f"{cache_entry.status} Returning {resource_type}/{resource_id} from cache (ByParam)"
                        )
                else:
                    if logger:
                        logger.info(f"Cache entry not found for {resource_type}/{resource_id} (ByParam)")
                    non_cached_id_list.append(resource_id)
        all_result: FhirGetResponse | None = None
        # ids the server refused (403) both as a batch and when probed alone; already cached as 403
        forbidden_id_list: list[str] = []
        # either we have non-cached ids or this is a query without id but has other parameters
        if (
            (len(non_cached_id_list) > 1 and resource_type.lower() not in id_search_unsupported_resources)
            or len(non_cached_id_list) == 1
            or not id_
        ):
            # call the server to get the resources
            result1: FhirGetResponse
            result: FhirGetResponse | None
            async for result1 in self._get_with_session_async(
                page_number=None,
                ids=non_cached_id_list,
                additional_parameters=parameters,
                id_above=None,
                fn_handle_streaming_chunk=None,
                resource_type=resource_type,
            ):
                result = result1
                # A 403 on ?_id=a,b,c can mean the token may not read this resource type at all,
                # or that only some of the ids are forbidden. Read the first id on its own to tell
                # the two apart before paying for one request per id.
                probe_result: FhirGetResponse | None = None
                if result and result.status == 403 and len(non_cached_id_list) > 1:
                    probe_result = await self._get_resources_by_id_one_by_one_async(
                        resource_type=resource_type,
                        ids=non_cached_id_list[:1],
                        additional_parameters=parameters,
                        cache=cache,
                        logger=logger,
                        compare_hash=compare_hash,
                        max_concurrent_tasks=max_concurrent_tasks,
                    )
                if probe_result is not None and probe_result.status == 403:
                    # Forbidden on its own too: reading the rest one by one would only return more
                    # 403s. Keep the batch's 403 as the result so callers still see the denial, and
                    # don't mark the type as unsupporting _id, since the server rejected the token,
                    # not the search.
                    await self._cache_forbidden_ids_async(
                        resource_type=resource_type, ids=non_cached_id_list[1:], cache=cache, logger=logger
                    )
                    forbidden_id_list.extend(non_cached_id_list)
                    if logger:
                        logger.info(
                            f"403 for {resource_type} on a batch of {len(non_cached_id_list)} ids and on the"
                            f" first id alone for url {self._url}; not fetching the rest one by one"
                        )
                # if we got a failure then check if we can get it one by one
                elif (not result or result.status != 200) and len(non_cached_id_list) > 1:
                    if result:
                        if resource_type.lower() not in id_search_unsupported_resources:
                            id_search_unsupported_resources.append(resource_type.lower())
                        if logger:
                            logger.info(
                                f"_id is not supported for resource_type={resource_type} for url {self._url}"
                                f" Fetching one by one ids: {non_cached_id_list}"
                            )
                    # For some resources if search by _id doesn't work then fetch one by one.
                    # An id already read by the probe above is in the cache, so it is skipped here
                    # and its response is put back in front.
                    result = await self._get_resources_by_id_one_by_one_async(
                        resource_type=resource_type,
                        ids=non_cached_id_list,
                        additional_parameters=parameters,
                        cache=cache,
                        logger=logger,
                        compare_hash=compare_hash,
                        max_concurrent_tasks=max_concurrent_tasks,
                    )
                    if probe_result is not None:
                        result = probe_result.append(result) if result else probe_result
                else:
                    if logger:
                        logger.info(f"Fetched {resource_type} resources using _id for url {self._url}")
                if result:
                    if result.resource_type == "OperationOutcome":
                        result = FhirGetErrorResponse.from_response(other_response=result)

                    if not id_:
                        # remove entries that we have in the cache
                        await result.remove_entries_in_cache_async(
                            request_cache=cache, compare_hash=compare_hash, logger=logger
                        )

                    # append to the response
                    if all_result:
                        all_result = all_result.append(result)
                    else:
                        all_result = result
        # If non_cached_id_list is not empty and resource_type does not support ?_id search then fetch it one by one
        elif len(non_cached_id_list):
            all_result = await self._get_resources_by_id_one_by_one_async(
                resource_type=resource_type,
                ids=non_cached_id_list,
                additional_parameters=parameters,
                cache=cache,
                logger=logger,
                compare_hash=compare_hash,
                max_concurrent_tasks=max_concurrent_tasks,
            )

        # This list tracks the non-cached ids that were found
        found_non_cached_id_list: list[str] = []
        # Cache the fetched entries
        if all_result:
            non_cached_bundle_entry: FhirBundleEntry
            for non_cached_bundle_entry in all_result.get_bundle_entries():
                if non_cached_bundle_entry.resource:
                    non_cached_resource: FhirResource = non_cached_bundle_entry.resource
                    non_cached_resource_id: str | None = non_cached_resource.get("id")
                    if non_cached_resource_id:
                        cache_updated = await cache.add_async(
                            resource_type=resource_type,
                            resource_id=non_cached_resource_id,
                            bundle_entry=non_cached_bundle_entry,
                            status=(
                                int(non_cached_bundle_entry.response.status)
                                if non_cached_bundle_entry.response
                                else 200
                            ),
                            last_modified=(
                                non_cached_bundle_entry.response.lastModified
                                if non_cached_bundle_entry.response
                                else None
                            ),
                            etag=(non_cached_bundle_entry.response.etag if non_cached_bundle_entry.response else None),
                            from_input_cache=False,
                            raw_hash=ResourceHash().hash_value(
                                stable_resource_hash_input(non_cached_bundle_entry.resource)
                            )
                            if compare_hash and _cache_keeps_entries(cache)
                            else "",
                        )
                        if cache_updated and logger:
                            logger.debug(f"Inserted {resource_type}/{non_cached_resource_id} into cache (ByParam)")
                        found_non_cached_id_list.append(non_cached_resource_id)

        # now add all the non-cached ids that were NOT found to the cache too so we don't look for them again.
        # 404 is recorded only when the fetch succeeded and the id was absent; a failed fetch records its
        # own status so callers can tell the two apart. Ids fetched one by one were each recorded with
        # their own outcome above and are left as they are; the aggregate status is only used for ids
        # covered by a single request.
        fetch_failed: bool = all_result is not None and not all_result.successful
        for non_cached_id in non_cached_id_list:
            if non_cached_id in found_non_cached_id_list or non_cached_id in forbidden_id_list:
                continue
            existing_entry: RequestCacheEntry | None = await cache.peek_async(
                resource_type=resource_type, resource_id=non_cached_id
            )
            if existing_entry is not None and not existing_entry.from_input_cache:
                continue
            not_found_status: int = all_result.status if fetch_failed and all_result else 404
            cache_updated = await cache.add_async(
                resource_type=resource_type,
                resource_id=non_cached_id,
                bundle_entry=None,
                status=not_found_status,
                last_modified=datetime.now(UTC),
                etag=None,
                from_input_cache=False,
                raw_hash="",
            )
            if cache_updated and logger:
                logger.info(f"Inserted {not_found_status} for {resource_type}/{non_cached_id} into cache (ByParam)")

        bundle_response: FhirGetBundleResponse = (
            FhirGetBundleResponse.from_response(other_response=all_result)
            if all_result
            else FhirGetBundleResponse.from_response(
                FhirGetErrorResponse(
                    request_id=None,
                    url="",
                    id_=non_cached_id_list,
                    resource_type=resource_type,
                    response_text="",
                    response_headers=None,
                    status=404,
                    access_token=self._access_token,
                    next_url=None,
                    total_count=0,
                    extra_context_to_return=None,
                    error=None,
                    results_by_url=[],
                    storage_mode=self._storage_mode,
                    byte_identical_json=self._byte_identical_json,
                    create_operation_outcome_for_error=self._create_operation_outcome_for_error,
                )
            )
            if non_cached_id_list
            else FhirGetBundleResponse(
                request_id=None,
                url="",
                id_=None,
                resource_type=resource_type,
                response_text="",
                response_headers=None,
                status=200,
                access_token=self._access_token,
                next_url=None,
                total_count=0,
                extra_context_to_return=None,
                error=None,
                results_by_url=[],
                storage_mode=self._storage_mode,
                byte_identical_json=self._byte_identical_json,
            )
        )
        return bundle_response, cache.cache_hits

    # noinspection PyPep8Naming
    async def simulate_graph_async(
        self,
        *,
        id_: list[str] | str,
        graph_json: dict[str, Any],
        contained: bool,
        separate_bundle_resources: bool = False,
        restrict_to_scope: str | None = None,
        restrict_to_resources: list[str] | None = None,
        restrict_to_capability_statement: str | None = None,
        retrieve_and_restrict_to_capability_statement: bool | None = None,
        ifModifiedSince: datetime | None = None,
        eTag: str | None = None,
        request_size: int | None = 1,
        max_query_chars: int | None = None,
        max_concurrent_tasks: int | None = 1,
        sort_resources: bool | None = False,
        add_cached_bundles_to_result: bool = True,
        input_cache: RequestCache | None = None,
        compare_hash: bool = True,
        append_without_duplicate_removal: bool = False,
        on_resource_type_completed: (Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None) = None,
        on_resource_type_started: (Callable[[ResourceTypeStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_started: (Callable[[GraphRetrievalStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_completed: (Callable[[GraphRetrievalCompletedEvent], Awaitable[None]] | None) = None,
        client_person_id: str = "",
        connection_name: str = "",
        continue_on_resource_type_error: bool = False,
    ) -> FhirGetResponse:
        """
        Simulates the $graph query on the FHIR server


        :param separate_bundle_resources:
        :param id_: single id or list of ids (ids can be comma separated too)
        :param graph_json: definition of a graph to execute
        :param contained: whether we should return the related resources as top level list or nest them inside their
                            parent resources in a contained property
        :param restrict_to_scope: Optional scope to restrict to
        :param restrict_to_resources: Optional list of resources to restrict to
        :param restrict_to_capability_statement: Optional capability statement to restrict to
        :param retrieve_and_restrict_to_capability_statement: Optional capability statement to retrieve and restrict to
        :param ifModifiedSince: Optional datetime to use for If-Modified-Since header
        :param eTag: Optional ETag to use for If-None-Match header
        :param request_size: Optional Count of resources to request in one request
        :param max_query_chars: Optional cap on the characters of the comma-joined id list in one batched
                                request (``_id=a,b,c`` or ``{ref}=a,b,c``), so id-heavy types stay under the
                                server's URL limit. None means only request_size limits a batch.
        :param max_concurrent_tasks: Optional number of concurrent tasks.  If 1 then the tasks are processed sequentially.
        :param sort_resources: Optional flag to sort resources
        :param add_cached_bundles_to_result: Optional flag to add cached bundles to result
        :param input_cache: Optional cache to use for input
        :param compare_hash: Optional flag to compare hash of the resources
        :param on_resource_type_completed: Optional async callback invoked once the start
                                             resource has been retrieved, and again each
                                             time one graph link's resources have been
                                             fully retrieved. Fires with a
                                             ResourceTypeCompletionEvent. Defaults to None
                                             (no-op, zero behavior change).
        :param on_resource_type_started: Optional async callback invoked once per graph
                                           link (or the start resource) right before that
                                           link's resources begin retrieving. Fires with a
                                           ResourceTypeStartedEvent. Defaults to None (no-op,
                                           zero behavior change).
        :param on_graph_retrieval_started: Optional async callback invoked exactly once,
                                             before the start resource is fetched. Fires with
                                             a GraphRetrievalStartedEvent. Defaults to None
                                             (no-op, zero behavior change).
        :param on_graph_retrieval_completed: Optional async callback invoked exactly once,
                                               after the traversal finishes retrieving every
                                               resource (including the zero-results early
                                               return), and also on an exception. Fires with
                                               a GraphRetrievalCompletedEvent. Defaults to
                                               None (no-op, zero behavior change).
        :param client_person_id: Optional caller-supplied, opaque identifier for the
                                    person this call belongs to. Not interpreted by this
                                    SDK — echoed back on every fired event. Defaults to "".
        :param connection_name: Optional caller-supplied, opaque display name for the
                                   connection this call belongs to. Not interpreted by
                                   this SDK — echoed back on every fired event. Defaults
                                   to "".
        :param continue_on_resource_type_error: Optional flag (default False, preserving
                                                   today's exact behavior). When True, a
                                                   link's own fetch failure fires
                                                   on_resource_type_completed with
                                                   outcome="error" and the traversal
                                                   continues to the next link instead of
                                                   re-raising. A raised start-resource
                                                   fetch failure is always fatal,
                                                   regardless of this flag; a returned-
                                                   not-raised non-404 HTTP error status is
                                                   reported as outcome="error" but does
                                                   not abort the traversal (pre-existing
                                                   behavior, unchanged by this flag).
        :return: FhirGetResponse
        """
        if contained:
            if not self._additional_parameters:
                self.additional_parameters([])
            assert self._additional_parameters is not None
            self._additional_parameters.append("contained=true")

        result: FhirGetResponse | None = await FhirGetResponse.from_async_generator(
            self.process_simulate_graph_async(
                id_=id_,
                graph_json=graph_json,
                contained=contained,
                separate_bundle_resources=separate_bundle_resources,
                restrict_to_scope=restrict_to_scope,
                restrict_to_resources=restrict_to_resources,
                restrict_to_capability_statement=restrict_to_capability_statement,
                retrieve_and_restrict_to_capability_statement=retrieve_and_restrict_to_capability_statement,
                ifModifiedSince=ifModifiedSince,
                eTag=eTag,
                url=self._url,
                expand_fhir_bundle=self._expand_fhir_bundle,
                logger=self._logger,
                auth_scopes=self._auth_scopes,
                request_size=request_size,
                max_query_chars=max_query_chars,
                max_concurrent_tasks=max_concurrent_tasks,
                sort_resources=sort_resources,
                add_cached_bundles_to_result=add_cached_bundles_to_result,
                input_cache=input_cache,
                compare_hash=compare_hash,
                append_without_duplicate_removal=append_without_duplicate_removal,
                on_resource_type_completed=on_resource_type_completed,
                on_resource_type_started=on_resource_type_started,
                on_graph_retrieval_started=on_graph_retrieval_started,
                on_graph_retrieval_completed=on_graph_retrieval_completed,
                client_person_id=client_person_id,
                connection_name=connection_name,
                continue_on_resource_type_error=continue_on_resource_type_error,
            )
        )
        assert result, "No result returned from simulate_graph_async"
        return result

    # noinspection PyPep8Naming
    async def simulate_graph_streaming_async(
        self,
        *,
        id_: list[str] | str,
        graph_json: dict[str, Any],
        contained: bool,
        separate_bundle_resources: bool = False,
        restrict_to_scope: str | None = None,
        restrict_to_resources: list[str] | None = None,
        restrict_to_capability_statement: str | None = None,
        retrieve_and_restrict_to_capability_statement: bool | None = None,
        ifModifiedSince: datetime | None = None,
        eTag: str | None = None,
        request_size: int | None = 1,
        max_query_chars: int | None = None,
        max_concurrent_tasks: int | None = 1,
        sort_resources: bool | None = False,
        input_cache: RequestCache | None = None,
        on_resource_type_completed: (Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None) = None,
        on_resource_type_started: (Callable[[ResourceTypeStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_started: (Callable[[GraphRetrievalStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_completed: (Callable[[GraphRetrievalCompletedEvent], Awaitable[None]] | None) = None,
        client_person_id: str = "",
        connection_name: str = "",
        continue_on_resource_type_error: bool = False,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Simulates the $graph query on the FHIR server


        :param separate_bundle_resources:
        :param id_: single id or list of ids (ids can be comma separated too)
        :param graph_json: definition of a graph to execute
        :param contained: whether we should return the related resources as top level list or nest them inside their
                            parent resources in a contained property
        :param restrict_to_scope: Optional scope to restrict to
        :param restrict_to_resources: Optional list of resources to restrict to
        :param restrict_to_capability_statement: Optional capability statement to restrict to
        :param retrieve_and_restrict_to_capability_statement: Optional capability statement to retrieve and restrict to
        :param ifModifiedSince: Optional datetime to use for If-Modified-Since header
        :param eTag: Optional ETag to use for If-None-Match header
        :param request_size: Optional Count of resources to request in one request
        :param max_query_chars: Optional cap on the characters of the comma-joined id list in one batched
                                request (``_id=a,b,c`` or ``{ref}=a,b,c``), so id-heavy types stay under the
                                server's URL limit. None means only request_size limits a batch.
        :param max_concurrent_tasks: Optional number of concurrent tasks.  If 1 then the tasks are processed sequentially
        :param sort_resources: Optional flag to sort resources
        :param input_cache: Optional cache to use for input
        :param on_resource_type_completed: Optional async callback invoked once the start
                                             resource has been retrieved, and again each
                                             time one graph link's resources have been
                                             fully retrieved. Fires with a
                                             ResourceTypeCompletionEvent. Defaults to None
                                             (no-op, zero behavior change).
        :param on_resource_type_started: Optional async callback invoked once per graph
                                           link (or the start resource) right before that
                                           link's resources begin retrieving. Fires with a
                                           ResourceTypeStartedEvent. Defaults to None (no-op,
                                           zero behavior change).
        :param on_graph_retrieval_started: Optional async callback invoked exactly once,
                                             before the start resource is fetched. Fires with
                                             a GraphRetrievalStartedEvent. Defaults to None
                                             (no-op, zero behavior change).
        :param on_graph_retrieval_completed: Optional async callback invoked exactly once,
                                               after the traversal finishes retrieving every
                                               resource (including the zero-results early
                                               return), and also when an exception
                                               propagates or the caller closes this generator
                                               early via an explicit aclose() (deterministic —
                                               fires within that same aclose() call). A bare
                                               `break` out of an `async for` is not
                                               deterministic — it defers cleanup to asyncio's
                                               asyncgen finalizer hook rather than firing this
                                               callback promptly. Fires with a
                                               GraphRetrievalCompletedEvent. Defaults to
                                               None (no-op, zero behavior change).
        :param client_person_id: Optional caller-supplied, opaque identifier for the
                                    person this call belongs to. Not interpreted by this
                                    SDK — echoed back on every fired event. Defaults to "".
        :param connection_name: Optional caller-supplied, opaque display name for the
                                   connection this call belongs to. Not interpreted by
                                   this SDK — echoed back on every fired event. Defaults
                                   to "".
        :param continue_on_resource_type_error: Optional flag (default False, preserving
                                                   today's exact behavior). When True, a
                                                   link's own fetch failure fires
                                                   on_resource_type_completed with
                                                   outcome="error" and the traversal
                                                   continues to the next link instead of
                                                   re-raising. A raised start-resource
                                                   fetch failure is always fatal,
                                                   regardless of this flag; a returned-
                                                   not-raised non-404 HTTP error status is
                                                   reported as outcome="error" but does
                                                   not abort the traversal (pre-existing
                                                   behavior, unchanged by this flag).
        :return: FhirGetResponse
        """
        if contained:
            if not self._additional_parameters:
                self.additional_parameters([])
            assert self._additional_parameters is not None
            self._additional_parameters.append("contained=true")

        inner_generator = self.process_simulate_graph_async(
            id_=id_,
            graph_json=graph_json,
            contained=contained,
            separate_bundle_resources=separate_bundle_resources,
            restrict_to_scope=restrict_to_scope,
            restrict_to_resources=restrict_to_resources,
            restrict_to_capability_statement=restrict_to_capability_statement,
            retrieve_and_restrict_to_capability_statement=retrieve_and_restrict_to_capability_statement,
            ifModifiedSince=ifModifiedSince,
            eTag=eTag,
            url=self._url,
            expand_fhir_bundle=self._expand_fhir_bundle,
            logger=self._logger,
            auth_scopes=self._auth_scopes,
            request_size=request_size,
            max_query_chars=max_query_chars,
            max_concurrent_tasks=max_concurrent_tasks,
            sort_resources=sort_resources,
            input_cache=input_cache,
            on_resource_type_completed=on_resource_type_completed,
            on_resource_type_started=on_resource_type_started,
            on_graph_retrieval_started=on_graph_retrieval_started,
            on_graph_retrieval_completed=on_graph_retrieval_completed,
            client_person_id=client_person_id,
            connection_name=connection_name,
            continue_on_resource_type_error=continue_on_resource_type_error,
        )
        try:
            async for r in inner_generator:
                yield r
        finally:
            # See the identical wrapping in simulate_graph_by_resource_type_async
            # for why this explicit aclose() is needed: it makes the inner
            # generator's own try/finally (where on_graph_retrieval_completed
            # fires) run synchronously as part of closing this wrapper
            # generator, rather than deferred to asyncio's asyncgen finalizer.
            await inner_generator.aclose()

    # noinspection PyPep8Naming
    async def simulate_graph_by_resource_type_async(
        self,
        *,
        id_: list[str] | str,
        graph_json: dict[str, Any],
        contained: bool,
        separate_bundle_resources: bool = False,
        restrict_to_scope: str | None = None,
        restrict_to_resources: list[str] | None = None,
        restrict_to_capability_statement: str | None = None,
        retrieve_and_restrict_to_capability_statement: bool | None = None,
        ifModifiedSince: datetime | None = None,
        eTag: str | None = None,
        request_size: int | None = 1,
        max_query_chars: int | None = None,
        max_concurrent_tasks: int | None = 1,
        sort_resources: bool | None = False,
        add_cached_bundles_to_result: bool = True,
        input_cache: RequestCache | None = None,
        compare_hash: bool = True,
        on_resource_type_completed: (Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None) = None,
        on_resource_type_started: (Callable[[ResourceTypeStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_started: (Callable[[GraphRetrievalStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_completed: (Callable[[GraphRetrievalCompletedEvent], Awaitable[None]] | None) = None,
        client_person_id: str = "",
        connection_name: str = "",
        continue_on_resource_type_error: bool = False,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Simulates the $graph query yielding results per graph link (resource type) instead
        of accumulating all resources into a single response. This allows callers to process
        each resource type's data and release it from memory before fetching the next.

        The start resource (e.g. Patient) is always yielded first, followed by each linked
        resource type as a separate FhirGetResponse.

        :param id_: single id or list of ids (ids can be comma separated too)
        :param graph_json: definition of a graph to execute
        :param contained: whether we should return the related resources as top level list or nest them inside their
                            parent resources in a contained property
        :param restrict_to_scope: Optional scope to restrict to
        :param restrict_to_resources: Optional list of resources to restrict to
        :param restrict_to_capability_statement: Optional capability statement to restrict to
        :param retrieve_and_restrict_to_capability_statement: Optional capability statement to retrieve and restrict to
        :param ifModifiedSince: Optional datetime to use for If-Modified-Since header
        :param eTag: Optional ETag to use for If-None-Match header
        :param request_size: Optional Count of resources to request in one request
        :param max_query_chars: Optional cap on the characters of the comma-joined id list in one batched
                                request (``_id=a,b,c`` or ``{ref}=a,b,c``), so id-heavy types stay under the
                                server's URL limit. None means only request_size limits a batch.
        :param max_concurrent_tasks: Optional number of concurrent tasks.  If 1 then the tasks are processed sequentially.
        :param sort_resources: Optional flag to sort resources
        :param add_cached_bundles_to_result: Optional flag to add cached bundles to result
        :param input_cache: Optional cache to use for input
        :param compare_hash: Optional flag to compare hash of the resources
        :param on_resource_type_completed: Optional async callback invoked once the start
                                             resource has been yielded, and again each time
                                             one graph link's resources have been fully
                                             yielded. Fires with a ResourceTypeCompletionEvent.
                                             Defaults to None (no-op, zero behavior change).
        :param on_resource_type_started: Optional async callback invoked once per graph
                                           link (or the start resource) right before that
                                           link's resources begin retrieving. Fires with a
                                           ResourceTypeStartedEvent. Defaults to None (no-op,
                                           zero behavior change).
        :param on_graph_retrieval_started: Optional async callback invoked exactly once,
                                             before the start resource is fetched. Fires with
                                             a GraphRetrievalStartedEvent. Defaults to None
                                             (no-op, zero behavior change).
        :param on_graph_retrieval_completed: Optional async callback invoked exactly once,
                                               after every resource in the graph has been
                                               yielded (including the zero-results early
                                               return), and also when an exception propagates
                                               from inside the traversal or the caller closes
                                               the generator early via an explicit aclose()
                                               (deterministic — fires within that same
                                               aclose() call). A bare `break` out of an
                                               `async for` is not deterministic — it defers
                                               cleanup to asyncio's asyncgen finalizer hook
                                               rather than firing this callback promptly.
                                               Fires with a GraphRetrievalCompletedEvent.
                                               Defaults to None (no-op, zero behavior change).
        :param client_person_id: Optional caller-supplied, opaque identifier for the
                                    person this call belongs to. Not interpreted by this
                                    SDK — echoed back on every fired event so a callback
                                    shared across multiple concurrent calls can tell them
                                    apart. Defaults to "".
        :param connection_name: Optional caller-supplied, opaque display name for the
                                   connection this call belongs to. Not interpreted by
                                   this SDK — echoed back on every fired event for the
                                   same reason as client_person_id. Defaults to "".
        :param continue_on_resource_type_error: Optional flag (default False,
                                                   preserving today's exact
                                                   behavior). When True, a
                                                   link's own fetch failure
                                                   fires on_resource_type_completed
                                                   with outcome="error" and the
                                                   traversal continues to the
                                                   next link instead of
                                                   re-raising. The start
                                                   resource's own fetch
                                                   failure is always fatal,
                                                   regardless of this flag.
        :return: AsyncGenerator yielding FhirGetResponse per resource type
        """
        if contained:
            if not self._additional_parameters:
                self.additional_parameters([])
            assert self._additional_parameters is not None
            self._additional_parameters.append("contained=true")

        inner_generator = self._process_simulate_graph_by_resource_type_async(
            id_=id_,
            graph_json=graph_json,
            contained=contained,
            separate_bundle_resources=separate_bundle_resources,
            restrict_to_scope=restrict_to_scope,
            restrict_to_resources=restrict_to_resources,
            restrict_to_capability_statement=restrict_to_capability_statement,
            retrieve_and_restrict_to_capability_statement=retrieve_and_restrict_to_capability_statement,
            ifModifiedSince=ifModifiedSince,
            eTag=eTag,
            url=self._url,
            expand_fhir_bundle=self._expand_fhir_bundle,
            logger=self._logger,
            auth_scopes=self._auth_scopes,
            request_size=request_size,
            max_query_chars=max_query_chars,
            max_concurrent_tasks=max_concurrent_tasks,
            sort_resources=sort_resources,
            add_cached_bundles_to_result=add_cached_bundles_to_result,
            input_cache=input_cache,
            compare_hash=compare_hash,
            on_resource_type_completed=on_resource_type_completed,
            on_resource_type_started=on_resource_type_started,
            on_graph_retrieval_started=on_graph_retrieval_started,
            on_graph_retrieval_completed=on_graph_retrieval_completed,
            client_person_id=client_person_id,
            connection_name=connection_name,
            continue_on_resource_type_error=continue_on_resource_type_error,
        )
        try:
            async for r in inner_generator:
                yield r
        finally:
            # Explicitly close the inner generator so its own try/finally (where
            # on_graph_retrieval_completed fires) runs synchronously as part of closing
            # this wrapper generator, rather than being deferred to asyncio's asyncgen
            # finalizer on some later event-loop turn. aclose() on an already-exhausted
            # or already-closed generator is a safe, idempotent no-op.
            await inner_generator.aclose()

    @contextmanager
    def _link_group_span(self, *, graph_depth: int, group_index: int, link_count: int) -> Iterator[_LinkGroupSpan]:
        """
        Starts the span of one link group of the traversal, and ends it when the block ends. Shared by
        process_simulate_graph_async() and _process_simulate_graph_by_resource_type_async(), which run the
        groups of one depth one after the other.

        The attributes are numbers only: no URLs and no ids. For what the child GET count counts, and when it is
        exact, see FhirClientSdkOpenTelemetryAttributeNames.GRAPH_CHILD_GET_COUNT.

        The duration is the time of the whole block. In both traversal methods it includes the
        on_resource_type_started and on_resource_type_completed callbacks of the links of the group. In
        _process_simulate_graph_by_resource_type_async() the traversal also yields each response to its caller
        inside the group, so the duration includes the time that the caller takes with each yielded response.
        That time is the caller_seconds attribute (see _LinkGroupSpan.waiting_for_caller), so the time of the group
        without its caller is the duration minus caller_seconds. The other traversal methods yield nothing inside
        a group, and their caller_seconds is 0. Because of that yield, the span is not made the current span: the
        spans of the caller must not become children of this span.

        An exception that ends the group (a failed fetch, or an exception from a callback that runs in the
        group) sets the ERROR status with the type of the exception only (see SpanErrorStatus), and so does a
        link error that the traversal continues past (continue_on_resource_type_error). When several links
        fail, the description is the type of the last exception. A returned HTTP error status, such as a 400 or
        a 403 that the client returns without an exception, does not set ERROR; the HTTP GET span of the SDK
        does the same. Cancellation and an early close of the traversal are not errors.

        :param graph_depth: the depth of the links of the group: 0 for the links of the start resource
        :param group_index: the position of the group in the groups of its depth: 0 for the first
        :param link_count: the number of links in the group
        :return: the span of the group, so that the traversal can set the ERROR status for a link error that it
            continues past, and add the time that it waits for its caller
        """
        # the groups of a traversal run one after the other, so the requests that this client starts during the
        # group are the GET requests of its links. getattr, and before start_span: a class that mixes in the
        # traversal without RequestQueueMixin has no counter, and must not raise or leave the span open
        sent_request_count_at_start: int = getattr(self, "_sent_request_count", 0)
        span: Span = TRACER.start_span(
            FhirClientSdkOpenTelemetrySpanNames.GRAPH_LINK_GROUP,
            record_exception=False,
            set_status_on_exception=False,
        )
        link_group_span: _LinkGroupSpan = _LinkGroupSpan(span=span)
        try:
            span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.GRAPH_DEPTH, graph_depth)
            span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.GRAPH_LINK_GROUP_INDEX, group_index)
            span.set_attribute(FhirClientSdkOpenTelemetryAttributeNames.GRAPH_LINK_COUNT, link_count)
            with SpanErrorStatus.on_exception(span=span):
                yield link_group_span
        finally:
            span.set_attribute(
                FhirClientSdkOpenTelemetryAttributeNames.GRAPH_CHILD_GET_COUNT,
                getattr(self, "_sent_request_count", 0) - sent_request_count_at_start,
            )
            span.set_attribute(
                FhirClientSdkOpenTelemetryAttributeNames.GRAPH_LINK_GROUP_CALLER_SECONDS,
                link_group_span.caller_seconds,
            )
            span.end()

    @staticmethod
    def _record_link_fetch_error(rollup: _GraphTraversalRollup) -> None:
        """
        Counts one genuine link fetch failure. Passed down to
        process_link_async_parallel_function (as GraphLinkParameters.
        on_link_fetch_error) so the count is made by the one place that
        knows a *fetch* failed. Wrapping the consumer loop instead in a
        try/except would also count exceptions raised by a caller's own
        on_resource_type_completed callback, or thrown back into the
        traversal generator at one of its yield points — neither of which
        is a resource-type fetch failure. Shared by
        process_simulate_graph_async() and
        _process_simulate_graph_by_resource_type_async().
        """
        rollup.total_error_count += 1

    async def _record_link_batch_outcome(
        self,
        *,
        rollup: _GraphTraversalRollup,
        link_responses: list[FhirGetResponse],
        responses_by_target: dict[str, list[FhirGetResponse]],
        link_queried_urls: list[str],
        links: list[GraphDefinitionLink],
        context: ParallelFunctionContext,
        graph_depth: int,
        scope_parser: FhirScopeParser,
        on_resource_type_completed: Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None,
        client_person_id: str,
        connection_name: str,
        error: Exception | None,
    ) -> Literal["success", "empty", "not_found", "scope_denied", "error"]:
        """
        Aggregates one link batch's results into the whole-graph rollups
        and fires its completion event. Shared by
        process_simulate_graph_async() and
        _process_simulate_graph_by_resource_type_async() via the `rollup`
        each maintains for its own call — previously this was duplicated as
        a nested closure in each method, closing over its own local
        aggregation variables via `nonlocal`.
        """
        resource_types = sorted({r.resource_type for r in link_responses if r.resource_type})
        resource_count_for_link = sum(r.get_resource_count() for r in link_responses)

        # The whole-graph aggregation only reflects resources actually
        # retrieved — it must NOT be affected by the declared-type fallback
        # used below for the per-link completion event.
        if resource_types:
            rollup.all_resource_types.update(resource_types)
            rollup.total_resource_count += resource_count_for_link
            rollup.max_graph_depth = graph_depth
        rollup.all_urls.update(link_queried_urls)

        outcome = await self._fire_on_resource_type_completed_for_link(
            links=links,
            context=context,
            resource_types=resource_types,
            resource_count_for_link=resource_count_for_link,
            link_queried_urls=link_queried_urls,
            link_responses=link_responses,
            responses_by_target=responses_by_target,
            scope_parser=scope_parser,
            graph_depth=graph_depth,
            on_resource_type_completed=on_resource_type_completed,
            client_person_id=client_person_id,
            connection_name=connection_name,
            error=error,
        )
        if outcome == "error":
            rollup.total_error_count += 1
        elif outcome == "scope_denied":
            rollup.total_rejected_count += 1
        return outcome

    async def _fire_on_resource_type_completed_for_link(
        self,
        *,
        links: list[GraphDefinitionLink],
        context: ParallelFunctionContext,
        resource_types: list[str],
        resource_count_for_link: int,
        link_queried_urls: list[str],
        link_responses: list[FhirGetResponse],
        responses_by_target: dict[str, list[FhirGetResponse]],
        scope_parser: FhirScopeParser,
        graph_depth: int,
        on_resource_type_completed: Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None,
        client_person_id: str,
        connection_name: str,
        error: Exception | None = None,
    ) -> Literal["success", "empty", "not_found", "scope_denied", "error"]:
        """
        Classifies the outcome of one graph link's aggregated response batch
        and fires on_resource_type_completed (if a callback was supplied).
        Falls back to the link's declared target type(s) when the link
        returned zero resources (resource_types is empty), so a caller that
        received on_resource_type_started for this link always receives a
        matching completion event — see ResourceTypeCompletionEvent.outcome's
        docstring for the outcome precedence used when a link declares more
        than one target type.

        Always returns the classified outcome, even when
        on_resource_type_completed is None, so the caller can maintain the
        total_error_count/total_rejected_count rollups regardless of whether
        a per-link callback is registered.

        Extracted out of the traversal loop in
        _process_simulate_graph_by_resource_type_async to keep that loop's
        nesting shallow.
        """
        declared_types = sorted({target.type_ for target in links[context.task_index].target if target.type_})

        outcome, computed_error_type, computed_error_message = self._classify_outcome(
            responses=link_responses,
            declared_types=declared_types,
            scope_parser=scope_parser,
            error=error,
        )

        if on_resource_type_completed:
            reported_resource_types = resource_types or declared_types
            await on_resource_type_completed(
                ResourceTypeCompletionEvent(
                    resource_types=reported_resource_types,
                    resource_count=resource_count_for_link,
                    graph_depth=graph_depth,
                    urls=link_queried_urls,
                    link_index=context.task_index,
                    client_person_id=client_person_id,
                    connection_name=connection_name,
                    outcome=outcome,
                    error_type=computed_error_type,
                    error_message=computed_error_message,
                    target_outcomes=[
                        self._target_outcome(
                            resource_type=target_type,
                            responses=responses_by_target.get(target_type, []),
                            scope_parser=scope_parser,
                            error=error,
                        )
                        for target_type in declared_types
                    ],
                )
            )
        return outcome

    @staticmethod
    def _target_outcome(
        *,
        resource_type: str,
        responses: list[FhirGetResponse],
        scope_parser: FhirScopeParser,
        error: Exception | None,
    ) -> ResourceTypeTargetOutcome:
        """
        Classifies one declared target of a link on that target's own
        responses, with the same rules as the link as a whole, so a target
        that was denied, not found or failed is reported even when a sibling
        target succeeded.
        """
        outcome, error_type, error_message = SimulatedGraphProcessorMixin._classify_outcome(
            responses=responses,
            declared_types=[resource_type],
            scope_parser=scope_parser,
            error=error,
        )
        return ResourceTypeTargetOutcome(
            resource_type=resource_type,
            # Only successful responses count, so a 404's OperationOutcome
            # body isn't reported as one resource for a not_found target.
            resource_count=sum(r.get_resource_count() for r in responses if r.successful),
            outcome=outcome,
            error_type=error_type,
            error_message=error_message,
        )

    @staticmethod
    def _uniform_target_outcomes(
        *,
        resource_types: list[str],
        outcome: Literal["success", "empty", "not_found", "scope_denied", "error"],
        error_type: str | None,
        error_message: str | None,
    ) -> list[ResourceTypeTargetOutcome]:
        """
        The same zero-count outcome for every target of a link, for a fetch
        that was cancelled or raised before any target could be told apart.
        """
        return [
            ResourceTypeTargetOutcome(
                resource_type=resource_type,
                resource_count=0,
                outcome=outcome,
                error_type=error_type,
                error_message=error_message,
            )
            for resource_type in resource_types
        ]

    @staticmethod
    def _classify_outcome(
        *,
        responses: list[FhirGetResponse],
        declared_types: list[str],
        scope_parser: FhirScopeParser,
        error: Exception | None,
    ) -> tuple[Literal["success", "empty", "not_found", "scope_denied", "error"], str | None, str | None]:
        """
        Returns (outcome, error_type, error_message) for a set of responses
        fetched for the given declared types, using the precedence documented
        on ResourceTypeCompletionEvent.outcome. Used for a whole link and for
        each of its targets.
        """
        # Separate from resource_count_for_link (which still drives the event's own
        # resource_count field and the caller's total_resource_count rollup): an
        # OperationOutcome error placeholder from a 404 response counts as "1
        # resource" via get_resource_count(), which would otherwise make a
        # 404-only link misclassify as "success" here.
        successful_resource_count = sum(r.get_resource_count() for r in responses if r.successful)

        outcome: Literal["success", "empty", "not_found", "scope_denied", "error"]
        computed_error_type: str | None = None
        computed_error_message: str | None = None
        if error is not None:
            outcome = "error"
            computed_error_type = type(error).__name__
            computed_error_message = str(error)
        elif successful_resource_count > 0:
            outcome = "success"
        elif any(r.status == 404 for r in responses):
            outcome = "not_found"
        elif any(not r.successful for r in responses):
            # This SDK's retry client returns (rather than raises) for non-5xx
            # HTTP errors such as 400/403, so there is no exception to read an
            # error_type/error_message off of — without this branch a
            # server-side permission denial would be indistinguishable from
            # "genuinely no data" (outcome="empty"). The synthesized
            # error_type deliberately uses an HttpStatus<code> form so callers
            # can tell it apart from a raised-exception error, whose
            # error_type is the exception's class name.
            outcome = "error"
            failed_status = next(r.status for r in responses if not r.successful)
            computed_error_type = f"HttpStatus{failed_status}"
            computed_error_message = f"Fetch failed with HTTP status {failed_status}"
        elif declared_types and not any(scope_parser.scope_allows(resource_type=t) for t in declared_types):
            outcome = "scope_denied"
        else:
            outcome = "empty"

        return outcome, computed_error_type, computed_error_message

    # noinspection PyPep8Naming
    async def _process_simulate_graph_by_resource_type_async(
        self,
        *,
        id_: list[str] | str,
        graph_json: dict[str, Any],
        contained: bool,
        separate_bundle_resources: bool = False,
        restrict_to_scope: str | None = None,
        restrict_to_resources: list[str] | None = None,
        restrict_to_capability_statement: str | None = None,
        retrieve_and_restrict_to_capability_statement: bool | None = None,
        ifModifiedSince: datetime | None = None,
        eTag: str | None = None,
        logger: Logger | None,
        url: str | None,
        expand_fhir_bundle: bool | None,
        auth_scopes: list[str] | None,
        request_size: int | None = 1,
        max_query_chars: int | None = None,
        max_concurrent_tasks: int | None,
        sort_resources: bool | None,
        add_cached_bundles_to_result: bool = True,
        input_cache: RequestCache | None = None,
        compare_hash: bool = True,
        on_resource_type_completed: (Callable[[ResourceTypeCompletionEvent], Awaitable[None]] | None) = None,
        on_resource_type_started: (Callable[[ResourceTypeStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_started: (Callable[[GraphRetrievalStartedEvent], Awaitable[None]] | None) = None,
        on_graph_retrieval_completed: (Callable[[GraphRetrievalCompletedEvent], Awaitable[None]] | None) = None,
        client_person_id: str = "",
        connection_name: str = "",
        continue_on_resource_type_error: bool = False,
    ) -> AsyncGenerator[FhirGetResponse, None]:
        """
        Core implementation that yields per graph link instead of accumulating all responses.
        Each yield contains the resources for one link traversal (typically one resource type).
        """
        assert graph_json, "Graph JSON must be provided"
        graph_definition: GraphDefinition = GraphDefinition.from_dict(graph_json)
        assert isinstance(graph_definition, GraphDefinition)
        assert graph_definition.start, "Graph definition must have a start resource"

        _validate_max_query_chars(max_query_chars)

        scope_parser: FhirScopeParser = FhirScopeParser(scopes=auth_scopes)
        self.separate_bundle_resources(False)

        if logger:
            logger.info(
                f"FhirClient.simulate_graph_by_resource_type_async() "
                f"id_={id_}, "
                f"contained={contained}, "
                f"separate_bundle_resources={separate_bundle_resources}, "
                f"request_size={request_size}, "
                f"max_concurrent_tasks={max_concurrent_tasks}, "
                f"expand_fhir_bundle={expand_fhir_bundle}, "
                f"ifModifiedSince={ifModifiedSince.isoformat() if ifModifiedSince else None}, "
                f"eTag={eTag}, "
            )

        if not isinstance(id_, list):
            id_ = id_.split(",")

        base_url_value: str = url or ""

        id_search_unsupported_resources: list[str] = []
        cache: RequestCache = input_cache if input_cache is not None else RequestCache()

        # Aggregation state for the graph-level completion event. Initialized
        # here — before anything below that can raise — so the `finally`
        # block guarding on_graph_retrieval_completed can always build a
        # GraphRetrievalCompletedEvent from *some* valid state, even if an
        # exception propagates partway through the traversal or the caller
        # closes/abandons the generator early.
        rollup = _GraphTraversalRollup()

        async with cache:
            start: str = graph_definition.start
            try:
                if on_graph_retrieval_started:
                    await on_graph_retrieval_started(
                        GraphRetrievalStartedEvent(
                            start_resource_type=start,
                            url=base_url_value,
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                        )
                    )

                if on_resource_type_started:
                    await on_resource_type_started(
                        ResourceTypeStartedEvent(
                            resource_types=[start],
                            graph_depth=0,
                            url=base_url_value,
                            link_index=-1,
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                        )
                    )

                parent_response: FhirGetResponse
                cache_hits: int
                try:
                    parent_response, cache_hits = await self._get_resources_by_parameters_async(
                        resource_type=start,
                        id_=id_,
                        cache=cache,
                        scope_parser=scope_parser,
                        logger=logger,
                        id_search_unsupported_resources=id_search_unsupported_resources,
                        add_cached_bundles_to_result=add_cached_bundles_to_result,
                        compare_hash=compare_hash,
                        max_concurrent_tasks=max_concurrent_tasks,
                    )
                except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
                    # Fire a matching completion event (if registered) before
                    # letting the exception propagate, so the
                    # on_resource_type_started fired above for the start
                    # resource isn't left without a matching completion
                    # event. This is purely an additional signal — the
                    # exception is not suppressed. asyncio.CancelledError and
                    # GeneratorExit are caught explicitly (both are
                    # BaseException, not Exception) because a caller closing
                    # or abandoning this generator while the start-resource
                    # fetch is in flight raises GeneratorExit here, and a
                    # cancelled surrounding task raises CancelledError.
                    # Cancellation/close is never classified as outcome=
                    # "error" or counted in total_error_count — see
                    # GraphRetrievalCompletedEvent.total_error_count's
                    # docstring. The start resource's own fetch failure is
                    # always fatal (this always re-raises), in every mode —
                    # there are no links to traverse without it.
                    is_real_error = isinstance(exc, Exception)
                    if is_real_error:
                        rollup.total_error_count += 1
                    if on_resource_type_completed:
                        await on_resource_type_completed(
                            ResourceTypeCompletionEvent(
                                resource_types=[start],
                                resource_count=0,
                                graph_depth=0,
                                urls=[],
                                link_index=-1,
                                client_person_id=client_person_id,
                                connection_name=connection_name,
                                outcome="error" if is_real_error else "empty",
                                error_type=type(exc).__name__ if is_real_error else None,
                                error_message=str(exc) if is_real_error else None,
                            )
                        )
                    raise
                # Capture the actual queried URL (with params) before the existing
                # line below overwrites it with the connection's base URL —
                # that overwrite is pre-existing behavior, out of scope to change.
                # Empty-string URLs (scope-denied / fully-cached-with-no-HTTP-call
                # paths through _get_resources_by_parameters_async) are filtered
                # out here so they never end up in an event's urls list.
                parent_queried_url: str = parent_response.url
                if parent_queried_url:
                    rollup.all_urls.add(parent_queried_url)

                parent_response_resource_count = parent_response.get_resource_count()

                # Content-based, not status-based: FhirGetResponse.append() never
                # recomputes `status`, so an aggregated multi-id response (the
                # ?_id=a,b search failed and the SDK fell back to fetching one
                # by one) inherits whichever sub-fetch's status landed first.
                # A partially-found fetch (id "1" 404s, id "2" succeeds) would
                # therefore report successful == False while actually carrying a
                # real resource — early-returning on that would silently drop
                # real data and skip every link in the traversal. So the
                # early-return decision is made purely on whether any real
                # (non-OperationOutcome) resource came back. The reported
                # resource_count below stays the raw get_resource_count(),
                # unchanged — only the branching decision uses this count,
                # mirroring the same classification-count/reported-count split
                # already used in _fire_on_resource_type_completed_for_link.
                real_parent_resource_count = sum(
                    1
                    for entry in parent_response.get_bundle_entries()
                    if entry.resource is not None and entry.resource.get("resourceType") != "OperationOutcome"
                )
                if real_parent_resource_count == 0:
                    yield parent_response
                    if on_resource_type_completed:
                        # No resources came back for the start resource either —
                        # report it (declared type == start, the only type there
                        # ever is for the start resource) so the
                        # ResourceTypeStartedEvent fired above always has a
                        # matching completion event. A non-404 unsuccessful
                        # status here is a real error this SDK's retry client
                        # returned rather than raised (e.g. 400/403), so it gets
                        # outcome="error" with a synthesized error_type — it is
                        # not "no data". A successful-but-empty response for
                        # a resource type the auth scope disallows gets
                        # "scope_denied" instead of "empty", mirroring the
                        # same check _fire_on_resource_type_completed_for_link
                        # already does for links.
                        await on_resource_type_completed(
                            ResourceTypeCompletionEvent(
                                resource_types=[start],
                                resource_count=parent_response_resource_count,
                                graph_depth=0,
                                urls=[parent_queried_url] if parent_queried_url else [],
                                link_index=-1,
                                client_person_id=client_person_id,
                                connection_name=connection_name,
                                outcome=(
                                    "not_found"
                                    if parent_response.status == 404
                                    else "error"
                                    if not parent_response.successful
                                    else "scope_denied"
                                    if not scope_parser.scope_allows(resource_type=start)
                                    else "empty"
                                ),
                                error_type=(
                                    f"HttpStatus{parent_response.status}"
                                    if not parent_response.successful and parent_response.status != 404
                                    else None
                                ),
                                error_message=(
                                    f"Fetch failed with HTTP status {parent_response.status}"
                                    if not parent_response.successful and parent_response.status != 404
                                    else None
                                ),
                            )
                        )
                    # Counted outside the callback check on purpose: the rollup
                    # on GraphRetrievalCompletedEvent must be accurate for a
                    # caller that registered only on_graph_retrieval_completed,
                    # matching how the start-resource exception path above (and
                    # _fire_on_resource_type_completed_for_link) keep the
                    # rollups independent of on_resource_type_completed.
                    if not parent_response.successful and parent_response.status != 404:
                        rollup.total_error_count += 1
                    elif (
                        parent_response.successful
                        and parent_response.status != 404
                        and not scope_parser.scope_allows(resource_type=start)
                    ):
                        rollup.total_rejected_count += 1
                    return

                if logger:
                    logger.info(
                        f"FhirClient.simulate_graph_by_resource_type_async() "
                        f"got parent resources: {parent_response_resource_count} "
                        f"cached:{cache_hits}"
                    )

                # Yield the start resource (Patient) first
                parent_response.url = url or parent_response.url
                yield parent_response

                if on_resource_type_completed:
                    await on_resource_type_completed(
                        ResourceTypeCompletionEvent(
                            resource_types=[start],
                            resource_count=parent_response_resource_count,
                            graph_depth=0,
                            urls=[parent_queried_url] if parent_queried_url else [],
                            link_index=-1,
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                            outcome="success",
                            error_type=None,
                            error_message=None,
                        )
                    )

                rollup.all_resource_types.add(start)
                rollup.total_resource_count += parent_response_resource_count

                parent_bundle_entries: FhirBundleEntryList = parent_response.get_bundle_entries()

                parent_link_map: list[tuple[list[GraphDefinitionLink], FhirBundleEntryList]] = []
                if graph_definition.link and parent_bundle_entries:
                    parent_link_map.append((graph_definition.link, parent_bundle_entries))

                # Process graph links one at a time and yield each link's response
                graph_depth = 0
                while len(parent_link_map):
                    new_parent_link_map: list[tuple[list[GraphDefinitionLink], FhirBundleEntryList]] = []

                    for group_index, (links, current_parent_bundle_entries) in enumerate(parent_link_map):
                        context: ParallelFunctionContext
                        link_fetch_result: _LinkFetchResult
                        with self._link_group_span(
                            graph_depth=graph_depth, group_index=group_index, link_count=len(links)
                        ) as link_group_span:
                            async for context, link_fetch_result in AsyncParallelProcessor(  # type: ignore[misc]
                                name="process_link_async_parallel_function",
                                max_concurrent_tasks=max_concurrent_tasks,
                            ).process_rows_in_parallel(
                                rows=links,
                                process_row_fn=self.process_link_async_parallel_function,
                                parameters=GraphLinkParameters(
                                    parent_bundle_entries=current_parent_bundle_entries,
                                    logger=logger,
                                    cache=cache,
                                    scope_parser=scope_parser,
                                    max_concurrent_tasks=max_concurrent_tasks,
                                    on_resource_type_started=on_resource_type_started,
                                    on_resource_type_completed=on_resource_type_completed,
                                    graph_depth=graph_depth,
                                    url=base_url_value,
                                    client_person_id=client_person_id,
                                    connection_name=connection_name,
                                    continue_on_resource_type_error=continue_on_resource_type_error,
                                    on_link_fetch_error=lambda: self._record_link_fetch_error(rollup),
                                ),
                                log_level=self._log_level,
                                yield_context=True,
                                parent_link_map=new_parent_link_map,
                                request_size=request_size,
                                max_query_chars=max_query_chars,
                                id_search_unsupported_resources=id_search_unsupported_resources,
                                add_cached_bundles_to_result=add_cached_bundles_to_result,
                                ifModifiedSince=ifModifiedSince,
                            ):
                                if link_fetch_result.error is not None:
                                    # continue_on_resource_type_error: the traversal continues past this link
                                    link_group_span.set_link_error(exception=link_fetch_result.error)
                                link_responses = link_fetch_result.responses

                                # Capture each response's actual queried URL before the
                                # loop below overwrites it with the base URL, filtering
                                # out empty strings (scope-denied / fully cached
                                # responses have url == "").
                                link_queried_urls = [r.url for r in link_responses if r.url]

                                # Yield each link's responses individually instead of accumulating
                                for link_response in link_responses:
                                    link_response.url = url or link_response.url
                                    with link_group_span.waiting_for_caller():
                                        yield link_response

                                await self._record_link_batch_outcome(
                                    rollup=rollup,
                                    link_responses=link_responses,
                                    responses_by_target=link_fetch_result.responses_by_target,
                                    link_queried_urls=link_queried_urls,
                                    links=links,
                                    context=context,
                                    graph_depth=graph_depth,
                                    scope_parser=scope_parser,
                                    on_resource_type_completed=on_resource_type_completed,
                                    client_person_id=client_person_id,
                                    connection_name=connection_name,
                                    error=link_fetch_result.error,
                                )

                    parent_link_map = new_parent_link_map
                    graph_depth += 1

                if logger:
                    logger.info(
                        f"Request Cache for: id_={id_}, "
                        f"start={graph_definition.start}, "
                        f"hits: {cache.cache_hits}, "
                        f"misses: {cache.cache_misses}"
                    )
            finally:
                # Fires exactly once per call, from this single try/finally block
                # wrapping the whole traversal — including when the traversal
                # raises, or the caller stops consuming the generator early via
                # an explicit `await gen.aclose()` (which runs this `finally`
                # block as part of closing the generator). Note that a bare
                # `async for ... : break` with no explicit aclose() is NOT
                # guaranteed by the language to run this block promptly — that
                # only happens in practice under CPython (refcounting collects
                # the abandoned generator once it's unreachable) together with
                # asyncio's default asyncgen finalizer hook, which schedules
                # aclose() on it. The one case this cannot cover at all is a
                # caller who lets the generator become unreachable without an
                # explicit break/aclose() and whose runtime/event loop doesn't
                # run that finalization promptly — that is an unavoidable
                # limitation of async generators in Python, not something this
                # fix can close.
                if on_graph_retrieval_completed:
                    await on_graph_retrieval_completed(
                        GraphRetrievalCompletedEvent(
                            resource_types=sorted(rollup.all_resource_types),
                            total_resource_count=rollup.total_resource_count,
                            max_graph_depth=rollup.max_graph_depth,
                            urls=sorted(rollup.all_urls),
                            client_person_id=client_person_id,
                            connection_name=connection_name,
                            total_error_count=rollup.total_error_count,
                            total_rejected_count=rollup.total_rejected_count,
                        )
                    )
