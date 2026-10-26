"""First-party provider model inventory sources.

These adapters only discover provider-published model identities and metadata.
They do not consult LiteLLM and do not mutate the active model catalog. A
refresh is intentionally atomic: callers receive either a complete model set
or a failure with no partial models, allowing the catalog owner to retain its
last-known-good provider partition.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeAlias

_MAX_PAGES = 1_000

JsonMapping: TypeAlias = Mapping[str, Any]
PageTransport: TypeAlias = Callable[[str | None], JsonMapping]


@dataclass(frozen=True)
class ProviderCatalogModel:
    """One model exactly identified by its first-party provider."""

    provider: str
    provider_model_id: str
    canonical_id: str
    display_name: str | None
    description: str | None
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    limits: Mapping[str, int] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderCatalogSourceSuccess:
    """A complete, duplicate-free provider inventory."""

    source: str
    models: tuple[ProviderCatalogModel, ...]
    pages_fetched: int
    source_metadata: Mapping[str, Any] = field(default_factory=dict)
    status: Literal["success"] = field(default="success", init=False)


@dataclass(frozen=True)
class ProviderCatalogSourceFailure:
    """A failed refresh whose partial models must never be applied."""

    source: str
    error_type: str
    error: str
    pages_fetched: int
    source_metadata: Mapping[str, Any] = field(default_factory=dict)
    models: tuple[ProviderCatalogModel, ...] = field(default=(), init=False)
    status: Literal["failure"] = field(default="failure", init=False)


ProviderCatalogSourceResult: TypeAlias = ProviderCatalogSourceSuccess | ProviderCatalogSourceFailure

_OPENAI_MODELS_URL = "https://api.openai.com/v1/models"
_ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
_GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


class HttpResponse(Protocol):
    def raise_for_status(self) -> None: ...

    def json(self) -> Any: ...


class HttpClient(Protocol):
    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str | int] | None = None,
    ) -> HttpResponse: ...


def _require_mapping(value: Any, *, field_name: str) -> JsonMapping:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be an object")
    return value


def _require_items(page: JsonMapping, *, field_name: str) -> list[JsonMapping]:
    value = page.get(field_name)
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be an array")
    return [_require_mapping(item, field_name=f"{field_name} item") for item in value]


def _require_nonempty_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _optional_string(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_nonempty_string(value, field_name=field_name)


def _optional_bool(value: Any, *, field_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _optional_string_list(value: Any, *, field_name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{field_name} must be an array of strings")
    return list(value)


def _optional_limit(value: Any, *, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _mapping_capabilities(item: JsonMapping) -> dict[str, Any]:
    value = item.get("capabilities")
    if value is None:
        return {}
    return dict(_require_mapping(value, field_name="capabilities"))


def _known_limits(item: JsonMapping, fields: Mapping[str, str]) -> dict[str, int]:
    limits: dict[str, int] = {}
    for provider_field, canonical_field in fields.items():
        value = _optional_limit(item.get(provider_field), field_name=provider_field)
        if value is not None:
            limits[canonical_field] = value
    return limits


def _append_unique(models: list[ProviderCatalogModel], seen: set[str], model: ProviderCatalogModel) -> None:
    if model.canonical_id in seen:
        raise ValueError(f"Duplicate canonical model ID: {model.canonical_id}")
    seen.add(model.canonical_id)
    models.append(model)


def _failure(
    source: str,
    exc: Exception,
    *,
    pages_fetched: int,
    source_metadata: Mapping[str, Any] | None = None,
) -> ProviderCatalogSourceFailure:
    if isinstance(exc, ValueError):
        diagnostic = str(exc)
    elif isinstance(exc, TimeoutError):
        diagnostic = "Provider catalog request timed out"
    else:
        # Transport and provider-client exception strings may contain request
        # headers or URLs. Persist only an allowlisted diagnostic; error_type
        # retains enough operational classification for status and alerts.
        diagnostic = "Provider catalog request failed"
    return ProviderCatalogSourceFailure(
        source=source,
        error_type=type(exc).__name__,
        error=diagnostic,
        pages_fetched=pages_fetched,
        source_metadata=source_metadata or {},
    )


class _CursorProviderCatalogSource:
    source: str
    page_items_field = "data"

    def __init__(self, fetch_page: PageTransport) -> None:
        self._fetch_page = fetch_page

    def _model_from_item(self, item: JsonMapping) -> ProviderCatalogModel:
        raise NotImplementedError

    def refresh(self) -> ProviderCatalogSourceResult:
        pages_fetched = 0
        cursor: str | None = None
        seen_cursors: set[str] = set()
        seen_models: set[str] = set()
        models: list[ProviderCatalogModel] = []
        try:
            while True:
                if pages_fetched >= _MAX_PAGES:
                    raise ValueError(f"{self.source} pagination exceeded {_MAX_PAGES} pages")
                page = _require_mapping(self._fetch_page(cursor), field_name=f"{self.source} page")
                pages_fetched += 1
                for item in _require_items(page, field_name=self.page_items_field):
                    _append_unique(models, seen_models, self._model_from_item(item))

                has_more = _optional_bool(page.get("has_more"), field_name="has_more")
                if has_more is not True:
                    break
                next_cursor = _require_nonempty_string(page.get("last_id"), field_name="last_id")
                if next_cursor in seen_cursors:
                    raise ValueError(f"{self.source} pagination repeated cursor: {next_cursor}")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
        # Provider clients expose unrelated exception hierarchies; this adapter
        # boundary converts every refresh failure into the explicit failure result.
        except Exception as exc:  # noqa: BLE001
            return _failure(self.source, exc, pages_fetched=pages_fetched)

        return ProviderCatalogSourceSuccess(
            source=self.source,
            models=tuple(models),
            pages_fetched=pages_fetched,
        )


class OpenAIProviderCatalogSource(_CursorProviderCatalogSource):
    """Inventory from OpenAI's first-party ``/v1/models`` response."""

    source = "openai"

    def _model_from_item(self, item: JsonMapping) -> ProviderCatalogModel:
        model_id = _require_nonempty_string(item.get("id"), field_name="id")
        return ProviderCatalogModel(
            provider=self.source,
            provider_model_id=model_id,
            canonical_id=f"openai/{model_id}",
            display_name=_optional_string(item.get("display_name"), field_name="display_name"),
            description=_optional_string(item.get("description"), field_name="description"),
            capabilities=_mapping_capabilities(item),
            limits=_known_limits(
                item,
                {
                    "context_window": "input_tokens",
                    "max_output_tokens": "output_tokens",
                },
            ),
            metadata=dict(item),
        )


