"""Installation-scoped provider billing identities and immutable rate cards."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from threading import Lock
from types import MappingProxyType
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    and_,
    case,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID, insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from framework.billing.execution_charges import (
    BillableLineItem,
    ExecutionCharge,
    canonical_decimal,
    require_exact_string,
)
from framework.control_database import (
    configured_installation_id,
    control_database_configured,
    control_database_engine,
    ensure_control_database_identity,
)
from framework.llm.model_registry import get_canonical_model_id
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

ProviderBillingScopeKind = Literal["platform", "byo"]
ProviderPricingAuthorization = Literal["standard_list", "scope_bound"]
_SUPPORTED_RATE_CARD_OPERATIONS = frozenset({"chat_completion", "embedding", "rerank", "tts"})
DYNAMIC_PROVIDER_RATE_DIMENSIONS = frozenset({"cache_ttl", "long_context_tier"})
_PROVIDER_MODEL_ID_PREFIXES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        # AgentFlow's canonical Google model IDs intentionally use LiteLLM's
        # ``gemini/`` routing namespace while billing identities use ``google``.
        "google": ("gemini/",),
    }
)


class ProviderRateCardStoreError(RuntimeError):
    """Provider pricing metadata could not be persisted or loaded safely."""


class ProviderRateCardConflictError(ProviderRateCardStoreError):
    """An immutable provider billing identifier was reused for different facts."""


class ProviderRateCardPricingError(RuntimeError):
    """A captured provider rate card cannot produce one exact execution charge."""


class ProviderRateCardMissingEntryError(ProviderRateCardPricingError):
    """A meter required for an exact execution charge has no applicable rate entry."""


class ProviderRateCardAmbiguityError(ProviderRateCardPricingError):
    """Multiple equally specific rate entries apply to one billable meter."""


class ProviderRateCardModelResolutionError(ProviderRateCardMissingEntryError):
    """Provider model evidence does not identify one model in the captured card."""


def _exact_decimal(
    value: object,
    *,
    field_name: str,
    positive: bool = False,
) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    if positive and value <= 0:
        raise ValueError(f"{field_name} must be greater than zero")
    if not positive and value < 0:
        raise ValueError(f"{field_name} cannot be negative")
    return value


def _digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class ProviderBillingScope:
    """One provider account with an immutable, independently persisted pricing policy."""

    billing_scope_id: str
    provider: str
    scope_kind: ProviderBillingScopeKind
    pricing_authorization: ProviderPricingAuthorization

    def __post_init__(self) -> None:
        require_exact_string(self.billing_scope_id, field_name="billing_scope_id")
        require_exact_string(self.provider, field_name="provider")
        if self.provider != self.provider.lower():
            raise ValueError("provider must be lowercase")
        if self.scope_kind not in {"platform", "byo"}:
            raise ValueError("scope_kind must be platform or byo")
        if self.pricing_authorization not in {"standard_list", "scope_bound"}:
            raise ValueError("pricing_authorization must be standard_list or scope_bound")

    def to_record(self) -> dict[str, str]:
        return {
            "billing_scope_id": self.billing_scope_id,
            "provider": self.provider,
            "scope_kind": self.scope_kind,
            "pricing_authorization": self.pricing_authorization,
        }


@dataclass(frozen=True, slots=True)
class ProviderCredentialVersion:
    """A non-secret identifier for one observed version of scope credentials."""

    credential_version_id: str
    billing_scope_id: str

    def __post_init__(self) -> None:
        require_exact_string(self.credential_version_id, field_name="credential_version_id")
        require_exact_string(self.billing_scope_id, field_name="billing_scope_id")

    def to_record(self) -> dict[str, str]:
        return {
            "credential_version_id": self.credential_version_id,
            "billing_scope_id": self.billing_scope_id,
        }


@dataclass(frozen=True, slots=True)
class ProviderRateEntry:
    """One exact price for a provider model, operation, meter, and dimensions."""

    model: str
    operation: str
    meter: str
    unit: str
    unit_size: Decimal
    unit_price: Decimal
    dimensions: Mapping[str, str] = field(default_factory=dict)
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        require_exact_string(self.model, field_name="model")
        require_exact_string(self.operation, field_name="operation")
        if self.operation not in _SUPPORTED_RATE_CARD_OPERATIONS:
            raise ValueError(f"operation must be one of {sorted(_SUPPORTED_RATE_CARD_OPERATIONS)}")
        require_exact_string(self.meter, field_name="meter")
        require_exact_string(self.unit, field_name="unit")
        _exact_decimal(self.unit_size, field_name="unit_size", positive=True)
        _exact_decimal(self.unit_price, field_name="unit_price")
        if not isinstance(self.dimensions, Mapping):
            raise TypeError("dimensions must be a mapping of exact string keys to exact string values")
        dimensions: dict[str, str] = {}
        for key, value in self.dimensions.items():
            canonical_key = require_exact_string(key, field_name="dimension key")
            dimensions[canonical_key] = require_exact_string(value, field_name=f"dimensions[{canonical_key!r}]")
        object.__setattr__(self, "dimensions", MappingProxyType(dict(sorted(dimensions.items()))))
        object.__setattr__(self, "digest", _digest(self.canonical_payload()))

    def canonical_payload(self) -> dict[str, object]:
        return {
            "model": self.model,
            "operation": self.operation,
            "meter": self.meter,
            "unit": self.unit,
            "unit_size": canonical_decimal(self.unit_size),
            "unit_price": canonical_decimal(self.unit_price),
            "dimensions": dict(self.dimensions),
        }


@dataclass(frozen=True, slots=True)
class ProviderRateCard:
    """An immutable provider price schedule effective from one instant."""

    rate_card_id: str
    billing_scope_id: str | None
    provider: str
    source: str
    source_version: str
    currency: str
    effective_from: datetime
    entries: tuple[ProviderRateEntry, ...]
    digest: str = field(init=False)
    _entry_index: Mapping[tuple[str, str, str], tuple[ProviderRateEntry, ...]] = field(
        init=False,
        repr=False,
        compare=False,
    )
    _model_operation_index: Mapping[tuple[str, str], tuple[ProviderRateEntry, ...]] = field(
        init=False,
        repr=False,
        compare=False,
    )
    _operation_models: Mapping[str, frozenset[str]] = field(
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        require_exact_string(self.rate_card_id, field_name="rate_card_id")
        if self.billing_scope_id is not None:
            require_exact_string(self.billing_scope_id, field_name="billing_scope_id")
        require_exact_string(self.provider, field_name="provider")
        if self.provider != self.provider.lower():
            raise ValueError("provider must be lowercase")
        require_exact_string(self.source, field_name="source")
        require_exact_string(self.source_version, field_name="source_version")
        if self.currency != "USD":
            raise ValueError("currency must be exactly USD")
        if self.effective_from.tzinfo is None or self.effective_from.utcoffset() is None:
            raise ValueError("effective_from must be timezone-aware")
        if type(self.entries) is not tuple or not self.entries:
            raise ValueError("rate card must contain at least one entry")
        if any(not isinstance(entry, ProviderRateEntry) for entry in self.entries):
            raise TypeError("entries must contain only ProviderRateEntry values")
        provider_prefixes = _PROVIDER_MODEL_ID_PREFIXES.get(self.provider, (f"{self.provider}/",))
        mismatched_models = sorted(
            {entry.model for entry in self.entries if not entry.model.startswith(provider_prefixes)}
        )
        if mismatched_models:
            raise ValueError(
                f"rate card entries must use {self.provider!r}-qualified model ids; got {mismatched_models}"
            )
        entry_digests = [entry.digest for entry in self.entries]
        if len(set(entry_digests)) != len(entry_digests):
            raise ValueError("rate card cannot contain duplicate semantic entries")
        sorted_entries = tuple(sorted(self.entries, key=lambda entry: entry.digest))
        entry_index: dict[tuple[str, str, str], list[ProviderRateEntry]] = {}
        model_operation_index: dict[tuple[str, str], list[ProviderRateEntry]] = {}
        operation_models: dict[str, set[str]] = {}
        for entry in sorted_entries:
            entry_index.setdefault((entry.model, entry.operation, entry.meter), []).append(entry)
            model_operation_index.setdefault((entry.model, entry.operation), []).append(entry)
            operation_models.setdefault(entry.operation, set()).add(entry.model)
        object.__setattr__(self, "entries", sorted_entries)
        object.__setattr__(
            self,
            "_entry_index",
            MappingProxyType({key: tuple(entries) for key, entries in entry_index.items()}),
        )
        object.__setattr__(
            self,
            "_model_operation_index",
            MappingProxyType({key: tuple(entries) for key, entries in model_operation_index.items()}),
        )
        object.__setattr__(
            self,
            "_operation_models",
            MappingProxyType({key: frozenset(models) for key, models in operation_models.items()}),
        )
        object.__setattr__(self, "digest", _digest(self.canonical_payload()))

    def entries_for_model_operation(self, model: str, operation: str) -> tuple[ProviderRateEntry, ...]:
        """Return this card's entries for one model and operation without scanning."""
        return self._model_operation_index.get((model, operation), ())

    def models_for_operation(self, operation: str) -> frozenset[str]:
        """Return the models this card prices for one operation without scanning."""
        return self._operation_models.get(operation, frozenset())

    def canonical_payload(self) -> dict[str, object]:
        entries = sorted((entry.canonical_payload() for entry in self.entries), key=lambda value: _digest(value))
        return {
            "schema": "agentflow.provider_rate_card.v1",
            "billing_scope_id": self.billing_scope_id,
            "provider": self.provider,
            "source": self.source,
            "source_version": self.source_version,
            "currency": self.currency,
            "effective_from": self.effective_from.astimezone(timezone.utc).isoformat(timespec="microseconds"),
            "entries": entries,
        }


