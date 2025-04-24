import os
import logging
import importlib
import pkgutil
from typing import List

logger = logging.getLogger(__name__)

class ToolLoader:
    @staticmethod
    def load_tools() -> List[str]:
        """
        Dynamically load all tool modules from the tools package.
        Returns a list of successfully loaded tool names.
        """
        import tools
        loaded_tools = []
        tools_path = os.path.dirname(tools.__file__)
        logger.info(f"Loading tools from: {tools_path}")
        
        for _, name, _ in pkgutil.iter_modules([tools_path]):
            if name not in ['mcp', '__init__']:  # Skip mcp and __init__
                try:
                    importlib.import_module(f'tools.{name}')
                    loaded_tools.append(name)
                    logger.info(f"Loaded tool module: {name}")
                except Exception as e:
                    logger.error(f"Failed to load tool module {name}: {e}")
        
        return loaded_tools

    @staticmethod
    def get_tools_path() -> str:
        """Returns the absolute path to the tools directory."""
        import tools
        return os.path.dirname(tools.__file__) 