# Security policy

## Reporting a vulnerability

Report suspected vulnerabilities privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability**, or email engineering@useagentflow.co. Do not open a public issue, discussion, or pull
request for a security problem.

Include what you can of:

- the affected component (endpoint, worker, tool, extension point) and version or commit;
- steps to reproduce, or a proof of concept;
- the impact you expect, for example cross-tenant data access, privilege escalation, or secret disclosure.

Maintainers acknowledge each report, keep you updated in the private advisory while they investigate, and credit
you in the published advisory unless you ask otherwise. Please give us a reasonable time to release a fix before you
disclose the issue publicly.

## Scope

In scope: this repository's code and its default configuration, including tenant isolation, authentication and the
local dev auth bypass guard, tool and sandbox execution, MCP OAuth flows, and secret encryption at rest.

Out of scope: deployments that run with `DEV_AUTH_BYPASS=true` or `ENVIRONMENT` set to a development value in
production, vulnerabilities in third-party dependencies without an AgentFlow-specific exploit path (report those
upstream), and findings that need an already compromised host or database.

## Supported versions

Security fixes land on the default branch and in the next release. Older releases do not receive backports.
