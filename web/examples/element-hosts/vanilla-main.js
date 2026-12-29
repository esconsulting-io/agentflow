import "@es-agentflow/workspace/styles.css";
if (location.pathname === "/advisor") void import("./vanilla-advisor.js");
else void import("./vanilla-review.js");