_RATE_CARD_CACHE_MAX_SIZE = 128
_rate_card_cache: OrderedDict[tuple[str, str, str], ProviderRateCard] = OrderedDict()
_rate_card_cache_lock = Lock()

RATE_CARD_HEADER_CACHE_TTL_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class _EffectiveRateCardHeader:
    """The card-selection half of one effective-rate-card resolution.

    Which card is effective for a scope changes only when a card is published,
    so this half is cached for a short window while the (already LRU-cached)
    entry hydration stays keyed by the immutable ``rate_card_id`` + digest.
    ``rate_card_id is None`` is a real answer -- the scope has no effective card
    -- and is cached like any other.
    """

    rate_card_id: str
    billing_scope_id: str | None
    provider: str
    source: str
    source_version: str
    content_digest: str
    currency: str
    effective_from: datetime


_rate_card_header_cache: TtlLruCache[tuple[str, str, str, bool], _EffectiveRateCardHeader | None] = TtlLruCache(
    max_entries=512,
    ttl_seconds=RATE_CARD_HEADER_CACHE_TTL_SECONDS,
)


def invalidate_provider_rate_card_headers() -> None:
    """Drop cached card selections after a publication changes which card wins."""
    _rate_card_header_cache.clear()


def _exact_decimal_from_fraction(value: Fraction) -> Decimal:
    """Convert a terminating base-10 fraction without using Decimal context arithmetic."""
    if value < 0:
        raise ValueError("exact charge values cannot be negative")
    denominator = value.denominator
    powers_of_two = 0
    powers_of_five = 0
    while denominator % 2 == 0:
        denominator //= 2
        powers_of_two += 1
    while denominator % 5 == 0:
        denominator //= 5
        powers_of_five += 1
    if denominator != 1:
        raise ProviderRateCardPricingError("rate entry arithmetic does not produce an exact Decimal amount")
    scale = max(powers_of_two, powers_of_five)
    coefficient = value.numerator * (2 ** (scale - powers_of_two)) * (5 ** (scale - powers_of_five))
    digits = tuple(int(digit) for digit in str(coefficient)) or (0,)
    return Decimal((0, digits, -scale))


