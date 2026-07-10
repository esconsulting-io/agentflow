import { useParams, Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import {
  getScenarios,
  getRunSummaries,
  type Scenario,
  type RunSummary,
} from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ScoreBadge } from "@/components/score-badge";
import { ScoreChart } from "@/components/score-chart";
import { Plus, ArrowLeft } from "lucide-react";

export function DatasetDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { data: scenarios, loading: loadingS } = useApi(
    () => getScenarios(id!),
    [id]
  );
  const { data: summaries, loading: loadingR } = useApi(
    () => getRunSummaries(id!),
    [id]
  );

  return (
    <div>
      <div className="mb-6">
        <Link
          to="/"
          className="mb-2 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
        >
          <ArrowLeft className="h-4 w-4" /> Datasets
        </Link>
        <div className="flex items-center justify-between">
          <h1 className="text-2xl font-bold tracking-tight">{id}</h1>
          <Link to={`/scenarios/new?dataset_id=${id}`}>
            <Button size="sm">
              <Plus className="mr-2 h-4 w-4" /> Add Scenario
            </Button>
          </Link>
        </div>
      </div>

      <Tabs defaultValue="scenarios">
        <TabsList>
          <TabsTrigger value="scenarios">
            Scenarios ({scenarios?.length ?? "..."})
          </TabsTrigger>
          <TabsTrigger value="runs">
            Run History ({summaries?.length ?? "..."})
          </TabsTrigger>
        </TabsList>

        <TabsContent value="scenarios" className="mt-4">
          {loadingS ? (
            <p className="text-muted-foreground">Loading...</p>
          ) : !scenarios?.length ? (
            <Card>
              <CardContent className="py-8 text-center text-muted-foreground">
                No scenarios yet. Add one or import from JSON.
              </CardContent>
            </Card>
          ) : (
            <Card>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Scenario ID</TableHead>
                    <TableHead>Agent</TableHead>
                    <TableHead className="text-center">Turns</TableHead>
                    <TableHead>Source</TableHead>
                    <TableHead></TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {scenarios.map((s: Scenario) => (
                    <TableRow key={s.id}>
                      <TableCell>
                        <Link
                          to={`/scenarios/${s.id}`}
                          className="font-medium text-primary hover:underline"
                        >
                          {s.id}
                        </Link>
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline">{s.agent}</Badge>
                      </TableCell>
                      <TableCell className="text-center">
                        {s.turn_count}
                      </TableCell>
                      <TableCell className="text-muted-foreground text-sm">
                        {s.source_conversation_id}
                      </TableCell>
                      <TableCell>
                        <Link to={`/scenarios/${s.id}/edit`}>
                          <Button variant="ghost" size="sm">
                            Edit
                          </Button>
                        </Link>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Card>
          )}
        </TabsContent>

        <TabsContent value="runs" className="mt-4 space-y-6">
          {loadingR ? (
            <p className="text-muted-foreground">Loading...</p>
          ) : !summaries?.length ? (
            <Card>
              <CardContent className="py-8 text-center text-muted-foreground">
                No runs recorded yet.
              </CardContent>
            </Card>
          ) : (
            <>
              <Card>
                <CardHeader>
                  <CardTitle className="text-base">
                    Quality Over Runs
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  <ScoreChart data={summaries} />
                </CardContent>
              </Card>

              <Card>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Tag</TableHead>
                      <TableHead>Quality</TableHead>
                      <TableHead>Correctness</TableHead>
                      <TableHead>Completeness</TableHead>
                      <TableHead>Tool Sel.</TableHead>
                      <TableHead>Formatting</TableHead>
                      <TableHead>Safety</TableHead>
                      <TableHead className="text-center">Turns</TableHead>
                      <TableHead>Date</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {summaries.map((s: RunSummary) => (
                      <TableRow key={s.run_id}>
                        <TableCell>
                          <Link
                            to={`/runs/${s.run_id}`}
                            className="font-medium text-primary hover:underline"
                          >
                            {s.tag}
                          </Link>
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_quality} />
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_correctness} />
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_completeness} />
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_tool_selection} />
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_formatting} />
                        </TableCell>
                        <TableCell>
                          <ScoreBadge value={s.avg_safety} />
                        </TableCell>
                        <TableCell className="text-center">
                          {s.turn_count}
                        </TableCell>
                        <TableCell className="text-sm text-muted-foreground">
                          {new Date(s.created_at).toLocaleDateString()}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Card>
            </>
          )}
        </TabsContent>
      </Tabs>
    </div>
  );
}
