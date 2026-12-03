# Quality Runtime Reference

The DataM8 Quality v2 contract stores each check's execution mode, metadata and
a SQL or native definition. This target runs enabled rules with
`databricks-labs-dqx==0.17.2` and generates no Quality sidecar files.

## SQL and native definitions

SQL expressions reach DQX unchanged. Use Databricks SQL syntax and express
NULL behavior in the expression when needed.

```json
{
  "id": "amount_positive",
  "execution": "enforcement",
  "definition": {"type": "sql", "expression": "COALESCE(Amount >= 0, FALSE)"}
}
```

The DQX adapter executes a native JSON object that describes a single DQX rule.
Arrays can appear within that object. The DataM8 model can store native YAML
and text strings, which this target rejects for enabled checks.
DQX validates functions and their arguments
at runtime. The adapter preserves native metadata such as `filter`,
`message_expr` and `user_metadata`. It rejects conflicting `name` or
`criticality` values and `for_each_column` lists that expand to multiple rules.

```json
{
  "id": "customer_unique",
  "execution": "enforcement",
  "definition": {
    "type": "native",
    "format": "json",
    "value": {
      "check": {"function": "is_unique", "arguments": {"columns": ["CustomerId"], "nulls_distinct": true}}
    }
  }
}
```

The adapter uses the check ID as `name`. Error uses DQX's error channel;
warning and info use its warn channel. The metric retains the original
DataM8 severity. A SQL rule's description still supplies the DQX message.
For example, the native check above generates:

```python
{
    "name": "customer_unique",
    "criticality": "error",
    "check": {"function": "is_unique", "arguments": {"columns": ["CustomerId"], "nulls_distinct": True}},
}
```

The [mixed fixture](../../tests/fixtures/quality/QualityFunctionProbe.json)
includes checks over committed target rows and a native check over the
materialized aggregate result.

## Monitoring bindings and result contract

Monitoring SQL is unchanged except for `{target}` outside quoted values and
comments. The adapter binds the target through Databricks
`IDENTIFIER(:dm8_target)` with a quoted table name. Cross-table queries supply
their own executable relation and their deployment must establish load order
and freshness across environments.

Without `input`, row monitoring evaluates the complete committed target. Empty input
reports NO_DATA. An aggregate query must return exactly one row and exactly:

- `checked_rows`: a nonnegative, non-NULL integer fitting BIGINT.
- `measured_value`: a finite numeric value or NULL.

The notebook groups aggregate checks on the same entity by exact query text.
Each section shows the model SQL, the rules that share its measurement, and each
rule's status. Rule descriptions from the model appear alongside the relevant
checks. The runtime binds `{target}` before executing the SQL and includes the
original model query in each check's audit parameters. It collects at most two result rows in one SQL
action per group, validates the result and recreates a DataFrame from exactly
those values for DQX.
The DQX action cannot re-execute the original query: measured value and status
share the same result even for mutable sources or volatile SQL functions. The
technical helper validates the collected shape, types and values, not SQL.
`input.onEmpty: no_data` reports NO_DATA when `checked_rows = 0` and skips the DQX
condition after result validation; `evaluate` executes the condition. Aggregate
`failed_rows` stays NULL. Monitoring violations become results; observable
technical errors or DQX skips fail the task.

The [basic fixture](../../tests/fixtures/quality/QualityProbe.json) expresses
completeness, freshness and row count in SQL. The
[window fixture](../../tests/fixtures/quality/QualityNativeProbe.json)
uses inline permitted values for a self-contained aggregate check.

## Enforcement, audit and jobs

Enforcement runs on the full prepared input before splitting or SCD/merge staging.
For example, `Id IS NULL OR COUNT(*) OVER (PARTITION BY Id) = 1` marks every
non-NULL duplicate and preserves unique rows and all row copies. NULL guards,
composite keys and filtered conditional SUM windows belong to the expression.
The generator does not deduplicate or filter rule inputs. Native `is_unique`
uses DQX's window-based dataset implementation and flags every member of a
duplicate group, including identical copies. Simple and composite keys retain
the original row-to-result association.

