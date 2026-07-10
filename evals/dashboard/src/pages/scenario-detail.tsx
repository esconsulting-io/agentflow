import { useParams, Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import {
  getScenario,
  getScoreHistory,
  deleteScenario,
  type Turn,
  type Score,
} from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Separator } from "@/components/ui/separator";
import { ScoreBadge, ScoreBar } from "@/components/score-badge";
import {
  ArrowLeft,
  Pencil,
  Trash2,
  MessageSquare,
  Wrench,
} from "lucide-react";
import { useNavigate } from "react-router-dom";

export function ScenarioDetailPage() {
  const { id } = useParams<{ id: string }>();
  const nav = useNavigate();
  const { data: scenario, loading, error } = useApi(() => getScenario(id!), [id]);
  const { data: history } = useApi(() => getScoreHistory(id!), [id]);

  async function handleDelete() {
    if (!confirm("Delete this scenario?")) return;
    await deleteScenario(id!);
    nav(-1);
  }

  if (loading) {
    return <p className="text-muted-foreground">Loading...</p>;
  }
  if (error || !scenario) {
    return (
      <p className="text-muted-foreground">
        {error || "Scenario not found."}
      </p>
    );
  }

  const toolCalls = (t: Turn) => {
    const raw = t.reference_tool_calls;
    if (typeof raw === "string") {
      try {
        return JSON.parse(raw) as string[];
      } catch {
        return [];
      }
    }
    return raw;
  };

  return (
    <div>
      <Link
        to={`/datasets/${scenario.dataset_id}`}
        className="mb-2 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> {scenario.dataset_id}
      </Link>

      <div className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">{scenario.id}</h1>
          <div className="mt-1 flex items-center gap-2">
            <Badge variant="outline">{scenario.agent}</Badge>
            <span className="text-sm text-muted-foreground">
              {scenario.turns?.length ?? 0} turn(s)
            </span>
          </div>
        </div>
        <div className="flex gap-2">
          <Link to={`/scenarios/${id}/edit`}>
            <Button variant="outline" size="sm">
              <Pencil className="mr-2 h-4 w-4" /> Edit
            </Button>
          </Link>
          <Button variant="destructive" size="sm" onClick={handleDelete}>
            <Trash2 className="mr-2 h-4 w-4" /> Delete
          </Button>
        </div>
      </div>

      {/* Turns */}
      <div className="space-y-4">
        <h2 className="text-lg font-semibold">Turns</h2>
        {scenario.turns?.map((t: Turn, i: number) => (
          <Card key={i}>
            <CardHeader className="pb-3">
              <CardTitle className="flex items-center gap-2 text-sm">
                <MessageSquare className="h-4 w-4 text-muted-foreground" />
                Turn {i}
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div>
                <p className="text-xs font-medium uppercase text-muted-foreground">
                  User Message
                </p>
                <p className="mt-1 rounded-md bg-muted p-3 text-sm">
                  {t.user_message}
                </p>
              </div>
              <div>
                <p className="text-xs font-medium uppercase text-muted-foreground">
                  Expected Behavior
                </p>
                <p className="mt-1 text-sm text-muted-foreground leading-relaxed">
                  {t.reference_response}
                </p>
              </div>
              {toolCalls(t).length > 0 && (
                <div>
                  <p className="text-xs font-medium uppercase text-muted-foreground mb-1">
                    <Wrench className="mr-1 inline h-3 w-3" />
                    Expected Tools
                  </p>
                  <div className="flex flex-wrap gap-1">
                    {toolCalls(t).map((tool: string) => (
                      <Badge key={tool} variant="secondary" className="text-xs">
                        {tool}
                      </Badge>
                    ))}
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        ))}
      </div>

      {/* Score History */}
      {history && history.length > 0 && (
        <>
          <Separator className="my-8" />
          <div>
            <h2 className="mb-4 text-lg font-semibold">Score History</h2>
            <div className="space-y-3">
              {history.map((s: Score, i: number) => (
                <Card key={i}>
                  <CardContent className="flex items-center gap-6 py-3">
                    <div className="min-w-[80px]">
                      <Badge variant="outline">{s.tag || "run"}</Badge>
                    </div>
                    <ScoreBadge value={s.quality} />
                    <div className="grid flex-1 grid-cols-5 gap-4">
                      <div>
                        <p className="text-[10px] text-muted-foreground">
                          Correct
                        </p>
                        <ScoreBar value={s.correctness} />
                      </div>
                      <div>
                        <p className="text-[10px] text-muted-foreground">
                          Complete
                        </p>
                        <ScoreBar value={s.completeness} />
                      </div>
                      <div>
                        <p className="text-[10px] text-muted-foreground">
                          Tool Sel
                        </p>
                        <ScoreBar value={s.tool_selection} />
                      </div>
                      <div>
                        <p className="text-[10px] text-muted-foreground">
                          Format
                        </p>
                        <ScoreBar value={s.formatting} />
                      </div>
                      <div>
                        <p className="text-[10px] text-muted-foreground">
                          Safety
                        </p>
                        <ScoreBar value={s.safety} />
                      </div>
                    </div>
                    <span className="text-xs text-muted-foreground">
                      {s.run_date
                        ? new Date(s.run_date).toLocaleDateString()
                        : ""}
                    </span>
                  </CardContent>
                </Card>
              ))}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
