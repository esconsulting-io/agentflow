# Pyodide standard library and package wheels

The Python standard library of Pyodide 314.0.7 and its builds of the packages that the Python analysis sandbox loads.
`agentflow_core/scripts/fetch_pyodide_assets.py` copies them into the Pyodide asset directory after checking each against its sha256
in `../assets.json`.

**These archives are modified.** Each holds every file of the upstream original, unchanged, plus the compiled bytecode
(`.pyc`) of its Python files, so a sandbox worker does not compile them at every start. The wheels' `RECORD` files do not
list the added bytecode. `scripts/build_pyodide_bytecode.py` makes the archives from the originals, and the
`Pyodide bytecode` workflow fails if a rebuild differs from them.

The originals are `package/python_stdlib.zip` in the Pyodide npm archive and the wheels at
`https://cdn.jsdelivr.net/pyodide/v314.0.7/full/`. Each wheel carries its own license files under its `.dist-info`
directory. The standard library's license is in `PYTHON_LICENSE.txt`.

| Archive | Project | License | Upstream SHA-256 | Shipped SHA-256 |
|---|---|---|---|---|
| `python_stdlib.zip` | CPython 3.14.2 standard library | PSF-2.0 | `fa1957e5777068fc4f7437f96d860ae2fbe9c19732ba06c84e004ec16dd7dd7a` | `4dc026e8f8850da7342fe47bbdca1cae7adef528abb29c1c93dcb5bd4e4b2e2a` |
| `numpy-2.4.6-cp314-cp314-pyemscripten_2026_0_wasm32.whl` | NumPy 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | `a292c1f5d7d8a2208cd5e94fc467604c131cabcd2fc14fed6eefde121e7fabdf` | `c3375c442657d86fa171fe3afdc10fd072534d7dc874648ecc66677c30d4c940` |
| `pandas-3.0.2-cp314-cp314-pyemscripten_2026_0_wasm32.whl` | pandas 3.0.2 | BSD-3-Clause | `45ff57772cc2f366a8582c7d3097cc4e6676342ecd5a3c08184a43462d5a02ae` | `ae64b93ffeacfea5a7f05af49f5288693d7bf5b8982cdc6597d1d4ca77160898` |
| `python_dateutil-2.9.0.post0-py2.py3-none-any.whl` | python-dateutil 2.9.0.post0 | Apache-2.0 AND BSD-3-Clause | `9b13365edf9c188f570baf9c540bbb3029ada2a2dacb9694b3659941693ee9e5` | `dcc0ee1789eb8002b7c5a34e2719ffd0e087525fa903032254aede9f99d242ab` |
| `pytz-2026.1.post1-py2.py3-none-any.whl` | pytz 2026.1.post1 | MIT | `b8249d6450146e0b61e6d710dc02ebb35a904796c4c2f97fe87d4ac5872db36a` | `777feaea69f35e1a5133a8a3b1a8557cfb0597d1774393d2f9ac0dd0e186be93` |
| `six-1.17.0-py2.py3-none-any.whl` | six 1.17.0 | MIT | `228c50f73aa7addf2c2ccf2979c256802a59ab69cad8152b31b9443cc8140f42` | `b2bc6c959f651d26991c138ee3cc33de8f0165d9540ae03e4e40843fa8793d77` |

## Upgrading Pyodide

1. In `../assets.json`, set `pyodide_version`, the runtime archive, and the name, URL and upstream sha256 of every file.
   Remove the archives whose names changed.
2. Set `bytecode.cpython_version` to a CPython release of the same minor version as the new Pyodide
   (`info.python` in its `pyodide-lock.json`), and `bytecode.magic_number` to that release's
   `importlib.util.MAGIC_NUMBER.hex()`. Pyodide must use the same number, which the test in step 5 checks.
3. Run `uv run --no-project --python <cpython_version> python -I scripts/build_pyodide_bytecode.py`. It writes the
   archives and their shipped sha256 values. It refuses to run on any other Python, because Pyodide ignores bytecode of
   another version and only starts more slowly.
4. Update the versions and the table in this file.
5. Remove the old asset directory, then run `make test-env` and
   `tests/integration/tools/test_python_analysis_sandbox.py`. One test there fails if the sandbox compiles any module it
   loads at start.