Before execution, the runtime asks DQX to deserialize checks and requires its own
row-preservation guarantee: row rules qualify directly; dataset rules must carry
DQX's `row_preserving` marker. DQX 0.17.2 marks `is_unique` accordingly. Unmarked
dataset functions (for example `compare_datasets`) fail technically before
quarantine, target or metrics writes. No DataM8 function allowlist is used. The
same boundary protects row-monitoring counts and single-row aggregate results.
An aggregate DQX result must still contain exactly one row. This relies on DQX's
contract; custom functions that falsely claim row preservation are unsupported.

Without an override, errors route to quarantine and warnings and info stay in
the target stream. A check can explicitly keep, drop, quarantine or fail.
When a row violates several checks, the highest priority wins: fail,
quarantine, drop, keep. The job writes metrics and aborts on a fail violation
before writing either the target or quarantine. Empty and fully excluded
outputs preserve existing targets.

The gate counts each row with at least one error once, regardless of its
action. It fails strictly above the configured percentage after regular
writes and metrics. If every row is excluded, the gate still evaluates after
metrics are written and reports that the target was not written. The
quality gate and the fail action use separate paths.

Only entities with enforcement checks receive a nullable quarantine table with
`__dm8_dq_audit`, without target identity, NOT NULL or PK constraints. Every
configured entity receives central metric DDL. The existing metric and audit
schemas, rule-set hashes, run/attempt IDs and idempotent transaction identities
remain in use. Whole business records are not automatically displayed.

Monitoring-only DML has no Quality/DQX imports or library dependency. Mixed jobs
retain ALL_DONE and use an attempt-specific signal written only after a
successful Target write followed by a gate failure. Technical failures and
fail-action aborts skip monitoring. Successful empty loads keep their existing
behavior. Entities with only disabled checks generate no Quality artifacts or
tasks. Quality jobs require classic compute.

## Runtime and permission boundaries

SQL validity is determined by Databricks/DQX during execution. Generation can
succeed with invalid SQL. The framework rejects skipped checks when DQX exposes
skip results; on empty input certain invalid rules may not produce any error or
skip rows and cannot reliably be detected. NO_DATA is not proof of rule validity.
An aggregate `no_data` condition is intentionally not executed.

Monitoring SQL is **not guaranteed read-only**. Arbitrary model SQL executes with
the task principal's permissions, and side effects can occur before result-shape
validation fails. Use only trusted model configurations. Parameterized table
bindings protect those names; they do not sandbox the surrounding SQL.
Operators must constrain Unity Catalog and compute permissions: monitor principals
need SELECT on targets/references and metric-write permissions, not target/reference
write or schema-management permissions. DML needs its intended target/quarantine
writes; DDL requires separate creation/management rights. A shared principal with
broader rights retains those rights inside model SQL. The framework does not
change principals, grants or existing job orchestration.

## Verification and deployment

Run local tests and clean generation on disposable copies. Acceptance notebooks
under `tests/fixtures/quality` require an explicitly isolated `dm8_quality_test_*`
catalog and classic compute. Generate and upload the matching notebooks, functions
and technical helper together while affected jobs are stopped. Clean generation
removes old Quality manifests/YAMLs; keep the general solution manifest, job YAMLs
and bundle. Deleted checks do not remove historical audit data or existing tables.

Do not change MigrationFramework, migrate databases or reset live data for this
cleanup. Negative acceptance probes require a specific Spark SQL condition or the native
invalid-expression skip of the exact rule. A per-copy nonce prevents accepting an
unrelated result. Target, quarantine and metric table IDs/Delta versions must be
unchanged; infrastructure, import and permission errors fail the test. The
[aggregate snapshot test](../../tests/fixtures/quality/aggregate_snapshot_acceptance.py)
executes the generated cell with an instrumented source and requires one source
evaluation.

Never commit private workspace bindings or credentials.

For native functions, stage `QualityFunctionProbe.json` beside the other fixture
entities and run [function acceptance](../../tests/fixtures/quality/function_acceptance.py).
It supplements the existing SQL acceptance; neither replaces the other. Cloud
execution is performed separately by the operator, not by routine local checks.

When upgrading DQX, avoid combining an older cluster-scoped DQX installation with
the new task-scoped pin: Databricks rejects duplicate package versions. Use clean
classic compute or remove the old cluster library and restart in a coordinated
change. Do not upgrade a cluster shared by jobs that still require the older pin.
