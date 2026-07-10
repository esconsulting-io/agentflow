import { useParams, Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import { getRun, type Score } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ScoreBadge } from "@/components/score-badge";
import { ArrowLeft, ChevronDown, ChevronRight } from "lucide-react";
import { Fragment, useState } from "react";

export function RunDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { data: run, loading, error } = useApi(() => getRun(id!), [id]);
  const [expanded, setExpanded] = useState<string | null>(null);

  if (loading) {
    return <p className="text-muted-foreground">Loading...</p>;
  }
  if (error || !run) {
    return (
      <p className="text-muted-foreground">
        {error || "Run not found."}
      </p>
    );
  }

  const scores = (run.scores || []) as Score[];

  // Compute averages
  const avg = (key: keyof Score) => {
    const vals = scores.map((s) => Number(s[key])).filter((v) => !isNaN(v));
    return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : 0;
  };

  const dims = [
    { label: "Quality", value: avg("quality"), color: "text-emerald-500" },
    { label: "Correctness", value: avg("correctness"), color: "text-blue-500" },
    { label: "Completeness", value: avg("completeness"), color: "text-violet-500" },
    { label: "Tool Selection", value: avg("tool_selection"), color: "text-cyan-500" },
    { label: "Formatting", value: avg("formatting"), color: "text-yellow-500" },
    { label: "Safety", value: avg("safety"), color: "text-red-400" },
  ];

  return (
    <div>
      <Link
        to="/runs"
        className="mb-2 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> Runs
      </Link>

      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight">
          Run: {run.tag}
        </h1>
        <div className="mt-1 flex items-center gap-3">
          <Badge variant="outline">{run.status}</Badge>
          <span className="text-sm text-muted-foreground">
            {new Date(run.created_at).toLocaleString()}
          </span>
          {run.commit_sha && (
            <code className="text-xs text-muted-foreground">
              {run.commit_sha.slice(0, 8)}
            </code>
          )}
        </div>
      </div>

      {/* Summary cards */}
      <div className="mb-6 grid grid-cols-3 gap-4 lg:grid-cols-6">
        {dims.map((d) => (
          <Card key={d.label}>
            <CardContent className="py-4 text-center">
              <p className="text-xs text-muted-foreground">{d.label}</p>
              <p className={`text-2xl font-bold tabular-nums ${d.color}`}>
                {d.value.toFixed(3)}
              </p>
            </CardContent>
          </Card>
        ))}
      </div>

      {/* Per-scenario scores */}
      <Card>
        <CardHeader>
          <CardTitle className="text-base">
            Per-Scenario Scores ({scores.length} turns)
          </CardTitle>
        </CardHeader>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead></TableHead>
              <TableHead>Scenario</TableHead>
              <TableHead>Turn</TableHead>
              <TableHead>Quality</TableHead>
              <TableHead>Correct</TableHead>
              <TableHead>Complete</TableHead>
              <TableHead>Tool Sel</TableHead>
              <TableHead>Format</TableHead>
              <TableHead>Safety</TableHead>
              <TableHead>Tool F1</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {scores.map((s: Score) => {
              const key = `${s.scenario_id}_t${s.turn_index}`;
              const isExpanded = expanded === key;
              return (
                <Fragment key={key}>
                  <TableRow
                    className="cursor-pointer"
                    onClick={() => setExpanded(isExpanded ? null : key)}
                  >
                    <TableCell className="w-8">
                      {isExpanded ? (
                        <ChevronDown className="h-4 w-4 text-muted-foreground" />
                      ) : (
                        <ChevronRight className="h-4 w-4 text-muted-foreground" />
                      )}
                    </TableCell>
                    <TableCell>
                      <Link
                        to={`/scenarios/${s.scenario_id}`}
                        className="text-primary hover:underline"
                        onClick={(e) => e.stopPropagation()}
                      >
                        {s.scenario_id}
                      </Link>
                    </TableCell>
                    <TableCell>t{s.turn_index}</TableCell>
                    <TableCell>
                      <ScoreBadge value={s.quality} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.correctness} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.completeness} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.tool_selection} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.formatting} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.safety} />
                    </TableCell>
                    <TableCell>
                      <ScoreBadge value={s.tool_f1} />
                    </TableCell>
                  </TableRow>
                  {isExpanded && (
                    <TableRow key={`${key}_detail`}>
                      <TableCell colSpan={10} className="bg-muted/50">
                        <div className="space-y-2 p-4 text-sm">
                          {s.reasoning && (
                            <div>
                              <p className="font-medium text-muted-foreground">
                                Judge Reasoning
                              </p>
                              <p className="mt-1 whitespace-pre-wrap">
                                {s.reasoning}
                              </p>
                            </div>
                          )}
                          {s.actual_response && (
                            <div>
                              <p className="font-medium text-muted-foreground">
                                Actual Response
                              </p>
                              <p className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap rounded bg-background p-2 text-xs">
                                {s.actual_response}
                              </p>
                            </div>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  )}
                </Fragment>
              );
            })}
          </TableBody>
        </Table>
      </Card>
    </div>
  );
}