def _select_rate_entry(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    meter: str,
    request_dimensions: Mapping[str, str],
) -> ProviderRateEntry:
    candidates = [
        entry
        for entry in rate_card._entry_index.get((model, operation, meter), ())
        if all(request_dimensions.get(key) == value for key, value in entry.dimensions.items())
    ]
    if not candidates:
        raise ProviderRateCardMissingEntryError(
            f"Provider rate card {rate_card.rate_card_id!r} has no matching entry for meter {meter!r}, "
            f"model {model!r}, and operation {operation!r}"
        )
    specificity = max(len(entry.dimensions) for entry in candidates)
    selected = [entry for entry in candidates if len(entry.dimensions) == specificity]
    if len(selected) != 1:
        raise ProviderRateCardAmbiguityError(
            f"Provider rate card {rate_card.rate_card_id!r} meter {meter!r} has equally specific matching entries "
            f"for model {model!r} and operation {operation!r}"
        )
    return selected[0]


def _line_item(*, entry: ProviderRateEntry, quantity: Decimal) -> BillableLineItem:
    amount = _exact_decimal_from_fraction(Fraction(quantity) * Fraction(entry.unit_price) / Fraction(entry.unit_size))
    return BillableLineItem(
        meter=entry.meter,
        quantity=quantity,
        unit=entry.unit,
        unit_size=entry.unit_size,
        unit_price=entry.unit_price,
        amount=amount,
        rate_entry_id=entry.digest,
        dimensions=entry.dimensions,
    )


