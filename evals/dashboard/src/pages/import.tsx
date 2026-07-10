import { useState, useCallback } from "react";
import { importDataset } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Upload, FileJson, CheckCircle2, AlertCircle } from "lucide-react";
import { slugifyEntityId } from "@/lib/utils";

export function ImportPage() {
  const [datasetId, setDatasetId] = useState("");
  const [datasetName, setDatasetName] = useState("");
  const [jsonText, setJsonText] = useState("");
  const [importing, setImporting] = useState(false);
  const [result, setResult] = useState<{
    ok: boolean;
    message: string;
  } | null>(null);

  const handleFileUpload = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = (ev) => {
        const text = ev.target?.result as string;
        setJsonText(text);
        // Auto-detect dataset name from filename
        const name = file.name.replace(/\.json$/, "");
        if (!datasetId) setDatasetId(slugifyEntityId(name));
        if (!datasetName) setDatasetName(name);
      };
      reader.readAsText(file);
    },
    [datasetId, datasetName]
  );

  async function handleImport() {
    if (!datasetId.trim() || !jsonText.trim()) return;
    setImporting(true);
    setResult(null);
    try {
      const scenarios = JSON.parse(jsonText);
      const arr = Array.isArray(scenarios) ? scenarios : [scenarios];
      const normalizedDatasetId = slugifyEntityId(datasetId);
      const res = await importDataset({
        dataset_id: normalizedDatasetId,
        dataset_name: datasetName.trim() || normalizedDatasetId,
        scenarios: arr,
      });
      setResult({
        ok: true,
        message: `Imported ${res.scenarioCount} scenarios (${res.turnCount} turns) into "${res.dataset_id}"`,
      });
      setJsonText("");
    } catch (e) {
      setResult({
        ok: false,
        message: e instanceof Error ? e.message : "Import failed",
      });
    } finally {
      setImporting(false);
    }
  }

  let preview: { id: string; turns: number; agent: string }[] = [];
  try {
    if (jsonText.trim()) {
      const parsed = JSON.parse(jsonText);
      const arr = Array.isArray(parsed) ? parsed : [parsed];
      preview = arr.slice(0, 10).map((s: Record<string, unknown>) => ({
        id: (s.id as string) || "?",
        turns: Array.isArray(s.turns) ? s.turns.length : 0,
        agent: (s.agent as string) || "MainAgent",
      }));
    }
  } catch {
    // invalid JSON, ignore
  }

  return (
    <div className="max-w-3xl">
      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight">Import a Dataset</h1>
        <p className="text-sm text-muted-foreground">
          Import scenarios from a JSON file (meta_benchmark.json,
          core_workflows.json, etc.)
        </p>
      </div>

      <div className="space-y-4">
        <div className="grid grid-cols-2 gap-4">
          <div>
            <label className="text-sm font-medium">Dataset ID</label>
            <Input
              value={datasetId}
              onChange={(e) => setDatasetId(e.target.value)}
              placeholder="meta_benchmark"
            />
          </div>
          <div>
            <label className="text-sm font-medium">Display Name</label>
            <Input
              value={datasetName}
              onChange={(e) => setDatasetName(e.target.value)}
              placeholder="Meta Benchmark"
            />
          </div>
        </div>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <FileJson className="h-5 w-5" /> JSON Source
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex items-center gap-3">
              <label className="cursor-pointer">
                <Button variant="outline" type="button" className="pointer-events-none">
                  <Upload className="mr-2 h-4 w-4" /> Upload File
                </Button>
                <input
                  type="file"
                  accept=".json"
                  className="hidden"
                  onChange={handleFileUpload}
                />
              </label>
              <span className="text-sm text-muted-foreground">
                or paste JSON below
              </span>
            </div>
            <Textarea
              value={jsonText}
              onChange={(e) => setJsonText(e.target.value)}
              placeholder='[{"id": "scenario_id", "agent": "MainAgent", "turns": [...]}]'
              rows={12}
              className="font-mono text-xs"
            />
          </CardContent>
        </Card>

        {preview.length > 0 && (
          <Card>
            <CardHeader>
              <CardTitle className="text-sm">
                Preview ({preview.length}
                {preview.length === 10 ? "+" : ""} scenarios)
              </CardTitle>
            </CardHeader>
            <CardContent>
              <div className="flex flex-wrap gap-2">
                {preview.map((p) => (
                  <Badge key={p.id} variant="secondary" className="gap-1">
                    {p.id}
                    <span className="text-muted-foreground">
                      ({p.turns}t, {p.agent})
                    </span>
                  </Badge>
                ))}
              </div>
            </CardContent>
          </Card>
        )}

        {result && (
          <div
            className={`flex items-center gap-2 rounded-md p-3 text-sm ${
              result.ok
                ? "bg-emerald-50 text-emerald-800 dark:bg-emerald-900/20 dark:text-emerald-400"
                : "bg-red-50 text-red-800 dark:bg-red-900/20 dark:text-red-400"
            }`}
          >
            {result.ok ? (
              <CheckCircle2 className="h-4 w-4" />
            ) : (
              <AlertCircle className="h-4 w-4" />
            )}
            {result.message}
          </div>
        )}

        <Button
          onClick={handleImport}
          disabled={importing || !datasetId.trim() || !jsonText.trim()}
        >
          {importing ? "Importing..." : "Import"}
        </Button>
      </div>
    </div>
  );
}
