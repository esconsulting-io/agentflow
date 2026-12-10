/**
 * Scenarios for the shipped `@agentflow/sandbox` client, run as a SugarBun toolkit by
 * tests/unit/framework/test_integration_client.py. The client never sees credentials: it sends
 * `integration.request` to the host, whose handler in the test records the call and answers it.
 */
import { integration } from "@agentflow/sandbox";

function assert(value: unknown, message = "Assertion failed"): asserts value {
  if (!value) throw new Error(message);
}

export async function client_posts_through_the_host() {
  const result = await integration.client("customer_api").post<{ name: string }>("/customers", { name: "New" });
  assert(result.name === "Customer", "returns the host's response data");
  return true;
}

export async function empty_path_and_no_content() {
  return (await integration.client("customer_api").get("")) === undefined;
}

export async function non_relative_path_is_refused(path: string) {
  try {
    await integration.client("customer_api").get(path);
  } catch (error) {
    return (error as Error).message;
  }
  throw new Error("request was not rejected");
}
