# Pyodide package wheels

Pyodide 314.0.7 builds of the packages that the Python analysis sandbox loads. `scripts/fetch_pyodide_assets.py`
copies them into the Pyodide asset directory after checking each against its sha256 in `../assets.json`. Each file
is the unmodified wheel from the Pyodide 314.0.7 distribution (`https://cdn.jsdelivr.net/pyodide/v314.0.7/full/`),
and each wheel carries its own license files under its `.dist-info` directory.

| Wheel | Project | License | SHA-256 |
|---|---|---|---|
| `numpy-2.4.6-cp314-cp314-pyemscripten_2026_0_wasm32.whl` | NumPy 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | `a292c1f5d7d8a2208cd5e94fc467604c131cabcd2fc14fed6eefde121e7fabdf` |
| `pandas-3.0.2-cp314-cp314-pyemscripten_2026_0_wasm32.whl` | pandas 3.0.2 | BSD-3-Clause | `45ff57772cc2f366a8582c7d3097cc4e6676342ecd5a3c08184a43462d5a02ae` |
| `python_dateutil-2.9.0.post0-py2.py3-none-any.whl` | python-dateutil 2.9.0.post0 | Apache-2.0 AND BSD-3-Clause | `9b13365edf9c188f570baf9c540bbb3029ada2a2dacb9694b3659941693ee9e5` |
| `pytz-2026.1.post1-py2.py3-none-any.whl` | pytz 2026.1.post1 | MIT | `b8249d6450146e0b61e6d710dc02ebb35a904796c4c2f97fe87d4ac5872db36a` |
| `six-1.17.0-py2.py3-none-any.whl` | six 1.17.0 | MIT | `228c50f73aa7addf2c2ccf2979c256802a59ab69cad8152b31b9443cc8140f42` |

To update, bump `pyodide_version` and the runtime archive in `../assets.json`, replace these wheels with the new
distribution's builds of the same packages, update their names and sha256 values in `../assets.json` and this
table, and rerun `make test-env` and `tests/integration/tools/test_python_analysis_sandbox.py`.
