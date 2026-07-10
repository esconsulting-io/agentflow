import { BrowserRouter, Routes, Route } from "react-router-dom";
import { Layout } from "@/components/layout";
import { DatasetsPage } from "@/pages/datasets";
import { DatasetDetailPage } from "@/pages/dataset-detail";
import { ScenariosListPage } from "@/pages/scenarios-list";
import { ScenarioDetailPage } from "@/pages/scenario-detail";
import { ScenarioEditPage } from "@/pages/scenario-edit";
import { RunsListPage } from "@/pages/runs-list";
import { RunDetailPage } from "@/pages/run-detail";
import { ImportPage } from "@/pages/import";
import { Toaster } from "@/components/ui/sonner";

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<DatasetsPage />} />
          <Route path="datasets/:id" element={<DatasetDetailPage />} />
          <Route path="scenarios" element={<ScenariosListPage />} />
          <Route path="scenarios/new" element={<ScenarioEditPage />} />
          <Route path="scenarios/:id" element={<ScenarioDetailPage />} />
          <Route path="scenarios/:id/edit" element={<ScenarioEditPage />} />
          <Route path="runs" element={<RunsListPage />} />
          <Route path="runs/:id" element={<RunDetailPage />} />
          <Route path="import" element={<ImportPage />} />
        </Route>
      </Routes>
      <Toaster />
    </BrowserRouter>
  );
}
