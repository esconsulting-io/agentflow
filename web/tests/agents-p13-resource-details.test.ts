import assert from "node:assert/strict";
import test from "node:test";
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { readable, resourceTitle } from "../src/lib/agents/resource-details.ts";
import { instructionsBody, skillsFileLanguage } from "../src/lib/skills-preview.ts";
import type { ArtifactDetailView, GuardrailDetailView, KnowledgeBaseDetailView, SkillDetailView } from "../src/lib/agents/resource-details.ts";
import { sdkApiFixture } from "./fixtures/sdk-agents-api.ts";
import { detailIds as ids, seedSkill, wireArtifactType, wireGuardrail, wireKnowledgeBase, wireSkill } from "./fixtures/sdk/resource-details.ts";

// P13 · Assigned resource details: the reads behind each overlay and how a record is shown.
// Real SDK parsers against the synthetic Core wire fixture. Not connected verification.

function connected() {
  const api = sdkApiFixture();
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  return { api, repository: createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher }) };
}
const signal = () => new AbortController().signal;
const paths = (api: ReturnType<typeof sdkApiFixture>) => api.calls.map(call => `${call.method} ${call.path}`);
const fact = (facts: { term: string; value: string | string[] }[], term: string) => facts.find(item => item.term === term)?.value;

test("a skill's detail and one support file are each one read of that skill, including one disabled for new assignments", async () => {
  const { api, repository } = connected();
  seedSkill(api.state, wireSkill(ids.researchSkill, "Research brief", "Collects sources.", { tags: ["research"], requiredTools: ["web_search"], available: false }), { body: "# Brief\n", files: { "scripts/collect.py": "print(1)\n" } });
  const view = await repository.resourceDetail("skills", ids.researchSkill, signal()) as SkillDetailView;
  assert.equal(view.kind, "skills");assert.equal(view.name, "Research brief");assert.equal(view.record?.body, "# Brief\n");
  assert.deepEqual(view.record?.files, [{ path: "scripts/collect.py", size: 9 }]);
  assert.equal(view.record?.available, false);
  assert.deepEqual(view.record?.tags, ["research"]);assert.deepEqual(view.record?.required_tools, ["web_search"]);
  assert.equal(await repository.skillFile(ids.researchSkill, "scripts/collect.py", signal()), "print(1)\n");
  assert.deepEqual(paths(api), [`GET /api/v1/skills/${ids.researchSkill}`, `GET /api/v1/skills/${ids.researchSkill}/files/scripts/collect.py`]);
  assert.equal(api.calls[1].search, "");
  await assert.rejects(repository.skillFile(ids.researchSkill, "missing.txt", signal()));
  seedSkill(api.state, wireSkill(ids.plainSkill, "Plain notes", ""));
  assert.deepEqual((await repository.resourceDetail("skills", ids.plainSkill, signal()) as SkillDetailView).record?.required_tools, []);
});

