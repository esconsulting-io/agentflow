import assert from "node:assert/strict";
import test from "node:test";
import { principalId } from "../src/lib/agents/grant.ts";

const jwt = (claims: unknown) => ["e30", Buffer.from(JSON.stringify(claims)).toString("base64url"), "signature"].join(".");

test("a signed-in user's principal ID is the one Core stores for the issuer's provider label", () => {
  assert.equal(principalId(jwt({ iss: "https://login.example.com/", sub: "auth0|usér-1" }), "auth0"),
    "afp:v1:human:YXV0aDA:aHR0cHM6Ly9sb2dpbi5leGFtcGxlLmNvbQ:YXV0aDB8dXPDqXItMQ");
  assert.equal(principalId(jwt({ iss: "http://127.0.0.1:8080/realms/acme", sub: "user-1" }), "keycloak"),
    "afp:v1:human:a2V5Y2xvYWs:aHR0cDovLzEyNy4wLjAuMTo4MDgwL3JlYWxtcy9hY21l:dXNlci0x");
});

test("a machine token, an unknown provider or an unusable issuer or subject has no human principal ID", () => {
  const user = { iss: "https://login.example.com/", sub: "user-1" };
  for (const claims of [{ ...user, gty: "client-credentials" }, { ...user, sub: "service@clients" }, { ...user, sub: " user-1" },
    { ...user, sub: "" }, { ...user, iss: "http://login.example.com/" }, { ...user, iss: 7 }]) {
    assert.equal(principalId(jwt(claims), "auth0"), undefined, JSON.stringify(claims));
  }
  assert.equal(principalId(jwt(user), undefined), undefined);
  assert.equal(principalId("opaque-access-token", "auth0"), undefined);
});
