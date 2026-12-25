"""Core package and step-2 import compatibility bootstrap."""

from importlib import import_module
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
from pathlib import Path
import sys
from types import CodeType, ModuleType

from agentflow_core._exports import __all__ as __all__, __getattr__ as __getattr__
from agentflow_core._legacy_names import MOVED, runtime_name

if Path(__file__).resolve().parent in (Path(entry).resolve() for entry in sys.path if isinstance(entry, str)):
    raise ImportError("Remove the agentflow_core directory from sys.path and add its parent instead")


class _AliasLoader(Loader):
    def __init__(self, target: str):
        self.target = target

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        # Import machinery writes __spec__ to this temporary object.
        return ModuleType(spec.name)

    def exec_module(self, module: ModuleType) -> None:
        canonical = import_module(self.target)
        sys.modules[module.__name__] = canonical
        # Some packages export a function with the same name as its defining
        # submodule (decorators.tool). Importing that child a second time via
        # an alias would overwrite the function on the shared parent.
        if hasattr(canonical, "__path__"):
            for name, value in vars(canonical).items():
                child = sys.modules.get(f"{self.target}.{name}")
                if child is not None and child is not value:
                    sys.modules[f"{module.__name__}.{name}"] = child

    def get_code(self, fullname: str) -> CodeType | None:
        spec = find_spec(self.target)
        get_code = getattr(spec.loader, "get_code", None) if spec else None
        if get_code is None:
            raise ImportError(fullname)
        return get_code(self.target)


class _AliasFinder:
    @staticmethod
    def find_spec(fullname: str, _path=None, _target=None) -> ModuleSpec | None:
        root = fullname.partition(".")[0]
        if root == "migrations" or (root not in MOVED and root != __name__):
            return None
        real = runtime_name(fullname)
        if real == fullname:
            return None
        spec = find_spec(real)
        if spec is None:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return ModuleSpec(
            fullname, _AliasLoader(real), origin=spec.origin, is_package=spec.submodule_search_locations is not None
        )


sys.meta_path.insert(0, _AliasFinder())
