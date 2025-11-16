"""
Icon URL Resolution Utilities

Provides utilities for resolving icon identifiers to URLs based on icon type.
Supports Heroicons, custom SVGs, provider logos, emojis, and external URLs.
"""
from framework.models.enums import IconType


class IconResolver:
    """Resolves icon identifiers to appropriate URLs or representations."""
    
    # Base URL for assets (can be overridden for CDN or external hosting)
    ASSETS_BASE_URL = "/assets"
    
    @classmethod
    def resolve_icon_url(
        cls,
        icon: str | None,
        icon_type: str | None = None,
        variant: str | None = None
    ) -> dict[str, str | None]:
        """
        Resolve icon identifier to URL or representation.
        
        Args:
            icon: Icon identifier (e.g., "salesforce", "envelope", "📚")
            icon_type: Icon type (heroicon, custom, provider, emoji, url)
            variant: Icon variant (e.g., "white", "black" for providers)
        
        Returns:
            dict with:
                - type: Icon type (heroicon, custom, provider, emoji, url)
                - icon: Original icon identifier
                - url: URL to icon resource (None for heroicons and emojis)
                - display: Display value (icon identifier for heroicons, emoji char for emoji)
        """
        if not icon:
            # Return default icon
            return {
                "type": IconType.HEROICON.value,
                "icon": "beaker",
                "url": None,
                "display": "beaker"
            }
        
        # Default to heroicon if type not specified
        resolved_type = icon_type or IconType.HEROICON.value
        
        # Handle each icon type
        if resolved_type == IconType.HEROICON.value:
            return cls._resolve_heroicon(icon)
        elif resolved_type == IconType.CUSTOM.value:
            return cls._resolve_custom_svg(icon)
        elif resolved_type == IconType.PROVIDER.value:
            return cls._resolve_provider_icon(icon, variant)
        elif resolved_type == IconType.EMOJI.value:
            return cls._resolve_emoji(icon)
        elif resolved_type == IconType.URL.value:
            return cls._resolve_url(icon)
        else:
            # Unknown type, fallback to heroicon
            return cls._resolve_heroicon(icon)
    
    @classmethod
    def _resolve_heroicon(cls, icon: str) -> dict[str, str | None]:
        """Resolve Heroicon identifier (frontend handles rendering)."""
        return {
            "type": IconType.HEROICON.value,
            "icon": icon,
            "url": None,
            "display": icon
        }
    
    @classmethod
    def _resolve_custom_svg(cls, icon: str) -> dict[str, str | None]:
        """Resolve custom SVG from /assets/icons/tools/."""
        # Clean icon identifier (remove .svg if present)
        clean_icon = icon.replace('.svg', '')
        
        return {
            "type": IconType.CUSTOM.value,
            "icon": clean_icon,
            "url": f"{cls.ASSETS_BASE_URL}/icons/tools/{clean_icon}.svg",
            "display": clean_icon
        }
    
    @classmethod
    def _resolve_provider_icon(cls, icon: str, variant: str | None = None) -> dict[str, str | None]:
        """Resolve LLM provider icon from /assets/icons/providers/."""
        # Clean icon identifier
        clean_icon = icon.replace('.svg', '')
        
        # Use white variant by default (for dark backgrounds)
        icon_variant = variant or "white"
        
        return {
            "type": IconType.PROVIDER.value,
            "icon": clean_icon,
            "url": f"{cls.ASSETS_BASE_URL}/icons/providers/{clean_icon}_{icon_variant}.svg",
            "display": clean_icon,
            "variant": icon_variant
        }
    
    @classmethod
    def _resolve_emoji(cls, icon: str) -> dict[str, str | None]:
        """Resolve emoji character."""
        return {
            "type": IconType.EMOJI.value,
            "icon": icon,
            "url": None,
            "display": icon
        }
    
    @classmethod
    def _resolve_url(cls, icon: str) -> dict[str, str | None]:
        """Resolve external URL."""
        return {
            "type": IconType.URL.value,
            "icon": icon,
            "url": icon,
            "display": icon
        }
    
    @classmethod
    def get_icon_metadata(
        cls,
        icon: str | None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None
    ) -> dict:
        """
        Get complete icon metadata for API responses.
        
        Args:
            icon: Icon identifier
            icon_type: Icon type
            icon_color: Icon color hint
            icon_variant: Icon variant (outline, solid, or provider variant)
            animation_type: Animation type
        
        Returns:
            Complete icon metadata dict ready for API response
        """
        resolved = cls.resolve_icon_url(icon, icon_type, icon_variant)
        
        return {
            **resolved,
            "color": icon_color,
            "variant": icon_variant,
            "animation": animation_type
        }
    
    @classmethod
    def set_assets_base_url(cls, base_url: str):
        """
        Set custom base URL for assets (e.g., CDN).
        
        Args:
            base_url: Base URL without trailing slash (e.g., "https://cdn.example.com")
        """
        cls.ASSETS_BASE_URL = base_url.rstrip('/')


# Convenience function for quick resolution
def resolve_icon(
    icon: str | None,
    icon_type: str | None = None,
    **kwargs
) -> dict[str, str | None]:
    """
    Quick icon resolution function.
    
    Args:
        icon: Icon identifier
        icon_type: Icon type
        **kwargs: Additional metadata (color, variant, animation)
    
    Returns:
        Icon metadata dict
    """
    return IconResolver.get_icon_metadata(icon, icon_type, **kwargs)

