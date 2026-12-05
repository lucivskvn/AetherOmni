---
applyTo: "**/*"
---

# SonarQube MCP Instructions

Read `AGENTS.md` and `docs/scanner_setup.md` before using Sonar tooling. Those documents own the repository's SonarCloud connection, authentication, scope, supply-chain, and analysis-boundary policy. This file only covers MCP usage.

## MCP usage

- Use the MCP server for read-only retrieval and triage: projects, issues, hotspots, measures, branches, pull requests, and quality gates.
- For this repository, pass the project key defined in `docs/scanner_setup.md` explicitly. If the user means another project or the key is uncertain, use `search_my_sonarqube_projects` instead of guessing.
- Use `branch` for branch-based analysis and `pullRequest` only for a SonarCloud pull-request key. Do not pass a Git branch name to a pull-request parameter.
- Remote results reflect completed server analysis and can lag local edits. Do not use them to verify a just-created local fix before a remote analysis exists.
- If a requested analysis or mutation tool is absent, do not invent it; use the available read-only tools and report the limitation.

## Troubleshooting

- Authentication, organization, project-key, token-storage, and analysis-boundary setup are owned by `docs/scanner_setup.md`; do not mirror that setup here.
- If a project is not found, confirm it with the project search tool instead of guessing.
- Treat snippet or single-file analysis as advisory; it does not replace hosted project analysis or `run_checks.sh`.
