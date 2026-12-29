import { createApp, defineAsyncComponent } from "vue";
import { rendererKey, standaloneSetup } from "./elements/host";
import { siteArtifactRenderers } from "./artifacts/renderers";
import "./standalone.css";
import App from "./App.vue";
import { observeGeneratedTableColumns } from "./components/tables/responsive-columns";
import "@es-agentflow/acorn-ui-elements/styles.css";
import "./theme.css";
import "./styles.css";
import "./surface-headers.css";
import "./surface-motion.css";

const root = document.querySelector<HTMLElement>("#app")!;
const stopTables = observeGeneratedTableColumns(root);
const app = createApp(App);
app.provide(rendererKey, siteArtifactRenderers);
app.provide(standaloneSetup, defineAsyncComponent(() => import("./artifacts/project-brief/ArtifactDemoSetup.vue")));
app.onUnmount(stopTables);
app.mount(root);
