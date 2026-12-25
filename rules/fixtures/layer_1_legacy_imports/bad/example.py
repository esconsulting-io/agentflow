# path: agentflow_core/service.py
from framework.core_paths import PACKAGE_ROOT  # expect: LAYER-1/legacy-imports
import config.settings as settings  # expect: LAYER-1/legacy-imports
from scripts import af_rules, migrate_tenants  # expect: LAYER-1/legacy-imports

patch("framework.core_paths.PACKAGE_ROOT")  # expect: LAYER-1/legacy-imports
import_module("agents")  # expect: LAYER-1/legacy-imports
server = "main:app"  # expect: LAYER-1/legacy-imports
