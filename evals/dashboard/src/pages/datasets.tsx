import { useState } from "react";
import { Link } from "react-router-dom";
import { useApi } from "@/hooks/use-api";
import { getDatasets, createDataset, type Dataset } from "@/lib/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Plus, Database, FlaskConical, BarChart3 } from "lucide-react";
import { slugifyEntityId } from "@/lib/utils";

export function DatasetsPage() {
  const { data: datasets, loading, refetch } = useApi(getDatasets);
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");

  async function handleCreate() {
    if (!name.trim()) return;
    await createDataset({
      id: slugifyEntityId(name),
      name,
      description: desc,
    });
    setName("");
    setDesc("");
    setOpen(false);
    refetch();
  }

  if (loading) return <Skeleton />;

  return (
    <div>
      <div className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Eval Datasets</h1>
          <p className="text-sm text-muted-foreground">
            Manage your evaluation scenario sets
          </p>
        </div>
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogTrigger>
            <Button>
              <Plus className="mr-2 h-4 w-4" /> New Dataset
            </Button>
          </DialogTrigger>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Create Dataset</DialogTitle>
            </DialogHeader>
            <div className="grid gap-4 py-4">
              <Input
                placeholder="Dataset name"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
              <Textarea
                placeholder="Description (optional)"
                value={desc}
                onChange={(e) => setDesc(e.target.value)}
              />
              <Button onClick={handleCreate}>Create</Button>
            </div>
          </DialogContent>
        </Dialog>
      </div>

      {!datasets?.length ? (
        <Card>
          <CardContent className="py-12 text-center">
            <Database className="mx-auto mb-4 h-12 w-12 text-muted-foreground/50" />
            <p className="text-muted-foreground">
              No datasets yet. Create one or import from JSON.
            </p>
          </CardContent>
        </Card>
      ) : (
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {datasets.map((d: Dataset) => (
            <Link key={d.id} to={`/datasets/${d.id}`}>
              <Card className="transition-colors hover:border-primary/50">
                <CardHeader className="pb-3">
                  <CardTitle className="text-base">{d.name}</CardTitle>
                  {d.description && (
                    <CardDescription className="line-clamp-2">
                      {d.description}
                    </CardDescription>
                  )}
                </CardHeader>
                <CardContent>
                  <div className="flex gap-3">
                    <Badge variant="secondary" className="gap-1">
                      <FlaskConical className="h-3 w-3" />
                      {d.scenario_count} scenarios
                    </Badge>
                    <Badge variant="secondary" className="gap-1">
                      <BarChart3 className="h-3 w-3" />
                      {d.run_count} runs
                    </Badge>
                  </div>
                  <p className="mt-3 text-xs text-muted-foreground">
                    Updated {new Date(d.updated_at).toLocaleDateString()}
                  </p>
                </CardContent>
              </Card>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}

function Skeleton() {
  return (
    <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      {[1, 2, 3].map((i) => (
        <Card key={i} className="animate-pulse">
          <CardHeader>
            <div className="h-5 w-32 rounded bg-muted" />
          </CardHeader>
          <CardContent>
            <div className="h-4 w-48 rounded bg-muted" />
          </CardContent>
        </Card>
      ))}
    </div>
  );
}
