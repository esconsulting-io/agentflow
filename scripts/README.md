# Concatenation Scripts

This directory contains scripts to concatenate the agentflow codebase into single text files for easy analysis and documentation.

## Scripts

### `concatenate_core.py`
Concatenates all core backend functionality into a single file.

**Usage:**
```bash
python3 scripts/concatenate_core.py [output_filename]
```

**Default output:** `agentflow_core_backend.txt`

**Includes:**
- Main entry point (`main.py`)
- Core functionality (`core/`)
- Configuration (`config/`)
- App and API endpoints (`app/`)
- Framework components:
  - Agents (`framework/agents/`)
  - Decorators (`framework/decorators/`)
  - Models (`framework/models/`)
  - Tools (`framework/tools/`)
  - LLM Service (`framework/llm/`)
  - Services (`framework/services/`)
  - Utils (`framework/utils/`)
  - Logging (`framework/logging/`)
  - Monitoring (`framework/monitoring/`)
  - Reliability (`framework/reliability/`)
  - Prompts (`framework/prompts/`)
  - Knowledge base core (`framework/knowledge/`)
- Agents (`agents/`)

### `concatenate_tests.py`
Concatenates all test files into a single file.

**Usage:**
```bash
python3 scripts/concatenate_tests.py [output_filename]
```

**Default output:** `agentflow_tests.txt`

**Includes:**
- Test configuration (`tests/conftest.py`, `tests/run_tests.py`)
- Core tests (`tests/core/`)
- API tests (`tests/api/`)
- Integration tests (`tests/integration/`)
- Test utilities (`tests/utils/`)
- Test fixtures (`tests/fixtures/`)
- All test files (`tests/test_*.py`)

## Output Format

Both scripts generate files with:
1. **Header** - Script info and file count
2. **Table of Contents** - Numbered list of all included files
3. **File Contents** - Each file separated by clear dividers:
   ```
   ================================================================================
   # FILE: relative/path/to/file.py
   ================================================================================
   
   [file contents]
   ```

## Examples

```bash
# Generate core backend concatenation
python3 scripts/concatenate_core.py

# Generate test suite concatenation
python3 scripts/concatenate_tests.py

# Custom output filenames
python3 scripts/concatenate_core.py my_backend.txt
python3 scripts/concatenate_tests.py my_tests.txt
```

## File Filtering

The scripts automatically skip:
- `__pycache__` directories
- `.pyc` files
- Git directories
- Virtual environments
- Very large files (>100KB)
- Upload directories

## Output Statistics

Recent run results:
- **Core Backend:** 82 files, 707.2 KB
- **Test Suite:** 22 files, 278.5 KB

## Use Cases

These concatenated files are useful for:
- Code review and analysis
- Documentation generation
- AI/LLM analysis of the codebase
- Backup and archival
- Quick reference and searching 