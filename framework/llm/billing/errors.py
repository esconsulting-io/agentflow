"""Billing failures shared by paid operations and recovery workers."""


class LLMUsageAccountingError(RuntimeError):
    """Raised when a billable provider call cannot be durably recorded."""


class ModelPricingMissingError(LLMUsageAccountingError):
    """Raised when cost-tracked chat traffic targets an unpriced model."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Model {model_name!r} is missing pricing in the AgentFlow model registry")


class ProviderChargeUnknownError(LLMUsageAccountingError):
    """The request was dispatched and may have been charged, but its charge is unknown.

    Unlike :class:`ModelPricingMissingError`, which refuses before dispatch, this
    is raised only after dispatch. The budget hold stays in place as the spend
    backstop and the outcome is uncertain, never "no charge".
    """

    def __init__(self, model_name: str, message: str) -> None:
        self.model_name = model_name
        super().__init__(message)


class ProviderCostReceiptMissingError(ProviderChargeUnknownError):
    """Raised when a provider-authoritative route omits its exact request charge."""

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name,
            f"Provider did not return an exact cost receipt for model {model_name!r}; spend was not recorded",
        )


class ProviderBillableUsageMissingError(ProviderChargeUnknownError):
    """Raised when a rate-card provider omits authoritative billable usage."""

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name, f"Provider did not return billable usage for model {model_name!r}; spend was not recorded"
        )


class ProviderServiceTierMissingError(LLMUsageAccountingError):
    """Raised when an automatic service tier cannot be identified exactly."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Provider did not report the actual service tier for model {model_name!r}")


class StreamTokenCountingError(ProviderChargeUnknownError):
    """Raised when the tiktoken fallback fails on a completed streaming turn.

    The provider returned no usage object, so manual token counting is the
    only accounting source. Swallowing the failure would record a real
    completion as ``input_tokens=0, cost=0``, so it is surfaced instead.
    """

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name, f"Fallback token counting failed for model {model_name!r} on a completed streaming turn"
        )
