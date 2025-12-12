"""Encryption utilities for tenant API keys using AES-256-GCM"""
import os
import json
import binascii
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from base64 import b64encode, b64decode
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class EncryptionService:
    """
    Handles encryption/decryption of sensitive data like API keys.
    
    IMPORTANT: The ENCRYPTION_KEY is Syncly's master key (stored in environment).
    Clients only provide their API keys in plaintext - we encrypt them using
    our master key before storing in the database.
    """
    
    def __init__(self):
        # Get encryption key from environment (should be 32 bytes hex)
        # This is Syncly's master encryption key, NOT provided by clients
        key_hex = os.getenv('ENCRYPTION_KEY')
        if not key_hex:
            raise ValueError("ENCRYPTION_KEY environment variable not set")
        
        # Validate hex format before conversion
        try:
            self.key = bytes.fromhex(key_hex)
        except (ValueError, binascii.Error) as e:
            raise ValueError(f"ENCRYPTION_KEY must be a valid hex string: {e}")
        
        if len(self.key) != 32:
            raise ValueError("ENCRYPTION_KEY must be 32 bytes (64 hex characters)")
        
        self.aesgcm = AESGCM(self.key)
        logger.debug("EncryptionService initialized successfully")
    
    def encrypt(self, plaintext: str) -> str:
        """
        Encrypt a string and return as base64-encoded JSON.
        
        Args:
            plaintext: String to encrypt (e.g., tenant's API key)
            
        Returns:
            JSON string with {"nonce": "...", "ciphertext": "..."}
            
        Raises:
            ValueError: If plaintext is not a string or is None
        """
        if plaintext is None:
            raise ValueError("Cannot encrypt None value")
        
        if not isinstance(plaintext, str):
            raise ValueError(f"Plaintext must be a string, got {type(plaintext).__name__}")
        
        if not plaintext:
            # Return empty string for empty input (consistent behavior)
            return ""
        
        # Generate random nonce (96 bits for GCM)
        # Each encryption gets a unique nonce - critical for security
        nonce = os.urandom(12)
        
        # Encrypt using AES-256-GCM
        # GCM provides authenticated encryption (detects tampering)
        ciphertext = self.aesgcm.encrypt(nonce, plaintext.encode('utf-8'), None)
        
        # Return as JSON with base64-encoded values
        # Base64 encoding allows us to store binary data as text in database
        encrypted_data = {
            'nonce': b64encode(nonce).decode('utf-8'),
            'ciphertext': b64encode(ciphertext).decode('utf-8'),
        }
        
        return json.dumps(encrypted_data)
    
    def decrypt(self, encrypted_json: str) -> str:
        """
        Decrypt a JSON string produced by encrypt().
        
        Args:
            encrypted_json: JSON string with nonce and ciphertext
            
        Returns:
            Decrypted plaintext string
            
        Raises:
            ValueError: If decryption fails (invalid format, tampering, etc.)
        """
        if not encrypted_json:
            return ""
        
        try:
            # Parse JSON
            data = json.loads(encrypted_json)
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON format in encrypted data: {e}")
            raise ValueError("Invalid encrypted data format: not valid JSON")
        
        # Validate required fields exist
        if 'nonce' not in data or 'ciphertext' not in data:
            logger.error("Missing required fields in encrypted data")
            raise ValueError("Invalid encrypted data format: missing nonce or ciphertext")
        
        try:
            # Decode base64-encoded values
            nonce = b64decode(data['nonce'])
            ciphertext = b64decode(data['ciphertext'])
        except (binascii.Error, ValueError) as e:
            logger.error(f"Invalid base64 encoding in encrypted data: {e}")
            raise ValueError("Invalid encrypted data format: invalid base64 encoding")
        
        try:
            # Decrypt using AES-256-GCM
            # GCM will raise InvalidTag if data was tampered with
            plaintext = self.aesgcm.decrypt(nonce, ciphertext, None)
            return plaintext.decode('utf-8')
        except InvalidTag as e:
            # This means the data was tampered with or wrong key used
            logger.error("Decryption failed: authentication tag invalid (data may be tampered)")
            raise ValueError("Decryption failed: invalid or tampered data")
        except Exception as e:
            # Catch-all for other decryption errors
            logger.error(f"Decryption failed with unexpected error: {type(e).__name__}: {e}")
            raise ValueError("Decryption failed: unexpected error")


# Global instance
_encryption_service = None


def get_encryption_service() -> EncryptionService:
    """Get or create global encryption service instance"""
    global _encryption_service
    if _encryption_service is None:
        _encryption_service = EncryptionService()
    return _encryption_service