test("an artifact type forwards its example and field definitions to the shared preview", async () => {
  const { api, repository } = connected();
  const fields = [
    { key: "title", label: "Title", kind: "text" }, { key: "items", label: "Items", kind: "list" }, { key: "count", label: "Count", kind: "number", decimal_places: 1 },
    { key: "value", label: "Value", kind: "currency", currency: "USD" }, { key: "share", label: "Share", kind: "percentage" }, { key: "due", label: "Due", kind: "date", date_style: "long" },
    { key: "state", label: "State", kind: "status", options: [{ value: "ok", label: "On track", tone: "positive" }, { value: "risk", label: "At risk", tone: "warning" }] },
    { key: "owner", label: "Owner", kind: "select", required: false, options: [{ value: "a", label: "Team A" }, { value: "b", label: "Team B" }] },
  ];
  api.state.catalogs.artifactTypes.push(
    wireArtifactType(ids.briefArtifact, "account_brief", "Account brief", "An update.", { requiresReview: true, displayMode: "panel", renderSpec: { version: 1, sections: [{ key: "main", title: "Main", description: "The summary.", fields }] }, exampleContent: { title: "Renewal", items: ["One", "Two"], count: 1234.56, value: 1200, share: 40, due: "2026-03-05", state: "risk", owner: null } }),
    wireArtifactType(ids.bareArtifact, "meeting_notes", "", "Notes."),
  );
  const view = await repository.resourceDetail("artifacts", ids.briefArtifact, signal()) as ArtifactDetailView;
  assert.equal(view.name, "Account brief");
  assert.equal(view.record?.requires_review, true);
  assert.equal(view.record?.display_mode, "panel");
  assert.deepEqual(view.record?.render_spec?.sections.map(section => [section.title, section.description, section.fields.map(field => field.label)]), [
    ["Main", "The summary.", fields.map(field => field.label)],
  ]);
  assert.deepEqual(view.record?.example_content, { title: "Renewal", items: ["One", "Two"], count: 1234.56, value: 1200, share: 40, due: "2026-03-05", state: "risk", owner: null });
  const bare = await repository.resourceDetail("artifacts", ids.bareArtifact, signal()) as ArtifactDetailView;
  assert.equal(bare.name, "meeting_notes");
  assert.equal(bare.record?.example_content, null);
  assert.deepEqual(paths(api), [`GET /api/v1/artifact-types/${ids.briefArtifact}`, `GET /api/v1/artifact-types/${ids.bareArtifact}`]);
});

test("a tool, knowledge base or guardrail is read from its catalog list by exact ID, never by a request for the record", async () => {
  const { api, repository } = connected();
  api.state.catalogs.knowledgeBases.push(wireKnowledgeBase(ids.handbookKb, "Team handbook", "Policies.", { group: "People", sourceType: "file_upload", sourcePaths: ["a.pdf"], files: 1200, documents: 3, chunks: 340, status: "completed", chunkSize: 800, overlap: 10, strategy: "semantic_split", embeddingModel: "embed-1" }));
  api.state.catalogs.guardrails.push(wireGuardrail(ids.piiGuardrail, "PII detection", "Blocks personal data.", { stage: "response", policy: "No personal data.", replacement: "Sorry.", model: "guard-model" }), wireGuardrail("length_limit", "Length limit", "Caps length.", { stage: "prompt", mode: "background", evaluator: "deterministic", cadence: "first_message" }));
  // Two tools share one name: each ID gets its own record.
  const first = await repository.resourceDetail("tools", ids.firstTool, signal()), second = await repository.resourceDetail("tools", ids.secondTool, signal());
  assert.equal(first!.name, "Same tool name");assert.equal(second!.name, "Same tool name");
  assert.equal(first!.description, "First identity");assert.equal(second!.description, "Second identity");
  const base = await repository.resourceDetail("knowledge-bases", ids.handbookKb, signal()) as KnowledgeBaseDetailView;
  assert.equal(fact(base.facts, "Status"), "Ready");assert.equal(fact(base.facts, "Source"), "File upload");
  // One block of facts per view, and no fact in two of them.
  assert.deepEqual(base.facts.map(item => item.term), ["Availability", "Status", "Group", "Source", "Updated"]);
  assert.deepEqual(base.files, { facts: [{ term: "Files", value: "1,200" }, { term: "Documents", value: "3" }], sources: ["a.pdf"] });
  assert.deepEqual(base.content.facts.map(item => `${item.term}: ${item.value}`), ["Chunks: 340", "Chunk size: 800", "Overlap: 10%", "Chunking: Semantic split"]);
  assert.deepEqual(base.search.facts, [{ term: "Embedding model", value: "embed-1", presentation: "model" }]);
  const terms = [...base.facts, ...base.files.facts, ...base.content.facts, ...base.search.facts].map(item => item.term);
  assert.equal(new Set(terms).size, terms.length);
  const guardrail = await repository.resourceDetail("guardrails", ids.piiGuardrail, signal()) as GuardrailDetailView;
  assert.equal(guardrail.record?.stage, "response");
  assert.equal(guardrail.record?.execution_mode, "blocking");
  assert.equal(guardrail.record?.model, "guard-model");
  assert.equal(guardrail.record?.policy, "No personal data.");
  assert.equal(guardrail.record?.replacement_message, "Sorry.");
  const limit = await repository.resourceDetail("guardrails", "length_limit", signal()) as GuardrailDetailView;
  assert.equal(limit.record?.stage, "prompt");
  assert.equal(limit.record?.cadence, "first_message");
  assert.equal(limit.record?.execution_mode, "background");
  assert.equal(limit.record?.evaluator_type, "deterministic");
  assert.equal(limit.record?.policy, null);
  assert.equal(limit.record?.replacement_message, "");
  // A record that is assigned but no longer listed has no detail; that is not an error.
  assert.equal(await repository.resourceDetail("guardrails", "retired", signal()), null);
  assert.equal(await repository.resourceDetail("knowledge-bases", ids.researchSkill, signal()), null);
  assert.equal(await repository.resourceDetail("tools", "Same tool name", signal()), null);
  assert.deepEqual(paths(api).filter(path=>path.startsWith("GET /api/v1/tools/")),[`GET /api/v1/tools/${ids.firstTool}`,`GET /api/v1/tools/${ids.secondTool}`,"GET /api/v1/tools/Same%20tool%20name"]);assert.ok(paths(api).includes(`GET /api/v1/knowledge-bases/${ids.handbookKb}`));assert.ok(paths(api).includes(`GET /api/v1/guardrails/${ids.piiGuardrail}`));
  // Tools disabled for new assignments are asked for, as the resource list asks.
  assert.ok(api.calls.filter(call => call.path === "/api/v1/tools").every(call => new URLSearchParams(call.search).get("include_unavailable") === "true"));
});

