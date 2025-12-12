"""AWS Secrets Manager integration for default Syncly API keys"""
import boto3
import json
import os
from botocore.exceptions import ClientError
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Valid LLM providers
VALID_PROVIDERS = {'openai', 'anthropic', 'google', 'xai'}


class SecretsManagerService:
    """
    Manages default Syncly API keys from AWS Secrets Manager with caching.
    
    These are Syncly's default API keys used as fallback when tenants
    don't provide their own keys. Stored in AWS Secrets Manager for security.
    """
    
    def __init__(self):
        self.region = os.getenv('AWS_REGION', 'us-east-1')
        self.environment = os.getenv('ENVIRONMENT', 'development')
        self.client = boto3.client('secretsmanager', region_name=self.region)
        self._cache = {}
    
    def get_api_key(self, provider: str) -> str | None:
        """
        Get default Syncly API key for provider from AWS Secrets Manager.
        
        Secret format: syncly/{environment}/llm/{provider}
        Secret value: {"api_key": "sk-..."}
        
        Uses instance-level caching to avoid repeated AWS API calls.
        
        Args:
            provider: LLM provider (openai, anthropic, google, xai)
            
        Returns:
            API key string or None if not found
            
        Raises:
            ValueError: If provider is not valid
        """
        # Validate provider
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Invalid provider: {provider}. Must be one of {VALID_PROVIDERS}")
        
        # Check cache first
        if provider in self._cache:
            logger.debug(f"Using cached API key for provider: {provider}")
            return self._cache[provider]
        
        secret_name = f"syncly/{self.environment}/llm/{provider}"
        
        try:
            # Call AWS Secrets Manager API
            response = self.client.get_secret_value(SecretId=secret_name)
            
            # Parse JSON secret value
            try:
                secret = json.loads(response['SecretString'])
            except json.JSONDecodeError as e:
                logger.error(f"Invalid JSON in secret {secret_name}: {e}")
                return None
            
            # Extract API key
            api_key = secret.get('api_key')
            
            if not api_key:
                logger.warning(f"No api_key field found in secret {secret_name}")
                return None
            
            # Cache the result
            self._cache[provider] = api_key
            logger.debug(f"Retrieved and cached default API key for provider: {provider}")
            return api_key
            
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code', 'Unknown')
            
            if error_code == 'ResourceNotFoundException':
                logger.warning(f"Secret not found: {secret_name}")
                return None
            elif error_code == 'AccessDeniedException':
                logger.error(f"Access denied to secret {secret_name}. Check AWS permissions.")
                return None
            else:
                logger.error(f"AWS error fetching secret {secret_name}: {error_code} - {e}")
                return None
                
        except Exception as e:
            # Catch-all for unexpected errors
            logger.error(f"Unexpected error fetching secret for {provider}: {type(e).__name__}: {e}")
            return None
    
    def invalidate_cache(self):
        """Clear cached secrets to force refresh"""
        self._cache.clear()
        logger.info("Secrets cache invalidated")


