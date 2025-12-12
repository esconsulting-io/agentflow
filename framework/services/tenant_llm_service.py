"""Tenant-aware LLM configuration and API key management"""
import uuid
from datetime import datetime
import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from framework.database.connection import get_database
from framework.database.migration_models import LLMConfigurationModel, TenantSettings
from framework.services.secrets_manager import SecretsManagerService
from framework.utils.encryption import get_encryption_service
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class TenantLLMService:
    """Manages tenant-specific LLM configurations and API keys"""
    
    def __init__(self):
        self.secrets_manager = SecretsManagerService()
        self._encryption = None  # Lazy-loaded only when needed
    
    def _get_encryption(self):
        """Lazy-load encryption service only when needed (for tenant keys)"""
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as e:
                logger.warning(f"Encryption service not available: {e}. Tenant-provided API keys will not work.")
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to use tenant-provided API keys. "
                    "Set ENCRYPTION_KEY to a 64-character hex string (32 bytes)."
                ) from e
        return self._encryption
    
    async def get_api_key(self, tenant_id: str, provider: str) -> str | None:
        """
        Get API key for tenant and provider.
        
        Behavior depends on tenant's opt-in status:
        - If tenant uses custom keys: ONLY return tenant key (never fallback to Syncly)
        - If tenant uses Syncly keys: ONLY return Syncly key (never check database)
        
        Args:
            tenant_id: Tenant identifier
            provider: LLM provider (openai, anthropic, google, xai)
            
        Returns:
            API key string or None
        """
        # Check if tenant has opted in to use custom API keys
        uses_custom_keys = await self._tenant_uses_custom_keys(tenant_id)
        
        if uses_custom_keys:
            # Tenant opted in: ONLY use their custom key, never fallback
            tenant_key = await self._get_tenant_key(tenant_id, provider)
            if tenant_key:
                logger.debug(f"Using tenant custom key for {tenant_id}/{provider}")
                return tenant_key
            else:
                # Tenant opted in but key not found - this is an error condition
                logger.error(
                    f"Tenant {tenant_id} opted in to use custom keys but no key found for provider {provider}. "
                    "This should not happen - tenant must provide their own key."
                )
                return None
        else:
            # Tenant NOT opted in: ONLY use Syncly default key, skip database lookup
            default_key = self.secrets_manager.get_api_key(provider)
            if default_key:
                logger.debug(f"Using default Syncly key for {tenant_id}/{provider}")
                return default_key
            else:
                logger.warning(f"No default Syncly API key available for provider {provider}")
                return None
    
    async def _tenant_uses_custom_keys(self, tenant_id: str) -> bool:
        """
        Check if tenant has opted in to use custom API keys.
        
        Checks tenant_settings for 'use_custom_llm_keys' flag.
        Defaults to False if not set (tenant uses Syncly keys by default).
        
        Args:
            tenant_id: Tenant identifier (can be UUID string or Auth0 tenant ID)
            
        Returns:
            True if tenant uses custom keys, False otherwise
        """
        db = await get_database()
        
        try:
            async with db.async_session_factory() as session:
                # Try to find tenant settings by tenant_id (could be UUID or string)
                # First try as UUID
                try:
                    import uuid as uuid_lib
                    tenant_uuid = uuid_lib.UUID(tenant_id)
                    result = await session.execute(
                        sa.select(TenantSettings).where(
                            TenantSettings.tenant_id == tenant_uuid
                        )
                    )
                except (ValueError, TypeError):
                    # tenant_id is not a UUID, might be Auth0 tenant ID
                    # For now, check if tenant has any active custom keys as proxy
                    # TODO: Add proper mapping between Auth0 tenant_id and UUID
                    result = await session.execute(
                        sa.select(LLMConfigurationModel).where(
                            sa.and_(
                                LLMConfigurationModel.tenant_id == tenant_id,
                                LLMConfigurationModel.key_source == 'tenant',
                                LLMConfigurationModel.is_active == True,
                                LLMConfigurationModel.deleted_at.is_(None),
                            )
                        ).limit(1)
                    )
                    # If they have any tenant-provided keys, they're opted in
                    has_keys = result.scalar_one_or_none() is not None
                    if has_keys:
                        logger.debug(f"Tenant {tenant_id} has custom keys - opted in")
                        return True
                    return False
                
                settings = result.scalar_one_or_none()
                if not settings:
                    # No settings found - default to Syncly keys
                    return False
                
                # Check JSONB settings for flag
                settings_dict = settings.settings if isinstance(settings.settings, dict) else {}
                use_custom = settings_dict.get('use_custom_llm_keys', False)
                
                logger.debug(f"Tenant {tenant_id} use_custom_llm_keys: {use_custom}")
                return bool(use_custom)
                
        except ProgrammingError as e:
            # Tables don't exist yet - default to Syncly keys
            if "does not exist" in str(e):
                logger.debug(f"Tenant settings table not found - defaulting to Syncly keys for {tenant_id}")
                return False
            raise
        except Exception as e:
            # On any error, default to Syncly keys (safe fallback)
            logger.warning(f"Error checking tenant custom keys flag for {tenant_id}: {e}. Defaulting to Syncly keys.")
            return False
    
    async def _set_tenant_uses_custom_keys_in_session(
        self, 
        tenant_id: str, 
        use_custom: bool, 
        session
    ) -> None:
        """
        Set the tenant's opt-in flag for using custom API keys (within existing session).
        
        Args:
            tenant_id: Tenant identifier
            use_custom: True to use custom keys, False to use Syncly keys
            session: Database session (must be active)
        """
        try:
            import uuid as uuid_lib
            tenant_uuid = uuid_lib.UUID(tenant_id)
            
            # Try to find existing settings
            result = await session.execute(
                sa.select(TenantSettings).where(
                    TenantSettings.tenant_id == tenant_uuid
                )
            )
            settings = result.scalar_one_or_none()
            
            if settings:
                # Update existing settings
                settings_dict = settings.settings if isinstance(settings.settings, dict) else {}
                settings_dict['use_custom_llm_keys'] = use_custom
                settings.settings = settings_dict
                logger.info(f"Updated tenant {tenant_id} use_custom_llm_keys to {use_custom}")
            else:
                # TenantSettings record doesn't exist - tenant might use Auth0 tenant_id
                # In this case, the presence/absence of tenant keys serves as the flag
                logger.debug(
                    f"Tenant {tenant_id} TenantSettings not found. "
                    f"Opt-in status will be determined by presence of custom keys."
                )
        except (ValueError, TypeError):
            # tenant_id is not a UUID - might be Auth0 tenant ID
            # In this case, the presence/absence of tenant keys serves as the flag
            logger.debug(
                f"Tenant {tenant_id} uses Auth0 tenant_id format. "
                f"Opt-in status determined by presence of custom keys (use_custom={use_custom})."
            )
        except Exception as e:
            logger.warning(f"Error setting tenant custom keys flag for {tenant_id}: {e}")
            # Don't raise - this is not critical
    
    async def set_tenant_uses_custom_keys(self, tenant_id: str, use_custom: bool) -> None:
        """
        Public method to set tenant's opt-in flag for using custom API keys.
        
        Args:
            tenant_id: Tenant identifier
            use_custom: True to use custom keys, False to use Syncly keys
        """
        db = await get_database()
        async with db.async_session_factory() as session:
            await self._set_tenant_uses_custom_keys_in_session(tenant_id, use_custom, session)
            await session.commit()
    
    async def _get_tenant_key(self, tenant_id: str, provider: str) -> str | None:
        """Fetch and decrypt tenant API key from database"""
        db = await get_database()
        
        try:
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.select(LLMConfigurationModel).where(
                        sa.and_(
                            LLMConfigurationModel.tenant_id == tenant_id,
                            LLMConfigurationModel.provider == provider,
                            LLMConfigurationModel.is_active == True,
                            LLMConfigurationModel.key_source == 'tenant',
                            LLMConfigurationModel.encrypted_api_key.isnot(None),
                            LLMConfigurationModel.deleted_at.is_(None),
                        )
                    )
                )
                config = result.scalar_one_or_none()
                
                if not config or not config.encrypted_api_key:
                    return None
                
                # Decrypt the API key - gracefully fall back to default keys if encryption unavailable
                try:
                    return self._get_encryption().decrypt(config.encrypted_api_key)
                except ValueError as e:
                    # Encryption not configured or decryption failed - fall back to default keys
                    logger.warning(
                        f"Cannot decrypt tenant API key for {tenant_id}/{provider}: {e}. "
                        "Falling back to default Syncly API keys."
                    )
                    return None
                except Exception as e:
                    # Other decryption errors - log and fall back
                    logger.error(f"Failed to decrypt API key for {tenant_id}/{provider}: {e}")
                    return None
        except ProgrammingError as e:
            # Table doesn't exist yet - migration hasn't been run
            # This is fine, just fall back to default keys
            if "does not exist" in str(e) or "llm_configurations" in str(e).lower():
                logger.debug(
                    f"llm_configurations table not found (migration may not be run). "
                    f"Falling back to default Syncly API keys for {tenant_id}/{provider}."
                )
                return None
            # Re-raise other database errors
            raise
    
    async def save_tenant_key(
        self,
        tenant_id: str,
        provider: str,
        api_key: str,
        user_id: str,
        model_preferences: dict | None = None
    ) -> LLMConfigurationModel:
        """
        Save or update tenant API key configuration.
        
        Automatically opts tenant in to use custom keys when saving their first key.
        
        Args:
            tenant_id: Tenant identifier
            provider: LLM provider
            api_key: API key to encrypt and store
            user_id: User ID for audit trail
            model_preferences: Optional model preferences dict
            
        Returns:
            LLMConfigurationModel instance
        """
        db = await get_database()
        encrypted_key = self._get_encryption().encrypt(api_key)
        
        async with db.async_session_factory() as session:
            # Check if config exists
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.tenant_id == tenant_id,
                        LLMConfigurationModel.provider == provider,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            existing = result.scalar_one_or_none()
            
            is_new_key = existing is None
            
            if existing:
                # Update existing
                existing.encrypted_api_key = encrypted_key
                existing.key_source = 'tenant'
                existing.model_preferences = model_preferences
                existing.updated_by_user_id = user_id
                existing.is_active = True
                logger.info(f"Updated LLM config for {tenant_id}/{provider}")
            else:
                # Create new
                existing = LLMConfigurationModel(
                    uuid=str(uuid.uuid4()),
                    tenant_id=tenant_id,
                    provider=provider,
                    encrypted_api_key=encrypted_key,
                    key_source='tenant',
                    model_preferences=model_preferences,
                    is_active=True,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
                session.add(existing)
                logger.info(f"Created new LLM config for {tenant_id}/{provider}")
            
            # Auto-opt-in tenant to use custom keys when saving first key
            if is_new_key:
                try:
                    await self._set_tenant_uses_custom_keys_in_session(tenant_id, True, session)
                except Exception as e:
                    # Don't fail the save if we can't set the flag
                    logger.warning(f"Could not auto-opt-in tenant {tenant_id}: {e}")
            
            await session.commit()
            await session.refresh(existing)
            return existing
    
    async def get_tenant_configurations(self, tenant_id: str) -> list[LLMConfigurationModel]:
        """
        Get all active LLM configurations for a tenant.
        
        Args:
            tenant_id: Tenant identifier
            
        Returns:
            List of LLMConfigurationModel instances
        """
        db = await get_database()
        
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.tenant_id == tenant_id,
                        LLMConfigurationModel.is_active == True,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            return list(result.scalars().all())
    
    async def delete_tenant_key(self, tenant_id: str, config_uuid: str, user_id: str) -> bool:
        """
        Soft delete a tenant LLM configuration.
        
        Args:
            tenant_id: Tenant identifier
            config_uuid: Configuration UUID
            user_id: User ID for audit trail
            
        Returns:
            True if deleted, False if not found
        """
        db = await get_database()
        
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(LLMConfigurationModel).where(
                    sa.and_(
                        LLMConfigurationModel.tenant_id == tenant_id,
                        LLMConfigurationModel.uuid == config_uuid,
                        LLMConfigurationModel.deleted_at.is_(None),
                    )
                )
            )
            config = result.scalar_one_or_none()
            
            if not config:
                return False
            
            # Soft delete
            config.deleted_at = datetime.utcnow()
            config.updated_by_user_id = user_id
            await session.commit()
            
            logger.info(f"Deleted LLM config {config_uuid} for {tenant_id}")
            return True


