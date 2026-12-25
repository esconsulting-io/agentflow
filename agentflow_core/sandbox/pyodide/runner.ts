/**
 * Pyodide-backed Python analysis runtime, run as a SugarBun default-export bundle on a stateful worker.
 *
 * The host sends one ``warm`` call, which loads the vendored Pyodide distribution from ``pyodide_dir`` (the only
 * path the worker may read; it has no network grant), installs numpy and pandas from the wheels next to it, and
 * caps WebAssembly linear memory so an oversized allocation surfaces as a Python ``MemoryError``. A ``run`` call
 * then executes the request's code in a fresh globals dict. The host discards the worker after one run.
 */
import { ASSET_BASE_URL } from "./shim.ts";
import { loadPyodide } from "pyodide";
import createPyodideModule from "pyodide/pyodide.asm.mjs";

const WASM_PAGE_BYTES = 65536;
const PYTHON_PACKAGES = ["numpy", "pandas"];
const ASSET_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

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

type WarmArgs = {
  op: "warm";
  pyodide_dir: string;
  memory_limit_bytes: number;
};

type RunArgs = {
  op: "run";
  code: string;
  table_csv: string | null;
  max_output_chars: number;
};

declare const sugarbun: { readBytes(path: string): Uint8Array | Promise<Uint8Array> };

let run: PyProxy | undefined;

/** Refuse WebAssembly memory growth past ``limitBytes``; installed before Pyodide instantiates its module. */
function capWasmMemory(limitBytes: number): void {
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

/** Serve Pyodide's asset requests from ``pyodideDir``; every other URL is refused, so nothing reaches the network. */
function serveAssetsFrom(pyodideDir: string): void {
  const base = pyodideDir.replace(/\/+$/, "");
  Object.defineProperty(globalThis, "fetch", {
    value: async (input: unknown): Promise<Response> => {
      const url = typeof input === "string" ? input : String((input as { url?: string })?.url ?? input);
      const name = url.startsWith(ASSET_BASE_URL) ? url.slice(ASSET_BASE_URL.length) : "";
      if (!ASSET_NAME.test(name)) {
        throw new TypeError(`The Python sandbox has no network access: ${url}`);
      }
      const bytes = await sugarbun.readBytes(`${base}/${name}`);
      const contentType = name.endsWith(".wasm") ? "application/wasm" : "application/octet-stream";
      return new Response(bytes, { status: 200, headers: { "content-type": contentType } });
    },
    writable: false,
    configurable: false,
  });
}

async function warm(args: WarmArgs): Promise<{ ready: true }> {
  if (run) {
    throw new Error("The Python runtime is already loaded");
  }
  if (typeof args.pyodide_dir !== "string" || !args.pyodide_dir) {
    throw new Error("pyodide_dir must be a path");
  }
  if (!Number.isSafeInteger(args.memory_limit_bytes) || args.memory_limit_bytes <= 0) {
    throw new Error("memory_limit_bytes must be a positive integer");
  }
  capWasmMemory(args.memory_limit_bytes);
  serveAssetsFrom(args.pyodide_dir);
  const discard = (_line: string): void => {};
  const pyodide = await loadPyodide({
    indexURL: ASSET_BASE_URL,
    // Pyodide would load its Emscripten module with import(url); hand over the bundled one instead.
    createPyodideModule,
    stdout: discard,
    stderr: discard,
  });
  await pyodide.loadPackage(PYTHON_PACKAGES, { messageCallback: discard, errorCallback: discard });
  await pyodide.runPythonAsync(PYTHON_BOOTSTRAP);
  run = pyodide.globals.get("_agentflow_run") as PyProxy;
  return { ready: true };
}

async function execute(args: RunArgs): Promise<unknown> {
  if (!run) {
    throw new Error("The Python runtime is not loaded");
  }
  if (typeof args.code !== "string") {
    throw new Error("code must be a string");
  }
  if (args.table_csv !== null && typeof args.table_csv !== "string") {
    throw new Error("table_csv must be a string or null");
  }
  if (!Number.isInteger(args.max_output_chars) || args.max_output_chars <= 0) {
    throw new Error("max_output_chars must be a positive integer");
  }
  const tableCsv = args.table_csv === null ? undefined : args.table_csv;
  const encoded = await run(args.code, tableCsv, args.max_output_chars);
  if (typeof encoded !== "string") {
    throw new Error("Python runtime returned a non-string payload");
  }
  return JSON.parse(encoded);
}

export default async function (args: WarmArgs | RunArgs): Promise<unknown> {
  if (args.op === "warm") {
    return await warm(args);
  }
  if (args.op === "run") {
    return await execute(args);
  }
  throw new Error(`Unknown op ${(args as { op?: unknown }).op}`);
}
