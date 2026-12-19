import { createApp } from "vue";
import App from "./App.vue";
import { observeGeneratedTableColumns } from "./components/tables/responsive-columns";
import "@esconsulting-io/acorn-ui-elements/styles.css";
import "./theme.css";
import "./styles.css";
import "./surface-headers.css";
import "./surface-motion.css";

const root = document.querySelector<HTMLElement>("#app")!;
const stopTables = observeGeneratedTableColumns(root);
const app = createApp(App);
app.onUnmount(stopTables);
app.mount(root);
