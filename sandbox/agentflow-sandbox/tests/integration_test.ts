import { integration } from "../sdk/integration.ts";
import { setHostRpcSender } from "../sdk/host_rpc.ts";

function assert(value: unknown, message = "Assertion failed"): asserts value {
  if (!value) throw new Error(message);
}

Deno.test("client delegates authentication to host and preserves the API response", async () => {
  const calls: unknown[] = [];
  setHostRpcSender(async (method, params) => {
    assert(method === "integration.request");
    calls.push(params);
    return { status: 200, data: { name: "Customer" } };
  });
  try {
    const result = await integration.client("customer_api").post<{ name: string }>("/customers", { name: "New" });
    assert(result.name === "Customer");
    assert(JSON.stringify(calls) === JSON.stringify([{
      integration_id: "customer_api", path: "/customers", options: { method: "POST", body: { name: "New" } },
    }]));
  } finally {
    setHostRpcSender(null);
  }
});

Deno.test("client keeps empty paths and no-content semantics", async () => {
  setHostRpcSender(async (_method, params) => {
    assert(params.path === "");
    return { status: 204, data: null };
  });
  try {
    assert(await integration.client("customer_api").get("") === undefined);
  } finally {
    setHostRpcSender(null);
  }
});

Deno.test("client refuses non-relative paths before host dispatch", async () => {
  let calls = 0;
  setHostRpcSender(async () => { calls++; return {}; });
  try {
    for (const path of ["https://api.example.com", "//api.example.com", "\\example", " /customers"]) {
      let rejected = false;
      try { await integration.client("customer_api").get(path); } catch { rejected = true; }
      assert(rejected);
    }
    assert(calls === 0);
  } finally {
    setHostRpcSender(null);
  }
});
