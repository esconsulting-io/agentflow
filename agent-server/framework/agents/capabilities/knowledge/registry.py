from typing import Dict, List, Optional
from .manager import KnowledgeManager
from framework.models.agent_models import KnowledgeConfig

class KnowledgeBaseRegistry:
    _managers: Dict[str, KnowledgeManager] = {}
    _initialized: bool = False

    @classmethod
    async def initialize(cls, knowledge_base_configs: List[KnowledgeConfig]):
        if cls._initialized:
            return
        for config in knowledge_base_configs:
            manager = KnowledgeManager(config)
            await manager.build_or_load()
            cls._managers[config.name] = manager
        cls._initialized = True

    @classmethod
    def get_manager(cls, name: str) -> Optional[KnowledgeManager]:
        return cls._managers.get(name)

    @classmethod
    def all_managers(cls) -> List[KnowledgeManager]:
        return list(cls._managers.values()) 