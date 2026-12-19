import type { Page } from "@playwright/test";

export async function observeChatStream(page: Page, until: "first-text" | "end") {
  const captured = Promise.withResolvers<string>();
  await page.exposeFunction("recordChatStream", captured.resolve);
  await page.addInitScript((mode) => {
    const send = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await send(input, init);
      if (!/\/agents\/[^/]+\/chat$/.test(new URL(response.url).pathname) ||
          !response.headers.get("content-type")?.includes("text/event-stream")) return response;

      const reader = response.clone().body!.pipeThrough(new TextDecoderStream()).getReader();
      void (async () => {
        let transcript = "";
        let pending = "";
        let firstText = "";
        try {
          while (!firstText) {
            const { value, done } = await reader.read();
            if (done) break;
            transcript += value;
            if (mode === "end") continue;
            const lines = (pending + value).split("\n");
            pending = lines.pop() ?? "";
            for (const line of lines) {
              if (!line.startsWith("data:")) continue;
              const event = JSON.parse(line.slice(5));
              if (event.type === "delta" && !event.parent_call_id && event.metadata?.content_type !== "reasoning" &&
                  typeof event.content === "string" && event.content.trim()) {
                firstText = event.content;
                break;
              }
            }
          }
        } catch {
          return;
        } finally {
          if (firstText) void reader.cancel().catch(() => {});
          reader.releaseLock();
          await (window as unknown as { recordChatStream(value: string): Promise<void> })
            .recordChatStream(mode === "end" ? transcript : firstText);
        }
      })();
      return response;
    };
  }, until);
  return { captured: captured.promise };
}