def canonical_provider_rate_card_model_id(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
) -> str:
    """Resolve provider model evidence only within one captured card partition."""
    if not isinstance(rate_card, ProviderRateCard):
        raise TypeError("rate_card must be a ProviderRateCard")
    exact_model = require_exact_string(model, field_name="model")
    exact_operation = require_exact_string(operation, field_name="operation")
    allowed_models = rate_card.models_for_operation(exact_operation)
    candidates: set[str] = set()
    if exact_model in allowed_models:
        candidates.add(exact_model)
    registered_model = get_canonical_model_id(exact_model)
    if registered_model is not None and registered_model in allowed_models:
        candidates.add(registered_model)
    if "/" not in exact_model:
        candidates.update(
            allowed_model for allowed_model in allowed_models if allowed_model.split("/", 1)[1] == exact_model
        )

    if len(candidates) == 1:
        return candidates.pop()
    if len(candidates) > 1:
        raise ProviderRateCardModelResolutionError(
            f"Provider rate card {rate_card.rate_card_id!r} has ambiguous model evidence "
            f"{exact_model!r} for provider {rate_card.provider!r} and operation {exact_operation!r}"
        )
    raise ProviderRateCardModelResolutionError(
        f"Provider rate card {rate_card.rate_card_id!r} has unknown model evidence "
        f"{exact_model!r} for provider {rate_card.provider!r} and operation {exact_operation!r}"
    )


def price_provider_rate_card(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    meter_quantities: Mapping[str, Decimal],
) -> ExecutionCharge:
    """Price explicit meter quantities against an already captured immutable rate card."""
    if not isinstance(rate_card, ProviderRateCard):
        raise TypeError("rate_card must be a ProviderRateCard")
    exact_operation = require_exact_string(operation, field_name="operation")
    exact_model = canonical_provider_rate_card_model_id(
        rate_card=rate_card,
        model=model,
        operation=exact_operation,
    )
    if not isinstance(request_dimensions, Mapping):
        raise TypeError("request_dimensions must be a mapping of exact strings")
    dimensions: dict[str, str] = {}
    for key, value in request_dimensions.items():
        exact_key = require_exact_string(key, field_name="request dimension key")
        dimensions[exact_key] = require_exact_string(value, field_name=f"request_dimensions[{exact_key!r}]")
    if not isinstance(meter_quantities, Mapping):
        raise TypeError("meter_quantities must be a mapping of meters to Decimal quantities")
    quantities: dict[str, Decimal] = {}
    for meter, quantity in meter_quantities.items():
        exact_meter = require_exact_string(meter, field_name="meter")
        quantities[exact_meter] = _exact_decimal(quantity, field_name=f"meter_quantities[{exact_meter!r}]")
    if not quantities:
        raise ValueError("meter_quantities must contain at least one meter")

    lines = tuple(
        _line_item(
            entry=_select_rate_entry(
                rate_card=rate_card,
                model=exact_model,
                operation=exact_operation,
                meter=meter,
                request_dimensions=dimensions,
            ),
            quantity=quantities[meter],
        )
        for meter in sorted(quantities)
        if quantities[meter] != 0
    )
    if not lines:
        missing_error: ProviderRateCardMissingEntryError | None = None
        ambiguity_error: ProviderRateCardAmbiguityError | None = None
        for meter in sorted(quantities):
            try:
                selected = _select_rate_entry(
                    rate_card=rate_card,
                    model=exact_model,
                    operation=exact_operation,
                    meter=meter,
                    request_dimensions=dimensions,
                )
            except ProviderRateCardMissingEntryError as exc:
                missing_error = exc
                continue
            except ProviderRateCardAmbiguityError as exc:
                ambiguity_error = exc
                continue
            lines = (_line_item(entry=selected, quantity=Decimal("0")),)
            break
        else:
            if ambiguity_error is not None:
                raise ambiguity_error
            if missing_error is not None:
                raise missing_error
            raise ProviderRateCardMissingEntryError("No rate entry can represent the all-zero execution charge")

    total = _exact_decimal_from_fraction(sum((Fraction(line.amount) for line in lines), Fraction(0)))
    return ExecutionCharge(
        source="rate_card",
        source_reference=rate_card.rate_card_id,
        currency=rate_card.currency,
        lines=lines,
        total=total,
    )