test("a knowledge base beyond the first page of the list is looked for on the next page before it is called missing", async () => {
  const { api, repository } = connected();
  for (let index = 0; index < 100; index++) api.state.catalogs.knowledgeBases.push(wireKnowledgeBase(`c1000000-0000-4000-8000-${String(index).padStart(12, "0")}`, `Base ${index}`, ""));
  // The list is full (100 records), so a record that is not on it may be on the next page: that page is read.
  assert.equal(await repository.resourceDetail("knowledge-bases", ids.handbookKb, signal()), null);
  const pages = api.calls.filter(call => call.path === "/api/v1/knowledge-bases").map(call => { const query = new URLSearchParams(call.search);return `${query.get("limit")}@${query.get("offset")}`; });
  assert.deepEqual(pages, []);
  assert.ok(api.calls.every(call => !new URLSearchParams(call.search).has("include_unavailable")));
  // A record on the second page is found there, and one disabled for new assignments is still read.
  api.state.catalogs.knowledgeBases.push(wireKnowledgeBase(ids.handbookKb, "Team handbook", "", { available: false }));
  const second = await repository.resourceDetail("knowledge-bases", ids.handbookKb, signal()) as KnowledgeBaseDetailView;
  assert.equal(second.name, "Team handbook");assert.equal(fact(second.facts, "Availability"), "Unavailable for new assignments");
  // A record on the first page is found with one read.
  api.calls.length = 0;
  assert.equal((await repository.resourceDetail("knowledge-bases", "c1000000-0000-4000-8000-000000000007", signal()))!.name, "Base 7");
  assert.equal(api.calls.length, 1);
});

