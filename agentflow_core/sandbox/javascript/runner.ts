// Only this fixed entry point is bundled. User code and data enter the unprivileged worker as arguments.
import { slideLayout } from "./slide-layout.ts";

export default function run({ code, rows, max_output_chars: limit }) {
  let stdout = "";
  let stdout_truncated = false;
  function log(...values) {
    if (stdout_truncated) return;
    const line = values.map(value => typeof value === "object" ? JSON.stringify(value) : String(value)).join(" ") + "\n";
    const remaining = limit - stdout.length;
    stdout += line.slice(0, remaining);
    stdout_truncated = line.length > remaining;
    if (stdout_truncated && /[\uD800-\uDBFF]$/.test(stdout)) stdout = stdout.slice(0, -1);
  }
  try {
    globalThis.slideLayout = slideLayout;
    const execute = new Function("rows", "console", '"use strict"; let result = null;\n' + code + '\nreturn result;');
    const result = execute(rows, { log, info: log, warn: log, error: log });
    const encoded = JSON.stringify(result, (_, value) => {
      if (typeof value === "number" && !Number.isFinite(value) ||
          ["function", "undefined", "symbol"].includes(typeof value) || value instanceof Promise) {
        throw new TypeError("Return a synchronous JSON value");
      }
      return value;
    });
    return { status: "success", result: JSON.parse(encoded), stdout, stdout_truncated };
  } catch (error) {
    return { status: "error", error: String(error) || "JavaScript execution failed", stdout, stdout_truncated };
  }
}
