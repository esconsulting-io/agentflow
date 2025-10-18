"""Conversation title generation service with database integration."""

from framework.llm.llm_protocol import LLMService
from framework.logging.enhanced_logger import get_logger
from framework.services.service_registry import ServiceRegistry

logger = get_logger()


class ConversationTitleService:
    """Service for generating conversation titles from user messages with database persistence."""

    def __init__(self, llm_service: LLMService | None = None):
        self.llm_service = llm_service
        # In-memory cache for conversation titles (for performance)
        self._conversation_titles: dict[str, str] = {}

    async def generate_title(self, message: str, conversation_id: str, max_length: int = 50) -> str | None:
        """Generate a concise title for a conversation based on the first user message.

        Args:
            message: The first user message in the conversation.
            conversation_id: The conversation ID to associate with the title.
            max_length: The maximum length of the generated title.

        Returns:
            A concise title for the conversation, or None if generation fails.
        """
        if not message or message.strip() == "":
            return None

        # Check if title already exists in cache
        if conversation_id in self._conversation_titles:
            existing_title = self._conversation_titles[conversation_id]
            if existing_title != "New Conversation":
                return self._conversation_titles[conversation_id]

        # Truncate very long messages to avoid excessive token usage
        truncated_message = message[:1000] + "...(truncated)" if len(message) > 1000 else message

        try:
            # Get LLM service if not provided
            if not self.llm_service:
                try:
                    self.llm_service = ServiceRegistry.get("llm_service", LLMService)
                    logger.debug("Retrieved LLM service from registry for title generation")
                except ValueError as registry_error:
                    logger.warning(f"LLM service not found in ServiceRegistry: {registry_error}")
                    # Try to auto-initialize like Agent does
                    self.llm_service = self._auto_initialize_llm_service()

            # Create a simple prompt for the LLM to generate a title
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful assistant that generates concise, descriptive titles for conversations "
                        "with AI agents. Given a user message (which may be truncated), generate a concise, "
                        "descriptive title for the conversation. Return only the title, with no additional text, "
                        "quotes, or explanations."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Generate a title (maximum {max_length} characters) for a conversation "
                        f"that starts with this message:\n\n{truncated_message}"
                    ),
                },
            ]

            logger.debug(
                f"Generating title for conversation {conversation_id} using message: {truncated_message[:100]}..."
            )
            
            # Use title-specific configuration for optimal cost/performance
            from config.settings import (
                DEFAULT_TITLE_LLM_MODEL,
                DEFAULT_TITLE_LLM_TEMPERATURE,
                DEFAULT_TITLE_MAX_TOKENS,
            )
            
            logger.debug(
                f"Using title service config: model={DEFAULT_TITLE_LLM_MODEL}, "
                f"temperature={DEFAULT_TITLE_LLM_TEMPERATURE}, max_tokens={DEFAULT_TITLE_MAX_TOKENS}"
            )
            
            response = await self.llm_service.create_chat_completion(
                messages=messages,
                model=DEFAULT_TITLE_LLM_MODEL,  # Use configured title model (GPT-5-nano)
                temperature=DEFAULT_TITLE_LLM_TEMPERATURE,  # Configured temperature for titles
                max_tokens=DEFAULT_TITLE_MAX_TOKENS,  # Limit tokens for short titles
                stream=False,
                tools=None,
                tool_choice="auto",
            )

            # Extract title from response
            if hasattr(response, "choices") and response.choices:
                title = response.choices[0].message.content.strip()
            else:
                # Handle different response formats
                title = str(response).strip()

            # Ensure the title isn't too long
            if len(title) > max_length:
                title = title[: max_length - 3] + "..."

            # Store in memory cache
            self._conversation_titles[conversation_id] = title

            # Persist title to database
            await self._persist_title_to_database(conversation_id, title)

            logger.info(f"Generated and persisted title for conversation {conversation_id}: {title}")
            return title

        except Exception as e:
            logger.error(
                f"Error generating conversation title for {conversation_id}: {e}",
                exc_info=True,
            )
            # Generate fallback title
            fallback_title = self.get_fallback_title(message, max_length)
            self._conversation_titles[conversation_id] = fallback_title

            # Persist fallback title to database
            try:
                await self._persist_title_to_database(conversation_id, fallback_title)
            except Exception as persist_error:
                logger.error(f"Failed to persist fallback title to database: {persist_error}")

            logger.info(f"Using fallback title for conversation {conversation_id}: {fallback_title}")
            return fallback_title

    def _auto_initialize_llm_service(self) -> LLMService:
        """Auto-initialize LLM service using title-specific configuration (supports 100+ providers via LiteLLM)."""
        # Use title-specific model configuration (lightweight model for simple title generation)
        from config.settings import DEFAULT_TITLE_LLM_MODEL
        from framework.llm.litellm_service import LiteLLMService

        # Create LiteLLM service with title-specific defaults
        # Uses GPT-5-nano for cost-effective, fast title generation
        llm_service = LiteLLMService(default_model=DEFAULT_TITLE_LLM_MODEL)

        # Register it in ServiceRegistry for future use
        ServiceRegistry.register("llm_service", llm_service)
        logger.info(f"Auto-initialized LiteLLM service for title generation with model: {DEFAULT_TITLE_LLM_MODEL}")

        return llm_service

    async def _persist_title_to_database(self, conversation_id: str, title: str) -> None:
        """Persist conversation title to database."""
        try:
            from framework.services.conversation_service import ConversationService

            await ConversationService.update_conversation(conversation_id, title=title)
            logger.debug(f"Persisted title to database for conversation {conversation_id}: {title}")
        except Exception as e:
            logger.debug(f"Could not persist title to database: {e}")
            # Don't fail title generation if database persistence fails

    def get_fallback_title(self, message: str, max_length: int = 50) -> str:
        """Generate a fallback title when LLM generation fails."""
        message = message.strip()
        title = message[: max_length - 3] if len(message) > max_length - 3 else message
        if len(message) > max_length - 3:
            title += "..."
        return title or "New Conversation"

    async def get_title(self, conversation_id: str) -> str | None:
        """Get the title for a conversation from cache or database."""
        # First check memory cache
        if conversation_id in self._conversation_titles:
            return self._conversation_titles[conversation_id]

        # If not in cache, try to get from database
        try:
            from framework.services.conversation_service import ConversationService

            conversation = await ConversationService.get_conversation(conversation_id)
            if conversation and conversation.title:
                # Cache the title for future use
                self._conversation_titles[conversation_id] = conversation.title
                logger.debug(f"Retrieved title '{conversation.title}' from database for conversation {conversation_id}")
                return conversation.title

        except Exception as e:
            logger.debug(f"Could not retrieve title from database for conversation {conversation_id}: {e}")

        return None

    def get_title_sync(self, conversation_id: str) -> str | None:
        """Synchronous version of get_title for backward compatibility."""
        # This method is used by the execution endpoint and can only return cached titles
        # For database titles, use the async get_title method
        return self._conversation_titles.get(conversation_id)

    async def set_title(self, conversation_id: str, title: str) -> None:
        """Manually set a title for a conversation (database-backed)."""
        # Update in-memory cache
        self._conversation_titles[conversation_id] = title
        
        # Persist to database
        await self._persist_title_to_database(conversation_id, title)

    async def get_all_titles(self) -> dict[str, str]:
        """Get all conversation titles (database-backed)."""
        try:
            from framework.services.conversation_service import ConversationService
            
            # Fetch from database
            conversations = await ConversationService.list_conversations(limit=1000, offset=0)
            
            # Build titles dict from database
            db_titles = {
                conv.conversation_id: conv.title or "New Conversation"
                for conv in conversations
            }
            
            # Update in-memory cache with database values
            self._conversation_titles.update(db_titles)
            
            return db_titles
            
        except Exception as e:
            logger.warning(f"Failed to fetch titles from database: {e}")
            # Fallback to in-memory cache
            return self._conversation_titles.copy()

    def clear_title(self, conversation_id: str) -> None:
        """Clear the title for a conversation."""
        self._conversation_titles.pop(conversation_id, None)
