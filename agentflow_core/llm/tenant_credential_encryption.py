"""Identity-bound encryption and decoding for tenant LLM configurations."""

from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.llm.providers.bedrock_access import (
    BEDROCK_PROVIDER_ID,
    BedrockCredentialPayload,
    decode_bedrock_payload,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.encryption import EncryptionService, get_encryption_service

logger = get_logger()


class TenantCredentialEncryptionMixin:
    """Own the lazy cipher and fail-closed credential decoding used by the LLM service."""

    _encryption: EncryptionService | None = None

    def _get_encryption(self) -> EncryptionService:
        """Lazy-load encryption service only when needed (for tenant keys)"""
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as e:
                logger.warning(
                    f"Encryption service unavailable ({type(e).__name__}); tenant API keys will not work.",
                    event="llm.tenant_encryption_unavailable",
                )
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to use tenant-provided API keys. "
                    "Set ENCRYPTION_KEY to a 64-character hex string (32 bytes)."
                ) from e
        return self._encryption

    def _decrypt_tenant_api_key(
        self, tenant_id: str, provider: str, configuration_id: str, encrypted_api_key: str
    ) -> str | None:
        """Decrypt one already-fetched tenant provider configuration."""
        try:
            return self._get_encryption().decrypt(
                encrypted_api_key,
                associated_data=secret_associated_data(
                    "llm_configuration", configuration_id, provider, tenant=tenant_id
                ),
            )
        except ValueError as e:
            logger.warning(
                f"Cannot decrypt tenant API key for {tenant_id}/{provider} ({type(e).__name__}); BYO key unusable.",
                event="llm.tenant_api_key_decrypt_failed",
            )
            return None
        except (TypeError, RuntimeError) as e:
            logger.error(
                f"Failed to decrypt API key for {tenant_id}/{provider}: {type(e).__name__}",
                event="llm.tenant_api_key_decrypt_failed",
            )
            return None

    def _decode_tenant_bedrock_credentials(
        self,
        tenant_id: str,
        configuration_id: str,
        encrypted_api_key: str,
    ) -> BedrockCredentialPayload | None:
        try:
            decrypted = self._get_encryption().decrypt(
                encrypted_api_key,
                associated_data=secret_associated_data(
                    "llm_configuration", configuration_id, BEDROCK_PROVIDER_ID, tenant=tenant_id
                ),
            )
            return decode_bedrock_payload(decrypted)
        except ValueError as e:
            logger.warning(
                f"Cannot decrypt tenant Bedrock credentials for {tenant_id}: {type(e).__name__}.",
                event="llm.tenant_bedrock_decrypt_failed",
            )
            return None
        except (TypeError, RuntimeError) as e:
            logger.error(
                f"Failed to decrypt Bedrock credentials for {tenant_id}: {type(e).__name__}",
                event="llm.tenant_bedrock_decrypt_failed",
            )
            return None
