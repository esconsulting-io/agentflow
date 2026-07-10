import { Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import { getScenarios, type Scenario } from "@/lib/api";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { FlaskConical } from "lucide-react";
import { useState } from "react";

export function ScenariosListPage() {
  const { data: scenarios, loading } = useApi(getScenarios);
  const [filter, setFilter] = useState("");

  const filtered = (scenarios || []).filter(
    (s: Scenario) =>
      s.id.toLowerCase().includes(filter.toLowerCase()) ||
      s.agent.toLowerCase().includes(filter.toLowerCase()) ||
      s.dataset_id.toLowerCase().includes(filter.toLowerCase())
  );

  return (
    <div>
      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight">All Scenarios</h1>
        <p className="text-sm text-muted-foreground">
          Browse and search across all eval datasets
        </p>
      </div>

      <div className="mb-4">
        <Input
          placeholder="Filter by ID, agent, or dataset..."
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          className="max-w-sm"
        />
      </div>

      {loading ? (
        <p className="text-muted-foreground">Loading...</p>
      ) : !filtered.length ? (
        <Card>
          <CardContent className="py-12 text-center">
            <FlaskConical className="mx-auto mb-4 h-12 w-12 text-muted-foreground/50" />
            <p className="text-muted-foreground">
              {filter ? "No matching scenarios" : "No scenarios yet"}
            </p>
          </CardContent>
        </Card>
      ) : (
        <Card>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Scenario ID</TableHead>
                <TableHead>Dataset</TableHead>
                <TableHead>Agent</TableHead>
                <TableHead className="text-center">Turns</TableHead>
                <TableHead>Source</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {filtered.map((s: Scenario) => (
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
                    <Link
                      to={`/datasets/${s.dataset_id}`}
                      className="text-sm hover:underline"
                    >
                      {s.dataset_id}
                    </Link>
                  </TableCell>
                  <TableCell>
                    <Badge variant="outline">{s.agent}</Badge>
                  </TableCell>
                  <TableCell className="text-center">{s.turn_count}</TableCell>
                  <TableCell className="text-sm text-muted-foreground">
                    {s.source_conversation_id}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Card>
      )}
    </div>
  );
}
