import type {
  ServerSentEventsOptions,
  ServerSentEventsResult,
} from "./generated/core/serverSentEvents.gen";

export class StreamProtocolError extends Error {}
export class StreamHttpError extends Error {
  constructor(readonly status: number, readonly detail: unknown) {
    super(`SSE failed: ${status}`);
  }
}

async function* blocks(body: NonNullable<Response["body"]>, signal: AbortSignal) {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const abort = () => {
    void reader.cancel().catch(() => {});
  };
  signal.addEventListener("abort", abort, { once: true });
  let buffer = "";
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (signal.aborted) return;
      buffer += decoder.decode(value, { stream: !done });
      // Hold a trailing CR until we can distinguish CRLF across network chunks.
      const tail = !done && buffer.endsWith("\r") ? "\r" : "";
      buffer = (tail ? buffer.slice(0, -1) : buffer).replace(/\r\n?/g, "\n");
      const frames = buffer.split("\n\n");
      buffer = frames.pop()! + tail;
      for (const frame of frames) yield frame;
      if (done) break;
    }
    if (!signal.aborted && buffer.trim()) throw new StreamProtocolError("Incomplete SSE frame");
  } finally {
    signal.removeEventListener("abort", abort);
    abort();
    reader.releaseLock();
  }
}

async function delay(ms: number, signal: AbortSignal, sleep?: (ms: number) => Promise<void>) {
  if (signal.aborted) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stop!: () => void;
  const aborted = new Promise<void>((resolve) => {
    stop = resolve;
  });
  signal.addEventListener("abort", stop, { once: true });
  try {
    await Promise.race([
      aborted,
      sleep
        ? sleep(ms)
        : new Promise<void>((resolve) => {
            timer = setTimeout(resolve, ms);
          }),
    ]);
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", stop);
  }
}

export function createSseClient<TData = unknown>({
  onRequest,
  onSseError,
  onSseEvent,
  responseTransformer,
  responseValidator,
  sseDefaultRetryDelay = 3000,
  sseMaxRetryAttempts = 3,
  sseMaxRetryDelay = 30000,
  sseSleepFn,
  url,
  ...options
}: ServerSentEventsOptions): ServerSentEventsResult<TData> {
  async function* read() {
    const signal = options.signal ?? new AbortController().signal;
    const headers = new Headers(options.headers as HeadersInit);
    let id: string | undefined;
    let retry = sseDefaultRetryDelay;
    const attempts = options.method === "GET" ? sseMaxRetryAttempts : 1;
    if (!Number.isSafeInteger(attempts) || attempts < 1)
      throw new RangeError("Invalid SSE attempt limit");
    for (let attempt = 1; !signal.aborted; attempt++) {
      let transient = false;
      try {
        if (id) headers.set("Last-Event-ID", id);
        const init = { ...options, body: options.serializedBody ?? null, headers, signal };
        const request = onRequest ? await onRequest(url, init) : new Request(url, init);
        const send = options.fetch ?? globalThis.fetch;
        transient = true;
        const response = await send(request);
        transient = false;
        if (!response.ok) {
          transient = [408, 429, 500, 502, 503, 504].includes(response.status);
          const hint = response.headers.get("retry-after");
          if (hint) {
            const wait = /^\d+$/.test(hint) ? Number(hint) * 1000 : Date.parse(hint) - Date.now();
            if (Number.isFinite(wait)) retry = Math.max(retry, wait);
          }
          const detail = await response.text();
          let decoded: unknown = detail;
          try {
            decoded = JSON.parse(detail);
          } catch {
            /* non-JSON HTTP error */
          }
          throw new StreamHttpError(response.status, decoded);
        }
        if (
          !response.body ||
          response.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase() !==
            "text/event-stream"
        ) {
          await response.body?.cancel();
          throw new StreamProtocolError("Expected text/event-stream");
        }
        for await (const block of blocks(response.body, signal)) {
          if (signal.aborted) return;
          let event: string | undefined;
          const lines: string[] = [];
          for (const line of block.split("\n")) {
            const colon = line.indexOf(":");
            if (colon < 1) continue;
            const value = line.slice(colon + 1).replace(/^ /, "");
            switch (line.slice(0, colon)) {
              case "data":
                lines.push(value);
                break;
              case "event":
                event = value;
                break;
              case "id":
                id = value;
                break;
              case "retry":
                if (/^\d+$/.test(value)) retry = Number(value);
                break;
            }
          }
          if (!lines.length) continue;
          let data: unknown;
          try {
            data = JSON.parse(lines.join("\n"));
          } catch {
            throw new StreamProtocolError("Invalid SSE JSON");
          }
          if (
            !data ||
            typeof data !== "object" ||
            Array.isArray(data) ||
            !("type" in data) ||
            typeof data.type !== "string"
          )
            throw new StreamProtocolError("Expected a typed SSE object");
          await responseValidator?.(data);
          if (responseTransformer) data = await responseTransformer(data);
          onSseEvent?.({
            data,
            retry,
            ...(event !== undefined && { event }),
            ...(id !== undefined && { id }),
          });
          yield data;
        }
        return;
      } catch (error) {
        if (signal.aborted) return;
        onSseError?.(error);
        if (!transient || attempt >= attempts) throw error;
        await delay(
          Math.min(sseMaxRetryDelay, retry * (2 ** (attempt - 1) + Math.random() * 0.25)),
          signal,
          sseSleepFn,
        );
      }
    }
  }
  return { stream: read() as ServerSentEventsResult<TData>["stream"] };
}

export class IncompleteStreamError extends StreamProtocolError {}

/** A complete SSE frame is not necessarily a complete turn. */
export async function* chatEvents(
  stream: AsyncIterable<import("./generated/types.gen").RunStreamEvent>,
  signal: AbortSignal,
) {
  let terminal = false;
  for await (const event of stream) {
    if (
      event.type === "stream_detached" ||
      event.type === "stream_recovery" ||
      event.type === "run_cancelled" ||
      ((event.type === "error" || event.type === "end") &&
        !event.parent_call_id &&
        (!event.root_call_id || event.root_call_id === event.call_id))
    )
      terminal = true;
    yield event;
  }
  if (!terminal && !signal.aborted)
    throw new IncompleteStreamError("Chat ended before a root terminal event");
}
