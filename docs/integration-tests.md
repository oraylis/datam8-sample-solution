# Local Generation Checks and Review

This repository checks the AdventureWorks model and local generation of
Databricks, documentation and Power BI artifacts and the neutral deployment bundle. It has no live integration runner.
Generated files do not establish deployment acceptance.

## Local checks

Run these checks during implementation, without a separate commit approval or
mandatory model handoff. Follow [repository instructions](../AGENTS.md) and use
a disposable complete copy with Node 24 and the Python version in the project:

```powershell
uv sync --frozen
node --test scripts/check-docs.test.mjs
node scripts/check-docs.mjs
uv run python -m unittest discover -s tests
uv run python scripts/check_generation.py --target all
```

The suite covers model references, public source placeholders, SQL Server builtin
forms/metadata and generated reader compatibility. The generation checker validates
all targets, Python syntax, notebook cells, job graphs and runtime assets using
the actual bundle includes, variables and sync configuration. A temporary-copy
workflow test checks target-clean isolation and an internal Consumer extension fixture.
It does not contact source systems or deploy generated artifacts.

The offline bundle check uses the resource includes, sync paths and Git-style
include/exclude patterns in the base bundle configuration. It checks referenced
assets and generated resource coverage, including additional authored resources.
Use the Databricks CLI to validate environment-specific target overrides before
deployment, as described in the [deployment guide](../generate/databricks-lake/DEPLOYMENT.md).

The generation workflow runs on pull requests, pushes to main and manual dispatch.
It uses read-only repository permissions and public locked dependencies; no review
variable, source credential or repository-access token is needed.

## Public-entrypoint acceptance

Use a fresh copy with an empty `plugins` folder and no repository-access token.
Validate and generate all targets; inspect newly written output. SQL fixtures mock
database I/O while using the real bundled connector. Record passes, failures and
skips separately. Native app behavior, live SQL and cloud execution require their
own authorized acceptance; local checks do not establish those results.

The quality fixtures exercise generated notebook phases, nullable quarantine
DDL, unchanged SQL expressions in inline DQX rules and window uniqueness, monitoring-only load isolation, guarded
monitoring after a threshold failure and safe target binding. The
acceptance notebooks under `tests/fixtures/quality/` require an explicitly selected
isolated catalog and classic cluster; they are not run by routine local tests.
The [native fixture](../tests/fixtures/quality/QualityFunctionProbe.json) and
[operator-run acceptance notebook](../tests/fixtures/quality/function_acceptance.py)
cover mixed SQL/native enforcement, target and custom SQL monitoring, simple/composite
uniqueness, empty data, warnings, quarantine, the quality gate and idempotent
metrics using DQX 0.17.2. Cloud execution is a separate operator step.
In a disposable solution copy, put `QualityFunctionProbe.json` and its shared
`QualityProbe.py` input function in `model/020-Core/MasterData/Customer`, generate
Databricks, then upload the generated output, `utils` and acceptance fixtures
together. Set `catalog_name`, `owner` and `workspace_root` on the acceptance
notebook; use only the isolated `dm8_quality_test_*` catalog and classic compute.

Add [QualityActionProbe.json](../tests/fixtures/quality/QualityActionProbe.json)
to the same disposable solution and regenerate for the
[routing acceptance notebook](../tests/fixtures/quality/routing_acceptance.py).
It exercises all four actions, overlapping violations, info metrics and
the distinction between a pre-write fail action and a post-write gate failure.