_metadata = MetaData()
_scopes = Table(
    "provider_billing_scopes",
    _metadata,
    Column("billing_scope_id", Text, primary_key=True),
    Column("installation_id", PG_UUID(as_uuid=False), nullable=False),
    Column("provider", Text, nullable=False),
    Column("scope_kind", String(16), nullable=False),
    Column("pricing_authorization", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
_credential_versions = Table(
    "provider_credential_versions",
    _metadata,
    Column("credential_version_id", Text, primary_key=True),
    Column("billing_scope_id", Text, ForeignKey("provider_billing_scopes.billing_scope_id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
_rate_cards = Table(
    "provider_rate_cards",
    _metadata,
    Column("rate_card_id", Text, primary_key=True),
    Column("installation_id", PG_UUID(as_uuid=False), nullable=False),
    Column("billing_scope_id", Text, ForeignKey("provider_billing_scopes.billing_scope_id"), nullable=True),
    Column("catalog_snapshot_id", Text, nullable=True),
    Column("provider", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("source_version", Text, nullable=False),
    Column("content_digest", String(64), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("effective_from", DateTime(timezone=True), nullable=False),
    Column("sealed", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
_catalog_head = Table(
    "model_catalog_head",
    _metadata,
    Column("singleton_id", Integer, primary_key=True),
    Column("snapshot_id", Text, nullable=True),
)
_rate_entries = Table(
    "provider_rate_entries",
    _metadata,
    Column("rate_card_id", Text, ForeignKey("provider_rate_cards.rate_card_id"), primary_key=True),
    Column("entry_digest", String(64), primary_key=True),
    Column("model", Text, nullable=False),
    Column("operation", Text, nullable=False),
    Column("meter", Text, nullable=False),
    Column("unit", Text, nullable=False),
    Column("unit_size", Numeric(), nullable=False),
    Column("unit_price", Numeric(), nullable=False),
    Column("dimensions", JSONB, nullable=False),
)


def _require_store() -> str:
    if not control_database_configured():
        raise ProviderRateCardStoreError("AGENTFLOW_CONTROL_DATABASE_URL is required for provider rate cards")
    return configured_installation_id()


async def register_provider_billing_scope(scope: ProviderBillingScope) -> None:
    installation_id = _require_store()
    await ensure_control_database_identity()
    try:
        async with control_database_engine().begin() as connection:
            inserted = (
                await connection.execute(
                    insert(_scopes)
                    .values(
                        **scope.to_record(),
                        installation_id=installation_id,
                    )
                    .on_conflict_do_nothing(index_elements=[_scopes.c.billing_scope_id])
                    .returning(_scopes.c.billing_scope_id)
                )
            ).scalar_one_or_none()
            if inserted is not None:
                return
            existing = (
                (
                    await connection.execute(
                        select(
                            _scopes.c.installation_id,
                            _scopes.c.provider,
                            _scopes.c.scope_kind,
                            _scopes.c.pricing_authorization,
                        ).where(_scopes.c.billing_scope_id == scope.billing_scope_id)
                    )
                )
                .mappings()
                .one()
            )
            expected = {
                "installation_id": installation_id,
                "provider": scope.provider,
                "scope_kind": scope.scope_kind,
                "pricing_authorization": scope.pricing_authorization,
            }
            actual = {**existing, "installation_id": str(existing["installation_id"])}
            if actual != expected:
                raise ProviderRateCardConflictError(
                    f"Provider billing scope id {scope.billing_scope_id!r} was reused for different facts"
                )
    except ProviderRateCardStoreError:
        raise
    except (IntegrityError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Provider billing scope could not be stored: {exc}") from exc


async def register_provider_credential_version(version: ProviderCredentialVersion) -> None:
    _require_store()
    await ensure_control_database_identity()
    try:
        async with control_database_engine().begin() as connection:
            scope_exists = await connection.scalar(
                select(_scopes.c.billing_scope_id).where(
                    _scopes.c.billing_scope_id == version.billing_scope_id,
                    _scopes.c.installation_id == configured_installation_id(),
                )
            )
            if scope_exists is None:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {version.billing_scope_id!r} is not registered for this installation"
                )
            inserted = (
                await connection.execute(
                    insert(_credential_versions)
                    .values(**version.to_record())
                    .on_conflict_do_nothing(index_elements=[_credential_versions.c.credential_version_id])
                    .returning(_credential_versions.c.credential_version_id)
                )
            ).scalar_one_or_none()
            if inserted is not None:
                return
            existing_scope_id = await connection.scalar(
                select(_credential_versions.c.billing_scope_id).where(
                    _credential_versions.c.credential_version_id == version.credential_version_id
                )
            )
            if existing_scope_id != version.billing_scope_id:
                raise ProviderRateCardConflictError(
                    f"Provider credential version id {version.credential_version_id!r} was reused for a different scope"
                )
    except ProviderRateCardStoreError:
        raise
    except (IntegrityError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Provider credential version could not be stored: {exc}") from exc


async def insert_provider_rate_card_in_session(
    session: Any,
    rate_card: ProviderRateCard,
    *,
    catalog_snapshot_id: str | None = None,
) -> None:
    """Insert one immutable card using the caller's control-database transaction."""
    installation_id = _require_store()
    try:
        if catalog_snapshot_id is not None:
            require_exact_string(catalog_snapshot_id, field_name="catalog_snapshot_id")
            if rate_card.billing_scope_id is not None:
                raise ProviderRateCardStoreError("Catalog rate cards must be provider-global")
        if rate_card.billing_scope_id is not None:
            registered_provider = await session.scalar(
                select(_scopes.c.provider).where(
                    _scopes.c.billing_scope_id == rate_card.billing_scope_id,
                    _scopes.c.installation_id == installation_id,
                )
            )
            if registered_provider is None:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {rate_card.billing_scope_id!r} is not registered for this installation"
                )
            if registered_provider != rate_card.provider:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {rate_card.billing_scope_id!r} is registered for provider "
                    f"{registered_provider!r}, not {rate_card.provider!r}"
                )
        inserted = (
            await session.execute(
                insert(_rate_cards)
                .values(
                    rate_card_id=rate_card.rate_card_id,
                    installation_id=installation_id,
                    billing_scope_id=rate_card.billing_scope_id,
                    catalog_snapshot_id=catalog_snapshot_id,
                    provider=rate_card.provider,
                    source=rate_card.source,
                    source_version=rate_card.source_version,
                    content_digest=rate_card.digest,
                    currency=rate_card.currency,
                    effective_from=rate_card.effective_from,
                    sealed=False,
                )
                .on_conflict_do_nothing(index_elements=[_rate_cards.c.rate_card_id])
                .returning(_rate_cards.c.rate_card_id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            existing = (
                (
                    await session.execute(
                        select(_rate_cards.c.content_digest, _rate_cards.c.catalog_snapshot_id).where(
                            _rate_cards.c.rate_card_id == rate_card.rate_card_id
                        )
                    )
                )
                .mappings()
                .one()
            )
            if existing["content_digest"] != rate_card.digest or existing["catalog_snapshot_id"] != catalog_snapshot_id:
                raise ProviderRateCardConflictError(
                    f"Provider rate card id {rate_card.rate_card_id!r} was reused for different immutable content"
                )
            return
        await session.execute(
            insert(_rate_entries),
            [
                {
                    "rate_card_id": rate_card.rate_card_id,
                    "entry_digest": entry.digest,
                    "model": entry.model,
                    "operation": entry.operation,
                    "meter": entry.meter,
                    "unit": entry.unit,
                    "unit_size": entry.unit_size,
                    "unit_price": entry.unit_price,
                    "dimensions": dict(entry.dimensions),
                }
                for entry in rate_card.entries
            ],
        )
        sealed = (
            await session.execute(
                _rate_cards.update()
                .where(_rate_cards.c.rate_card_id == rate_card.rate_card_id, _rate_cards.c.sealed.is_(False))
                .values(sealed=True)
                .returning(_rate_cards.c.rate_card_id)
            )
        ).scalar_one_or_none()
        if sealed is None:
            raise ProviderRateCardStoreError(f"Provider rate card {rate_card.rate_card_id!r} could not be sealed")
    except ProviderRateCardStoreError:
        raise
    except IntegrityError as exc:
        raise ProviderRateCardConflictError(
            f"Provider rate card conflicts with immutable pricing facts: {exc}"
        ) from exc
    except (SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Provider rate card could not be stored: {exc}") from exc


async def insert_provider_rate_card(rate_card: ProviderRateCard) -> None:
    _require_store()
    await ensure_control_database_identity()
    try:
        async with control_database_engine().begin() as session:
            await insert_provider_rate_card_in_session(session, rate_card)
        invalidate_provider_rate_card_headers()
    except ProviderRateCardStoreError:
        raise
    except (IntegrityError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Provider rate card could not be stored: {exc}") from exc


async def insert_provider_global_rate_cards(rate_cards: Sequence[ProviderRateCard]) -> None:
    """Atomically reconcile a bounded set of immutable provider-global cards."""
    cards = tuple(rate_cards)
    if not cards:
        return
    _require_store()
    await ensure_control_database_identity()
    try:
        async with control_database_engine().begin() as session:
            for rate_card in cards:
                if rate_card.billing_scope_id is not None:
                    raise ProviderRateCardStoreError("Bulk catalog rate cards must be provider-global")
                await insert_provider_rate_card_in_session(session, rate_card)
        invalidate_provider_rate_card_headers()
    except ProviderRateCardStoreError:
        raise
    except (IntegrityError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Provider rate cards could not be stored: {exc}") from exc


async def get_effective_rate_card(
    *,
    provider: str,
    billing_scope_id: str,
    effective_at: datetime,
    include_standard_list_card: bool = True,
) -> ProviderRateCard | None:
    """Select the effective card and hydrate immutable entries once per process."""
    installation_id = _require_store()
    require_exact_string(provider, field_name="provider")
    require_exact_string(billing_scope_id, field_name="billing_scope_id")
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ValueError("effective_at must be timezone-aware")
    await ensure_control_database_identity()

    # A cached selection is at most one TTL old, so it answers "which card is
    # effective now" and nothing else. A historical or future ``effective_at``
    # asks a different question and always goes to the database.
    header_cache_key = (installation_id, billing_scope_id, provider, include_standard_list_card)
    query_age_seconds = (datetime.now(timezone.utc) - effective_at).total_seconds()
    header_cacheable = -1.0 <= query_age_seconds <= RATE_CARD_HEADER_CACHE_TTL_SECONDS
    if header_cacheable:
        cached_header = _rate_card_header_cache.get(header_cache_key)
        if cached_header is not MISSING:
            if cached_header is None:
                return None
            cached_card = _cached_rate_card(installation_id, cached_header)
            if cached_card is not None:
                return cached_card
            return await _hydrate_rate_card(installation_id=installation_id, header=cached_header)

    registered_provider = (
        select(_scopes.c.provider)
        .where(
            _scopes.c.billing_scope_id == billing_scope_id,
            _scopes.c.installation_id == installation_id,
        )
        .scalar_subquery()
    )
    registered_scope_kind = (
        select(_scopes.c.scope_kind)
        .where(
            _scopes.c.billing_scope_id == billing_scope_id,
            _scopes.c.installation_id == installation_id,
        )
        .scalar_subquery()
    )
    registered_pricing_authorization = (
        select(_scopes.c.pricing_authorization)
        .where(
            _scopes.c.billing_scope_id == billing_scope_id,
            _scopes.c.installation_id == installation_id,
        )
        .scalar_subquery()
    )
    anchor = select(
        registered_provider.label("registered_provider"),
        registered_scope_kind.label("registered_scope_kind"),
        registered_pricing_authorization.label("registered_pricing_authorization"),
    ).cte("requested_provider_scope")
    active_catalog_snapshot_id = (
        select(_catalog_head.c.snapshot_id).where(_catalog_head.c.singleton_id == 1).scalar_subquery()
    )
    scope_candidates = _rate_cards.c.billing_scope_id == billing_scope_id
    if include_standard_list_card:
        scope_candidates = or_(
            scope_candidates,
            and_(
                registered_pricing_authorization == "standard_list",
                _rate_cards.c.billing_scope_id.is_(None),
                or_(
                    _rate_cards.c.catalog_snapshot_id.is_(None),
                    _rate_cards.c.catalog_snapshot_id == active_catalog_snapshot_id,
                ),
            ),
        )
    chosen_card = (
        select(
            _rate_cards.c.rate_card_id,
            _rate_cards.c.billing_scope_id,
            _rate_cards.c.provider,
            _rate_cards.c.source,
            _rate_cards.c.source_version,
            _rate_cards.c.content_digest,
            _rate_cards.c.currency,
            _rate_cards.c.effective_from,
        )
        .where(
            _rate_cards.c.installation_id == installation_id,
            _rate_cards.c.provider == provider,
            _rate_cards.c.effective_from <= effective_at,
            _rate_cards.c.sealed.is_(True),
            scope_candidates,
        )
        .order_by(
            case((_rate_cards.c.billing_scope_id == billing_scope_id, 0), else_=1),
            _rate_cards.c.effective_from.desc(),
        )
        .limit(1)
        .cte("effective_provider_rate_card")
    )
    header_statement = select(
        anchor.c.registered_provider,
        anchor.c.registered_scope_kind,
        anchor.c.registered_pricing_authorization,
        chosen_card.c.rate_card_id,
        chosen_card.c.billing_scope_id,
        chosen_card.c.provider,
        chosen_card.c.source,
        chosen_card.c.source_version,
        chosen_card.c.content_digest,
        chosen_card.c.currency,
        chosen_card.c.effective_from,
    ).select_from(anchor.outerjoin(chosen_card, true()))
    try:
        async with control_database_engine().connect() as connection:
            row = (await connection.execute(header_statement)).mappings().one()
            if row["registered_provider"] is None:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {billing_scope_id!r} is not registered for this installation"
                )
            if row["registered_provider"] != provider:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {billing_scope_id!r} is registered for provider "
                    f"{row['registered_provider']!r}, not {provider!r}"
                )
            if row["registered_scope_kind"] not in {"platform", "byo"}:
                raise ProviderRateCardStoreError(f"Provider billing scope {billing_scope_id!r} has invalid scope kind")
            if row["registered_pricing_authorization"] not in {"standard_list", "scope_bound"}:
                raise ProviderRateCardStoreError(
                    f"Provider billing scope {billing_scope_id!r} has invalid pricing authorization"
                )
    except ProviderRateCardStoreError:
        raise
    except (SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Effective provider rate card could not be loaded: {exc}") from exc

    header = (
        None
        if row["rate_card_id"] is None
        else _EffectiveRateCardHeader(
            rate_card_id=str(row["rate_card_id"]),
            billing_scope_id=row["billing_scope_id"],
            provider=str(row["provider"]),
            source=str(row["source"]),
            source_version=str(row["source_version"]),
            content_digest=str(row["content_digest"]),
            currency=str(row["currency"]),
            effective_from=row["effective_from"],
        )
    )
    if header_cacheable:
        _rate_card_header_cache.set(header_cache_key, header)
    if header is None:
        return None
    cached_card = _cached_rate_card(installation_id, header)
    if cached_card is not None:
        return cached_card
    return await _hydrate_rate_card(installation_id=installation_id, header=header)


def _cached_rate_card(installation_id: str, header: _EffectiveRateCardHeader) -> ProviderRateCard | None:
    cache_key = (installation_id, header.rate_card_id, header.content_digest)
    with _rate_card_cache_lock:
        cached = _rate_card_cache.get(cache_key)
        if cached is not None:
            _rate_card_cache.move_to_end(cache_key)
        return cached


async def _hydrate_rate_card(*, installation_id: str, header: _EffectiveRateCardHeader) -> ProviderRateCard:
    """Load one card's immutable entries and verify them against its digest."""
    try:
        async with control_database_engine().connect() as connection:
            rows = (
                (
                    await connection.execute(
                        select(
                            _rate_entries.c.entry_digest,
                            _rate_entries.c.model,
                            _rate_entries.c.operation,
                            _rate_entries.c.meter,
                            _rate_entries.c.unit,
                            _rate_entries.c.unit_size,
                            _rate_entries.c.unit_price,
                            _rate_entries.c.dimensions,
                        )
                        .where(_rate_entries.c.rate_card_id == header.rate_card_id)
                        .order_by(_rate_entries.c.entry_digest)
                    )
                )
                .mappings()
                .all()
            )
    except (SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ProviderRateCardStoreError(f"Effective provider rate card could not be loaded: {exc}") from exc

    entries = tuple(
        ProviderRateEntry(
            model=str(row["model"]),
            operation=str(row["operation"]),
            meter=str(row["meter"]),
            unit=str(row["unit"]),
            unit_size=row["unit_size"],
            unit_price=row["unit_price"],
            dimensions=row["dimensions"],
        )
        for row in rows
    )
    rate_card = ProviderRateCard(
        rate_card_id=header.rate_card_id,
        billing_scope_id=header.billing_scope_id,
        provider=header.provider,
        source=header.source,
        source_version=header.source_version,
        currency=header.currency,
        effective_from=header.effective_from,
        entries=entries,
    )
    if rate_card.digest != header.content_digest:
        raise ProviderRateCardStoreError(
            f"Stored provider rate card {rate_card.rate_card_id!r} does not match its immutable digest"
        )
    cache_key = (installation_id, header.rate_card_id, header.content_digest)
    with _rate_card_cache_lock:
        _rate_card_cache[cache_key] = rate_card
        _rate_card_cache.move_to_end(cache_key)
        while len(_rate_card_cache) > _RATE_CARD_CACHE_MAX_SIZE:
            _rate_card_cache.popitem(last=False)
    return rate_card


__all__ = [
    "DYNAMIC_PROVIDER_RATE_DIMENSIONS",
    "ProviderBillingScope",
    "ProviderBillingScopeKind",
    "ProviderPricingAuthorization",
    "ProviderCredentialVersion",
    "ProviderRateCard",
    "ProviderRateCardAmbiguityError",
    "ProviderRateCardConflictError",
    "ProviderRateCardMissingEntryError",
    "ProviderRateCardModelResolutionError",
    "ProviderRateCardPricingError",
    "ProviderRateCardStoreError",
    "ProviderRateEntry",
    "canonical_provider_rate_card_model_id",
    "get_effective_rate_card",
    "insert_provider_rate_card",
    "insert_provider_global_rate_cards",
    "insert_provider_rate_card_in_session",
    "invalidate_provider_rate_card_headers",
    "price_provider_rate_card",
    "register_provider_billing_scope",
    "register_provider_credential_version",
]
