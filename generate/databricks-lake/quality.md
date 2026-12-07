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
rows returned by a custom SQL query.

## Monitoring with Custom SQL Input

Without `input`, the checks use the complete committed target table. With
`input.query`, the SQL result is the DataFrame passed to DQX. The rules use the
column names returned by the query. A query may project, filter, join or group
data and return any number of rows.

For example, this query returns one row per tenant. A SQL rule can check
`missing_emails = 0` on each returned row.

```sql
SELECT Tenant, COUNT(*) - COUNT(Email) AS missing_emails
FROM {target}
GROUP BY Tenant
```

The runtime binds `{target}` outside quoted values and comments through
Databricks `IDENTIFIER(:dm8_target)` with a quoted table name. Other tables
appear in SQL under their actual names. Cross-table queries require load order
and freshness to be established by the deployment. Within an entity, checks
with exactly the same SQL share one query and its result DataFrame. The
original SQL is kept in each check's audit parameters.

- `checked_rows` counts the rows in the input DataFrame.
- `failed_rows` counts input rows that violated the check.
- `measured_value` stores the failure rate, `failed_rows / checked_rows`, or
  NULL for empty input. The existing column also retains historical values
  written by earlier versions. An aggregate value returned by the query is
  available to the rule as a normal input column.
- When the query returns zero rows, `onEmpty: no_data` skips DQX for that check.
  `evaluate` still calls DQX. Both report `NO_DATA` with counts of zero in the
  absence of a technical error. A scalar `COUNT(*)` returns one result row
  even if its source is empty, so its value is checked normally.

The fixtures cover [projections and scalar aggregates](../../tests/fixtures/quality/QualityProbe.json),
[a join](../../tests/fixtures/quality/QualityNativeProbe.json) and
[a native rule over a query result](../../tests/fixtures/quality/QualityFunctionProbe.json).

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
same boundary protects monitoring counts on either input. It relies on DQX's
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
A check set to `no_data` is skipped when its SQL query returns zero rows.

Monitoring SQL is **not guaranteed read-only**. Arbitrary model SQL executes with
the task principal's permissions, and side effects can occur before any quality check runs. Use only trusted model configurations. Parameterized table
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
[custom SQL input snapshot test](../../tests/fixtures/quality/sql_input_snapshot_acceptance.py)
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