class AnthropicProviderCatalogSource(_CursorProviderCatalogSource):
    """Inventory from Anthropic's first-party ``/v1/models`` response."""

    source = "anthropic"

    def _model_from_item(self, item: JsonMapping) -> ProviderCatalogModel:
        model_id = _require_nonempty_string(item.get("id"), field_name="id")
        return ProviderCatalogModel(
            provider=self.source,
            provider_model_id=model_id,
            canonical_id=f"anthropic/{model_id}",
            display_name=_optional_string(item.get("display_name"), field_name="display_name"),
            description=_optional_string(item.get("description"), field_name="description"),
            capabilities=_mapping_capabilities(item),
            limits=_known_limits(
                item,
                {
                    "context_window": "input_tokens",
                    "max_input_tokens": "input_tokens",
                    "max_tokens": "output_tokens",
                    "max_output_tokens": "output_tokens",
                },
            ),
            metadata=dict(item),
        )


class GeminiProviderCatalogSource:
    """Inventory from Google's first-party Gemini ``models.list`` response."""

    source = "google"

    def __init__(self, fetch_page: PageTransport) -> None:
        self._fetch_page = fetch_page

    def refresh(self) -> ProviderCatalogSourceResult:
        pages_fetched = 0
        page_token: str | None = None
        seen_tokens: set[str] = set()
        seen_models: set[str] = set()
        models: list[ProviderCatalogModel] = []
        try:
            while True:
                if pages_fetched >= _MAX_PAGES:
                    raise ValueError(f"{self.source} pagination exceeded {_MAX_PAGES} pages")
                page = _require_mapping(self._fetch_page(page_token), field_name="gemini page")
                pages_fetched += 1
                for item in _require_items(page, field_name="models"):
                    _append_unique(models, seen_models, self._model_from_item(item))

                next_token = page.get("nextPageToken")
                if next_token is None or next_token == "":
                    break
                page_token = _require_nonempty_string(next_token, field_name="nextPageToken")
                if page_token in seen_tokens:
                    raise ValueError(f"gemini pagination repeated token: {page_token}")
                seen_tokens.add(page_token)
        # See _CursorProviderCatalogSource.refresh: partial provider responses
        # must never escape regardless of the injected transport's exception type.
        except Exception as exc:  # noqa: BLE001
            return _failure(self.source, exc, pages_fetched=pages_fetched)

        return ProviderCatalogSourceSuccess(
            source=self.source,
            models=tuple(models),
            pages_fetched=pages_fetched,
        )

    def _model_from_item(self, item: JsonMapping) -> ProviderCatalogModel:
        resource_name = _require_nonempty_string(item.get("name"), field_name="name")
        if not resource_name.startswith("models/") or resource_name == "models/":
            raise ValueError("Gemini model name must use the models/{model} resource format")
        model_id = resource_name.removeprefix("models/")

        capabilities: dict[str, Any] = {}
        methods = _optional_string_list(
            item.get("supportedGenerationMethods"),
            field_name="supportedGenerationMethods",
        )
        if methods is not None:
            capabilities["supported_generation_methods"] = methods
        thinking = _optional_bool(item.get("thinking"), field_name="thinking")
        if thinking is not None:
            capabilities["thinking"] = thinking

        metadata = dict(item)
        metadata["resource_name"] = resource_name
        return ProviderCatalogModel(
            provider=self.source,
            provider_model_id=model_id,
            canonical_id=f"gemini/{model_id}",
            display_name=_optional_string(item.get("displayName"), field_name="displayName"),
            description=_optional_string(item.get("description"), field_name="description"),
            capabilities=capabilities,
            limits=_known_limits(
                item,
                {
                    "inputTokenLimit": "input_tokens",
                    "outputTokenLimit": "output_tokens",
                },
            ),
            metadata=metadata,
        )


