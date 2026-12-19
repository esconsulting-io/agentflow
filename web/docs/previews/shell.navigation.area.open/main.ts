import { createApp } from "vue";
import "@esconsulting-io/acorn-ui-elements/styles.css";
import "../../../src/theme.css";
import "./preview.css";
import ShellPreview from "./ShellPreview.vue";

createApp(ShellPreview).mount("#app");
