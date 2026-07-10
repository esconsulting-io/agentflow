import { Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import { getRuns, type Run } from "@/lib/api";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { BarChart3 } from "lucide-react";

export function RunsListPage() {
  const { data: runs, loading } = useApi(getRuns);

  return (
    <div>
      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight">All Runs</h1>
        <p className="text-sm text-muted-foreground">
          Evaluation runs across all datasets
        </p>
      </div>

      {loading ? (
        <p className="text-muted-foreground">Loading...</p>
      ) : !runs?.length ? (
        <Card>
          <CardContent className="py-12 text-center">
            <BarChart3 className="mx-auto mb-4 h-12 w-12 text-muted-foreground/50" />
            <p className="text-muted-foreground">
              No runs yet. Import scored results to get started.
            </p>
          </CardContent>
        </Card>
      ) : (
        <Card>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Tag</TableHead>
                <TableHead>Dataset</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Commit</TableHead>
                <TableHead>Date</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {runs.map((r: Run) => (
                <TableRow key={r.id}>
                  <TableCell>
                    <Link
                      to={`/runs/${r.id}`}
                      className="font-medium text-primary hover:underline"
                    >
                      {r.tag}
                    </Link>
                  </TableCell>
                  <TableCell>
                    <Link
                      to={`/datasets/${r.dataset_id}`}
                      className="text-sm hover:underline"
                    >
                      {r.dataset_id}
                    </Link>
                  </TableCell>
                  <TableCell>
                    <Badge
                      variant={
                        r.status === "completed" ? "default" : "secondary"
                      }
                    >
                      {r.status}
                    </Badge>
                  </TableCell>
                  <TableCell>
                    {r.commit_sha ? (
                      <code className="text-xs">
                        {r.commit_sha.slice(0, 8)}
                      </code>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground">
                    {new Date(r.created_at).toLocaleString()}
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