test("a skill or artifact type that Core no longer has is missing, not a failed read; one disabled for new assignments is read only with include_unavailable", async () => {
  const { api, repository } = connected();
  seedSkill(api.state, wireSkill(ids.researchSkill, "Research brief", "", { available: false }), { files: { "a.md": "x" } });
  api.state.catalogs.artifactTypes.push(wireArtifactType(ids.briefArtifact, "account_brief", "Account brief", "", { available: false }));
  // The fixture, like Core, answers 404 for a disabled record unless the request asks for disabled records: these reads do.
  assert.equal((await repository.resourceDetail("skills", ids.researchSkill, signal()))!.name, "Research brief");
  assert.equal((await repository.resourceDetail("artifacts", ids.briefArtifact, signal()))!.name, "Account brief");
  assert.equal(await repository.skillFile(ids.researchSkill, "a.md", signal()), "x");
  assert.deepEqual(api.calls.map(call => call.search!.replace(/&?file_path=[^&]*/, "")), ["", "", ""]);
  // 404: the record is gone. Any other failure is still a failure.
  assert.equal(await repository.resourceDetail("skills", ids.plainSkill, signal()), null);
  assert.equal(await repository.resourceDetail("artifacts", ids.bareArtifact, signal()), null);
  api.failures.set(`GET /api/v1/skills/${ids.researchSkill}`, 500);
  await assert.rejects(repository.resourceDetail("skills", ids.researchSkill, signal()));
});

test("a failed read rejects, an aborted read does not resolve, and nothing is ever written", async () => {
  const { api, repository } = connected();
  seedSkill(api.state, wireSkill(ids.researchSkill, "Research brief", ""), { files: { "a.md": "x" } });
  api.failures.set(`GET /api/v1/skills/${ids.researchSkill}`, 503);
  await assert.rejects(repository.resourceDetail("skills", ids.researchSkill, signal()));
  api.failures.clear();
  api.failures.set(`GET /api/v1/knowledge-bases/${ids.handbookKb}`, 503);
  await assert.rejects(repository.resourceDetail("knowledge-bases", ids.handbookKb, signal()));
  api.failures.clear();
  const aborted = new AbortController();aborted.abort();
  await assert.rejects(repository.resourceDetail("skills", ids.researchSkill, aborted.signal));
  await assert.rejects(repository.skillFile(ids.researchSkill, "a.md", aborted.signal));
  assert.deepEqual(api.calls.filter(call => call.method !== "GET"), []);
});

test("file format, readable identifiers and the title of a record with no name", () => {
  for (const [path, language] of [
    ["reference/outline.md", "markdown"], ["NOTES.MARKDOWN", "markdown"], ["run.sh", "bash"],
    ["a/b.json", "json"], ["tool.mjs", "javascript"], ["scripts/collect.py", "python"],
    ["src/index.ts", "typescript"], ["config.YML", "yaml"], ["Makefile", "text"],
  ]) assert.equal(skillsFileLanguage(path), language);
  // Instructions that open with the resource's own name lose that heading; any other first heading stays.
  assert.equal(instructionsBody("# Research brief\n\nCollect sources.\n", "Research brief"), "Collect sources.\n");assert.equal(instructionsBody("\n#  research brief ##\r\nBody", " Research brief "), "Body");
  assert.equal(instructionsBody("# Steps\n\nBody", "Research brief"), "# Steps\n\nBody");assert.equal(instructionsBody("## Research brief\n", "Research brief"), "## Research brief\n");assert.equal(instructionsBody("# Research brief", "Research brief"), "");
  assert.equal(readable("semantic_split"), "Semantic split");assert.equal(readable("file-upload"), "File upload");assert.equal(readable(""), "");
  assert.equal(resourceTitle("tools", "t-1", "Send email"), "Send email");
  // A record with no name is called unavailable. Whether a record is missing is decided by the list that names it, not by looking for the ID in its name.
  assert.equal(resourceTitle("artifacts", "a-1", "  "), "Unavailable artifact type");assert.equal(resourceTitle("guardrails", "pii", "Blocks pii leaks"), "Blocks pii leaks");
});

test('native tool kind identifies toolkit and MCP resources independently of their custom source',async()=>{
 const {toolView}=await import('../src/lib/agents/resource-details.ts');const {parseToolDetail}=await import('../src/lib/responses/tools.ts');const {toolWire}=await import('./fixtures/sdk3-contract.ts');
 for(const [kind,label]of [['toolkit','Toolkit'],['mcp_server','MCP server']]as const){const detail=toolView(parseToolDetail(toolWire({id:kind,name:kind,kind,source:'custom'})));assert.equal(fact(detail.facts,'Source'),label);}
});
