"""Shared image request contracts; options come from the normal model catalog."""

from pydantic import BaseModel, ConfigDict

from agentflow_core.llm.model_registry import (
    get_model_spec,
    validate_image_generation_model_id,
)


class ImageGenerationError(RuntimeError):
    """Generation failed; never automatically redispatch a potentially paid request."""


class ImageModelUnavailableError(ImageGenerationError):
    """The provider explicitly rejected the model before generating an image."""


class ImageGenerationOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    size: str | None = None
    quality: str | None = None
    aspect_ratio: str | None = None
    background: str | None = None
    output_format: str = "png"

    def for_model(self, model: str) -> "ImageGenerationOptions":
        validate_image_generation_model_id(model)
        spec = get_model_spec(model)
        capabilities = spec.image_generation if spec is not None else None
        if capabilities is None:  # Unreachable: the validator only accepts models with image capabilities.
            raise ValueError(f"Model {model!r} does not support image generation")
        selected = self.model_copy(
            update={
                "size": self.size if self.size is not None else capabilities.default_size,
                "quality": self.quality if self.quality is not None else capabilities.default_quality,
            }
        )
        for field, allowed in (
            ("size", capabilities.sizes),
            ("quality", capabilities.qualities),
            ("aspect_ratio", capabilities.aspect_ratios),
            ("background", capabilities.backgrounds),
            ("output_format", capabilities.output_formats),
        ):
            value = getattr(selected, field)
            if value is not None and value not in allowed:
                raise ImageGenerationError(
                    f"{model} does not support {field}={value!r}. Supported values: {', '.join(allowed) or 'none'}."
                )
        if selected.background == "transparent" and selected.output_format == "jpeg":
            raise ImageGenerationError("JPEG does not support a transparent background.")
        return selected
