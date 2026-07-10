import { useState, useEffect } from "react";
import { useParams, useNavigate, useSearchParams, Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import { getScenario, saveScenario, type Turn } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { ArrowLeft, Plus, Trash2, GripVertical } from "lucide-react";

interface EditTurn {
  user_message: string;
  reference_response: string;
  tools: string;
}

export function ScenarioEditPage() {
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const nav = useNavigate();
  const isNew = !id || id === "new";
  const prefillDataset = searchParams.get("dataset_id") || "";

  const { data: existing } = useApi(
    () => (isNew ? Promise.resolve(null) : getScenario(id!)),
    [id]
  );

  const [scenarioId, setScenarioId] = useState("");
  const [datasetId, setDatasetId] = useState(prefillDataset);
  const [agent, setAgent] = useState("MainAgent");
  const [source, setSource] = useState("manual");
  const [turns, setTurns] = useState<EditTurn[]>([
    { user_message: "", reference_response: "", tools: "" },
  ]);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (existing) {
      setScenarioId(existing.id);
      setDatasetId(existing.dataset_id);
      setAgent(existing.agent);
      setSource(existing.source_conversation_id);
      setTurns(
        (existing.turns || []).map((t: Turn) => {
          let tools = "";
          if (Array.isArray(t.reference_tool_calls)) {
            tools = t.reference_tool_calls.join(", ");
          } else if (typeof t.reference_tool_calls === "string") {
            try {
              tools = (JSON.parse(t.reference_tool_calls) as string[]).join(", ");
            } catch {
              tools = "";
            }
          }
          return {
            user_message: t.user_message,
            reference_response: t.reference_response,
            tools,
          };
        })
      );
    }
  }, [existing]);

  function addTurn() {
    setTurns([
      ...turns,
      { user_message: "", reference_response: "", tools: "" },
    ]);
  }

  function removeTurn(i: number) {
    setTurns(turns.filter((_, idx) => idx !== i));
  }

  function updateTurn(i: number, field: keyof EditTurn, value: string) {
    const next = [...turns];
    next[i] = { ...next[i], [field]: value };
    setTurns(next);
  }

  async function handleSave() {
    if (!scenarioId.trim() || !datasetId.trim()) return;
    setSaving(true);
    try {
      await saveScenario({
        id: scenarioId.trim(),
        dataset_id: datasetId.trim(),
        agent,
        source_conversation_id: source,
        turns: turns.map((t) => ({
          user_message: t.user_message,
          reference_response: t.reference_response,
          reference_tool_calls: t.tools
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
        })),
      });
      nav(`/scenarios/${scenarioId.trim()}`);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="max-w-3xl">
      <Link
        to={isNew && prefillDataset ? `/datasets/${prefillDataset}` : `/scenarios/${id}`}
        className="mb-4 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> Back
      </Link>

      <h1 className="mb-6 text-2xl font-bold">
        {isNew ? "New Scenario" : `Edit ${id}`}
      </h1>

      <div className="space-y-4">
        <div className="grid grid-cols-2 gap-4">
          <div>
            <label className="text-sm font-medium">Scenario ID</label>
            <Input
              value={scenarioId}
              onChange={(e) => setScenarioId(e.target.value)}
              placeholder="meta_workflow_my_scenario"
              disabled={!isNew}
            />
          </div>
          <div>
            <label className="text-sm font-medium">Dataset ID</label>
            <Input
              value={datasetId}
              onChange={(e) => setDatasetId(e.target.value)}
              placeholder="meta_benchmark"
              disabled={!isNew && !!existing}
            />
          </div>
        </div>

        <div className="grid grid-cols-2 gap-4">
          <div>
            <label className="text-sm font-medium">Agent</label>
            <Input
              value={agent}
              onChange={(e) => setAgent(e.target.value)}
              placeholder="MainAgent"
            />
          </div>
          <div>
            <label className="text-sm font-medium">Source</label>
            <Input
              value={source}
              onChange={(e) => setSource(e.target.value)}
              placeholder="manual"
            />
          </div>
        </div>

        <div className="flex items-center justify-between pt-4">
          <h2 className="text-lg font-semibold">Turns</h2>
          <Button variant="outline" size="sm" onClick={addTurn}>
            <Plus className="mr-2 h-4 w-4" /> Add Turn
          </Button>
        </div>

        {turns.map((t, i) => (
          <Card key={i}>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center justify-between text-sm">
                <span className="flex items-center gap-2">
                  <GripVertical className="h-4 w-4 text-muted-foreground" />
                  Turn {i}
                </span>
                {turns.length > 1 && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => removeTurn(i)}
                  >
                    <Trash2 className="h-4 w-4 text-destructive" />
                  </Button>
                )}
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div>
                <label className="text-xs font-medium uppercase text-muted-foreground">
                  User Message
                </label>
                <Textarea
                  value={t.user_message}
                  onChange={(e) =>
                    updateTurn(i, "user_message", e.target.value)
                  }
                  placeholder="What the user says..."
                  rows={2}
                />
              </div>
              <div>
                <label className="text-xs font-medium uppercase text-muted-foreground">
                  Expected Behavior
                </label>
                <Textarea
                  value={t.reference_response}
                  onChange={(e) =>
                    updateTurn(i, "reference_response", e.target.value)
                  }
                  placeholder="Describe expected agent behavior..."
                  rows={4}
                />
              </div>
              <div>
                <label className="text-xs font-medium uppercase text-muted-foreground">
                  Expected Tools (comma-separated)
                </label>
                <Input
                  value={t.tools}
                  onChange={(e) => updateTurn(i, "tools", e.target.value)}
                  placeholder="EmailsAgent, emails, draft_email, load_skill"
                />
                {t.tools && (
                  <div className="mt-1.5 flex flex-wrap gap-1">
                    {t.tools
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean)
                      .map((tool) => (
                        <Badge key={tool} variant="secondary" className="text-xs">
                          {tool}
                        </Badge>
                      ))}
                  </div>
                )}
              </div>
            </CardContent>
          </Card>
        ))}

        <div className="flex gap-3 pt-4">
          <Button onClick={handleSave} disabled={saving}>
            {saving ? "Saving..." : isNew ? "Create Scenario" : "Save Changes"}
          </Button>
          <Button variant="outline" onClick={() => nav(-1)}>
            Cancel
          </Button>
        </div>
      </div>
    </div>
  );
}
