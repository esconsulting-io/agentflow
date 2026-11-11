/**
 * Pyodide-backed Python analysis runtime for the sandbox daemon.
 *
 * The runtime loads the vendored Pyodide distribution from ``pyodideDir`` (the only path the Deno process may
 * read), installs numpy and pandas from the wheels next to it, and runs each request's code in a fresh globals
 * dict. WebAssembly linear memory is capped so an oversized allocation surfaces as a Python ``MemoryError``.
 */

const WASM_PAGE_BYTES = 65536;
const PYTHON_PACKAGES = ["numpy", "pandas"];

const PYTHON_BOOTSTRAP = String.raw`
import contextlib
import datetime as _datetime
import decimal as _decimal
import io as _io
import json as _json
import linecache as _linecache
import math as _math
import traceback as _traceback

import numpy as _np
import pandas as _pd
from pyodide.code import eval_code_async as _eval_code_async

_FILENAME = "<analysis>"


class _BoundedWriter(_io.TextIOBase):
    def __init__(self, limit):
        self._limit = limit
        self._parts = []
        self._size = 0
        self.truncated = False

    def writable(self):
        return True

    def write(self, text):
        remaining = self._limit - self._size
        if remaining <= 0:
            self.truncated = self.truncated or bool(text)
            return len(text)
        chunk = text[:remaining]
        self._parts.append(chunk)
        self._size += len(chunk)
        if len(chunk) < len(text):
            self.truncated = True
        return len(text)

    def text(self):
        return "".join(self._parts)


def _key(value):
    if isinstance(value, str):
        return value
    if value is _pd.NaT:
        return "NaT"
    if isinstance(value, (_pd.Timestamp, _datetime.date, _datetime.datetime)):
        return value.isoformat()
    if isinstance(value, _np.generic):
        return str(value.item())
    return str(value)


def _jsonable(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if _math.isfinite(value) else None
    if value is _pd.NaT:
        return None
    if isinstance(value, (_pd.Timestamp, _datetime.date, _datetime.datetime, _datetime.time)):
        return value.isoformat()
    if isinstance(value, _datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, _decimal.Decimal):
        return _jsonable(float(value))
    if isinstance(value, (_pd.DataFrame, _pd.Series)):
        return _jsonable(value.to_dict())
    if isinstance(value, _pd.Index):
        return _jsonable(value.tolist())
    if isinstance(value, _np.ndarray):
        return _jsonable(value.tolist())
    if isinstance(value, _np.generic):
        return _jsonable(value.item())
    if isinstance(value, dict):
        return {_key(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    raise TypeError(f"result of type {type(value).__name__} is not JSON-serializable")


def _user_traceback(exc):
    summary = _traceback.TracebackException.from_exception(exc)
    summary.stack = _traceback.StackSummary.from_list(
        [frame for frame in summary.stack if frame.filename == _FILENAME]
    )
    return "".join(summary.format()).strip()


async def _agentflow_run(code, table_csv, max_output_chars):
    _linecache.cache[_FILENAME] = (len(code), None, code.splitlines(True), _FILENAME)
    output = _BoundedWriter(max_output_chars)
    namespace = {"__name__": "__main__"}
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            if table_csv is not None:
                namespace["df"] = _pd.read_csv(_io.StringIO(table_csv))
            await _eval_code_async(code, globals=namespace, filename=_FILENAME, return_mode="none")
        result = _jsonable(namespace.get("result"))
        payload = {"status": "success", "result": result}
    except BaseException as exc:
        payload = {"status": "error", "error": _user_traceback(exc)}
    finally:
        _linecache.cache.pop(_FILENAME, None)
    payload["stdout"] = output.text()
    payload["stdout_truncated"] = output.truncated
    return _json.dumps(payload, allow_nan=False)
`;

type PyProxy = {
  (...args: unknown[]): Promise<unknown>;
  destroy(): void;
};

type PyodideInterface = {
  loadPackage(names: string[], options: { messageCallback: (message: string) => void }): Promise<unknown>;
  runPythonAsync(code: string): Promise<unknown>;
  globals: { get(name: string): PyProxy };
  toPy(value: unknown): { destroy(): void };
};

type LoadPyodide = (options: {
  indexURL: string;
  stdout: (line: string) => void;
  stderr: (line: string) => void;
}) => Promise<PyodideInterface>;

export type PythonRunParams = {
  code: string;
  table_csv: string | null;
  max_output_chars: number;
};

/** Refuse WebAssembly memory growth past ``limitBytes``; installed before Pyodide instantiates its module. */
export function capWasmMemory(limitBytes: number): void {
  const prototype = WebAssembly.Memory.prototype;
  const grow = prototype.grow;
  Object.defineProperty(prototype, "grow", {
    value: function (this: WebAssembly.Memory, deltaPages: number): number {
      const requested = this.buffer.byteLength + deltaPages * WASM_PAGE_BYTES;
      if (requested > limitBytes) {
        throw new RangeError(`WebAssembly memory limit of ${limitBytes} bytes exceeded`);
      }
      return grow.call(this, deltaPages);
    },
    writable: false,
    configurable: false,
  });
}

export class PythonRuntime {
  private constructor(private readonly run: PyProxy) {}

  static async load(pyodideDir: string, memoryLimitBytes: number): Promise<PythonRuntime> {
    capWasmMemory(memoryLimitBytes);
    const base = pyodideDir.replace(/\\/g, "/").replace(/\/+$/, "");
    const module = await import(`file://${base}/pyodide.mjs`) as { loadPyodide: LoadPyodide };
    const discard = (_line: string): void => {};
    const pyodide = await module.loadPyodide({ indexURL: `${base}/`, stdout: discard, stderr: discard });
    await pyodide.loadPackage(PYTHON_PACKAGES, { messageCallback: discard });
    await pyodide.runPythonAsync(PYTHON_BOOTSTRAP);
    return new PythonRuntime(pyodide.globals.get("_agentflow_run"));
  }

  async execute(params: PythonRunParams): Promise<unknown> {
    if (typeof params.code !== "string") {
      throw new Error("code must be a string");
    }
    if (params.table_csv !== null && typeof params.table_csv !== "string") {
      throw new Error("table_csv must be a string or null");
    }
    if (!Number.isInteger(params.max_output_chars) || params.max_output_chars <= 0) {
      throw new Error("max_output_chars must be a positive integer");
    }
    const tableCsv = params.table_csv === null ? undefined : params.table_csv;
    const encoded = await this.run(params.code, tableCsv, params.max_output_chars);
    if (typeof encoded !== "string") {
      throw new Error("Python runtime returned a non-string payload");
    }
    return JSON.parse(encoded);
  }
}
