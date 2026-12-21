export type Delivery<S extends boolean> =
  | ({ stream?: S; delivery?: never } & (S extends true
      ? { callback_url?: null; callback_secret?: null }
      : { structured_preview?: false }))
  | { delivery: { mode: S extends true ? "stream" : "complete" | "callback" } };

export function delivery(body: object, stream: boolean) {
  if (
    stream &&
    (("callback_url" in body && body.callback_url != null) ||
      ("callback_secret" in body && body.callback_secret != null))
  )
    throw new TypeError("Streaming cannot register a completion callback");
  if (!stream && "structured_preview" in body && body.structured_preview)
    throw new TypeError("Structured previews require streaming");
  if ("delivery" in body) {
    const delivery = body.delivery as { mode: string };
    if (
      "stream" in body ||
      !(stream ? delivery.mode === "stream" : ["complete", "callback"].includes(delivery.mode))
    )
      throw new TypeError("Incorrect turn delivery mode");
    return body;
  }
  if ("stream" in body && body.stream !== stream) throw new TypeError("Incorrect stream option");
  return { ...body, stream };
}
