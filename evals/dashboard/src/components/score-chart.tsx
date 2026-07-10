import {
  LineChart,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
  ResponsiveContainer,
} from "recharts";
import type { RunSummary } from "@/lib/api";

const DIMENSIONS = [
  { key: "avg_quality", label: "Quality", color: "#34d399" },
  { key: "avg_correctness", label: "Correctness", color: "#60a5fa" },
  { key: "avg_completeness", label: "Completeness", color: "#a78bfa" },
  { key: "avg_tool_selection", label: "Tool Sel.", color: "#22d3ee" },
  { key: "avg_formatting", label: "Formatting", color: "#fbbf24" },
  { key: "avg_safety", label: "Safety", color: "#f87171" },
] as const;

export function ScoreChart({ data }: { data: RunSummary[] }) {
  if (!data.length) return null;

  const chartData = data.map((d) => ({
    tag: d.tag,
    ...Object.fromEntries(
      DIMENSIONS.map((dim) => [dim.key, d[dim.key as keyof RunSummary]])
    ),
  }));

  return (
    <ResponsiveContainer width="100%" height={320}>
      <LineChart data={chartData}>
        <CartesianGrid strokeDasharray="3 3" stroke="hsl(var(--border))" />
        <XAxis
          dataKey="tag"
          tick={{ fontSize: 11 }}
          stroke="hsl(var(--muted-foreground))"
        />
        <YAxis
          domain={[0.3, 1]}
          tick={{ fontSize: 11 }}
          stroke="hsl(var(--muted-foreground))"
        />
        <Tooltip
          contentStyle={{
            background: "hsl(var(--card))",
            border: "1px solid hsl(var(--border))",
            borderRadius: 8,
            fontSize: 12,
          }}
          formatter={(value) => typeof value === "number" ? value.toFixed(3) : String(value)}
        />
        <Legend wrapperStyle={{ fontSize: 12 }} />
        {DIMENSIONS.map((d) => (
          <Line
            key={d.key}
            type="monotone"
            dataKey={d.key}
            name={d.label}
            stroke={d.color}
            strokeWidth={d.key === "avg_quality" ? 3 : 1.5}
            dot={{ r: 3 }}
            strokeDasharray={d.key === "avg_safety" ? "4 3" : undefined}
          />
        ))}
      </LineChart>
    </ResponsiveContainer>
  );
}
