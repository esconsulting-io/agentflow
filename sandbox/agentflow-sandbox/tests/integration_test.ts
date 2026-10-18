import { integration } from "../sdk/integration.ts";
import { setHostRpcSender } from "../sdk/host_rpc.ts";

function assert(value: unknown, message = "Assertion failed"): asserts value {
  if (!value) throw new Error(message);
}

Deno.test("client uses saved auth for every scheme and returns JSON", async () => {
  const original = globalThis.fetch;
  try {
    for (const auth_type of ["api_key", "bearer", "api_key_query", "none"]) {
      setHostRpcSender(async (method, params) => {
        assert(
          method === "integration.credential" &&
            params.integration_id === "customer_api",
        );
        return {
          base_url: "https://api.example.com/v1",
          auth_type,
          api_key: "test-marker",
          auth_header_name: "X-Key",
          auth_query_param: "key",
        };
      });
      globalThis.fetch = async (input, init) => {
        const url = new URL(String(input));
        const headers = new Headers(init?.headers);
        assert(url.pathname === "/v1/customers");
        assert(init?.redirect === "error");
        assert(
          headers.get("X-Key") ===
            (auth_type === "api_key" ? "test-marker" : null),
        );
        assert(
          headers.get("Authorization") ===
            (auth_type === "bearer" ? "Bearer test-marker" : null),
        );
        assert(
          url.searchParams.get("key") ===
            (auth_type === "api_key_query" ? "test-marker" : null),
        );
        return Response.json({ name: "Test customer" });
      };
      const result = await integration.client("customer_api").get<
        { name: string }
      >("/customers");
      assert(result.name === "Test customer");
    }
  } finally {
    globalThis.fetch = original;
    setHostRpcSender(null);
  }
});

Deno.test("empty client paths preserve the saved endpoint exactly", async () => {
  const original = globalThis.fetch;
  try {
    for (
      const base_url of [
        "https://api.example.com/get",
        "https://api.example.com/v1/",
        "https://api.example.com",
      ]
    ) {
      setHostRpcSender(async () => ({ base_url, auth_type: "none" }));
      globalThis.fetch = async (input) => {
        assert(String(input) === new URL(base_url).href);
        return Response.json({ ok: true });
      };
      await integration.client("customer_api").get("");
    }
  } finally {
    globalThis.fetch = original;
    setHostRpcSender(null);
  }
});

Deno.test("client blocks other origins before resolving credentials", async () => {
  setHostRpcSender(async () => {
    throw new Error("should not resolve");
  });
  try {
    for (
      const path of [
        "https://evil.example/path",
        "//evil.example/path",
        "\\evil.example",
        " https://evil.example",
      ]
    ) {
      let error = "";
      try {
        await integration.client("customer_api").get(path);
      } catch (e) {
        error = (e as Error).message;
      }
      assert(error === "Integration requests require a relative API path");
    }
  } finally {
    setHostRpcSender(null);
  }
});

Deno.test("client applies authoritative auth, serializes JSON and redacts transport errors", async () => {
  const original = globalThis.fetch;
  setHostRpcSender(async () => ({
    base_url: "https://api.example.com",
    auth_type: "bearer",
    api_key: "test-marker",
  }));
  try {
    globalThis.fetch = async (_input, init) => {
      assert(
        new Headers(init?.headers).get("Authorization") ===
          "Bearer test-marker",
      );
      assert(
        new Headers(init?.headers).get("Content-Type") === "application/json",
      );
      assert(init?.method === "POST" && init.body === '{"name":"Test"}');
      return new Response(null, { status: 204 });
    };
    assert(
      await integration.client("customer_api").request("/customers", {
        method: "POST",
        body: { name: "Test" },
        headers: { authorization: "wrong" },
      }) === undefined,
    );
    globalThis.fetch = () => {
      throw new Error("network error with test-marker");
    };
    let error = "";
    try {
      await integration.client("customer_api").get("/customers");
    } catch (e) {
      error = (e as Error).message;
    }
    assert(error === "Integration request failed");
  } finally {
    globalThis.fetch = original;
    setHostRpcSender(null);
  }
});