def refresh_http_provider_catalogs(
    client: HttpClient,
    *,
    openai_api_key: str | None = None,
    anthropic_api_key: str | None = None,
    gemini_api_key: str | None = None,
) -> dict[str, ProviderCatalogSourceResult]:
    """Refresh every configured first-party HTTP inventory independently."""
    results: dict[str, ProviderCatalogSourceResult] = {}

    if openai_api_key:

        def openai_page(cursor: str | None) -> JsonMapping:
            params = {"after": cursor} if cursor is not None else None
            response = client.get(
                _OPENAI_MODELS_URL,
                headers={"Authorization": f"Bearer {openai_api_key}"},
                params=params,
            )
            response.raise_for_status()
            return _require_mapping(response.json(), field_name="openai response")

        results["openai"] = OpenAIProviderCatalogSource(openai_page).refresh()

    if anthropic_api_key:

        def anthropic_page(cursor: str | None) -> JsonMapping:
            params: dict[str, str | int] = {"limit": 1000}
            if cursor is not None:
                params["after_id"] = cursor
            response = client.get(
                _ANTHROPIC_MODELS_URL,
                headers={
                    "x-api-key": anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                },
                params=params,
            )
            response.raise_for_status()
            return _require_mapping(response.json(), field_name="anthropic response")

        results["anthropic"] = AnthropicProviderCatalogSource(anthropic_page).refresh()

    if gemini_api_key:

        def gemini_page(cursor: str | None) -> JsonMapping:
            params: dict[str, str | int] = {"pageSize": 1000}
            if cursor is not None:
                params["pageToken"] = cursor
            response = client.get(
                _GEMINI_MODELS_URL,
                headers={"x-goog-api-key": gemini_api_key},
                params=params,
            )
            response.raise_for_status()
            return _require_mapping(response.json(), field_name="gemini response")

        results["google"] = GeminiProviderCatalogSource(gemini_page).refresh()

    return results
