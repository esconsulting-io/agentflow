import importlib
import logging
import os
import pkgutil

logger = logging.getLogger(__name__)


def load_tools_from_modules():
    """
    Load all tools from both the global tools package and framework tools.
    This ensures all tools are registered in the global registry.
    """
    logger.info("Loading tools from all modules")

    # Load from global tools package
    loader = ToolLoader()
    global_tools = loader.load_tools()

    # Load from agentflow tools directory
    agentflow_tools = loader.load_agentflow_tools()

    total_loaded = len(global_tools) + len(agentflow_tools)
    logger.info(
        f"Total tools loaded: {total_loaded} (global: {len(global_tools)}, agentflow: {len(agentflow_tools)})"
    )

    return global_tools + agentflow_tools


class ToolLoader:
    @staticmethod
    def load_tools() -> list[str]:
        """
        Dynamically load all tool modules from the tools package.
        Returns a list of successfully loaded tool names.
        """
        import tools

        loaded_tools = []
        tools_path = os.path.dirname(tools.__file__)
        logger.info(f"Loading tools from: {tools_path}")

        for _, name, _ in pkgutil.iter_modules([tools_path]):
            if name not in ["__init__"]:
                try:
                    importlib.import_module(f"tools.{name}")
                    loaded_tools.append(name)
                    logger.debug(f"Loaded tool module: {name}")
                except Exception as e:
                    logger.error(f"Failed to load tool module {name}: {e}")

        return loaded_tools

    @staticmethod
    def get_tools_path() -> str:
        """Returns the absolute path to the tools directory."""
        import tools

        return os.path.dirname(tools.__file__)

    @staticmethod
    def load_agentflow_tools() -> list[str]:
        """
        Dynamically load all tool modules from the agentflow tools package.
        Returns a list of successfully loaded tool names.
        """
        loaded_tools = []

        try:
            # Import the agentflow tools package
            agentflow_tools_path = os.path.join(
                os.path.dirname(__file__), "..", "..", "tools"
            )
            agentflow_tools_path = os.path.abspath(agentflow_tools_path)

            if os.path.exists(agentflow_tools_path):
                logger.info(f"Loading agentflow tools from: {agentflow_tools_path}")

                # Load all subdirectories as tool packages
                for item in os.listdir(agentflow_tools_path):
                    item_path = os.path.join(agentflow_tools_path, item)
                    if os.path.isdir(item_path) and not item.startswith("__"):
                        try:
                            # Load all Python files in the subdirectory
                            for file in os.listdir(item_path):
                                if file.endswith(".py") and not file.startswith("__"):
                                    module_name = f"tools.{item}.{file[:-3]}"
                                    importlib.import_module(module_name)
                                    loaded_tools.append(f"{item}.{file[:-3]}")
                                    logger.debug(
                                        f"Loaded agentflow tool module: {module_name}"
                                    )
                        except Exception as e:
                            logger.error(
                                f"Failed to load agentflow tool module {item}: {e}"
                            )
            else:
                logger.warning(
                    f"Agentflow tools path not found: {agentflow_tools_path}"
                )

        except Exception as e:
            logger.error(f"Failed to load agentflow tools: {e}")

        return loaded_tools
