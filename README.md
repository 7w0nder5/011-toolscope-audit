# ToolScope Audit

An offline CI check for AI agents using MCP tools. Compare a tool catalog, an approved policy, and an OpenTelemetry trace export to find tool executions that the policy did not approve, and exposed tools that this sample did not exercise.

[中文说明](README.zh-CN.md)

[Catalog](examples/catalog.json) · [Policy](examples/policy.json) · [Trace](examples/trace.json) · [Audit tests](tests/test_audit.py)

## When to use it

Run ToolScope Audit in CI after an agent evaluation, before approving a broader tool policy, or during an incident review that needs a reproducible list of observed MCP calls. A single trace file may contain multiple OTLP resource and instrumentation-scope groups; the audit combines their spans and deduplicates repeated exports by trace and span ID.

## Run it

Python 3.10+; no dependencies, service, API keys, or network access. From this repository:

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json
```

The synthetic example exits `1`: `documents/read` is approved, `tickets/read` is not, and `documents/search` is exposed but unobserved. Tool names are compared exactly together with their server IDs, so two servers can expose `read` without sharing an authorization.

In CI, bind the command to the intended authorization scope so selecting a different policy file cannot silently relabel the report:

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json --expect-scope support-triage-demo
```

`--expect-scope` compares the supplied value exactly with the policy's `scope` before any trace is processed. A mismatch exits `2` without a report. This check binds CI configuration to the policy label; it cannot prove that an exported trace came from that real-world scope.

If a release check expects at least 100 tool executions, add `--min-tool-spans 100`. Only attributed executions with distinct trace and span IDs count. Short samples exit 2 and keep any observed violations in the report. This checks the sample size, not whether all tools or user workflows were exercised.

## Attach an audit to a review

```sh
python toolscope_audit.py --catalog examples/catalog.json --trace examples/trace.json --policy examples/policy.json --format markdown
```

The example exits `1`. The table separates the unapproved call to `tickets/read` from the exposed but unobserved `documents/search`. A tool can appear in several tables. With `--min-tool-spans 3` it exits `2` and shows both the evidence gap and the known violation. The report includes server and tool names. Check these identifiers before sharing.

## Review overlapping exports

If an evaluation crosses a log rotation, pass `--trace` once per distinct export. A second path to the same file, including a hard link, would inflate `inputSpans` and is rejected. Export a closed log segment first. If the file changes during reading, the audit stops without printing a partial report. Keep the catalog and approval scope the same for all files.

```sh
python toolscope_audit.py --catalog examples/catalog.json --policy examples/policy.json --trace first.json --trace second.json
```

Each file is loaded in turn. `inputSpans` includes repeats, while `uniqueToolSpans` counts each trace ID and span ID pair once across files. Conflicting attributions for the same pair stop the run with exit 2 and no partial report.

The repository includes a second checked-in export with one repeated span and one new approved call. Reproduce rotation handling with real files:

```sh
python toolscope_audit.py --catalog examples/catalog.json --policy examples/policy.json --expect-scope support-triage-demo --trace examples/trace.json --trace examples/trace-continued.json
```

The command exits `1` because the original `tickets/read` call remains unapproved. Its evidence is `inputSpans: 4`, `uniqueToolSpans: 3`, `unattributedToolSpans: 0`; `documents/read` has `spans: 2`, proving that the repeated export is removed while the new span is retained. Tests execute this exact command and assert the report.

## Prepare the three inputs

Capture all three for one workload, environment and authorization context, within an appropriate observation window. The policy scope labels this selection; the program cannot prove that the files actually share it.

| Input | Exact v1 contract |
| --- | --- |
| `--catalog` | An object mapping caller-assigned server IDs to complete JSON-RPC 2.0 `tools/list` exports in the MCP `2026-07-28` response shape. Requires `id`, `resultType: "complete"`, nonnegative integer `ttlMs`, `cacheScope` (`public` or `private`), `tools`, and each tool's `name` and `inputSchema` with root `type: "object"`. A `nextCursor` member is rejected; exporters must first collect all pages into a complete inventory. Older response shapes are not auto-detected. |
| `--trace` | One OTLP JSON trace payload with `resourceSpans` → `scopeSpans` → `spans`. Accepts native MCP `mcp.method.name` = `tools/call` or a GenAI `gen_ai.operation.name` = `execute_tool` span without an MCP method. When both markers are present they must agree. The tool name is `gen_ai.tool.name`; attach the custom attribute `toolscope.audit.server_id` to relevant tool execution spans, equal to the catalog server ID. Use OTLP `stringValue` for each attribute. Export the relevant MCP workload only. |
| `--policy` | `{ "schemaVersion": 1, "scope": "support-triage", "allow": [{ "server": "documents", "tool": "read" }] }`. Exact keys only; an empty `allow` explicitly approves no tools. |

Use the server identity from the client instrumentation that actually dispatches a call. Do not derive it from the human-readable span name or guess it from the tool name. No vendor-specific field fallbacks are applied. Valid tool spans use OTLP hexadecimal trace and span IDs; repeat copies of the same identified span and attribution are counted once. Conflicting copies fail validation. An execution span without a server ID or tool name is reported as unattributed. Failed executions still count as observations: this audit does not prove the tool succeeded.

Identity labels are printable nonempty strings no longer than 256 characters with no leading or trailing whitespace. Inputs are UTF-8 JSON files, each up to 32 MiB, with at most 100,000 spans across all trace files in one run. Duplicate JSON members, duplicate catalog/policy entries, and malformed required structures are rejected. This is a validator for the consumed subset, not a general OTLP or MCP validator.

References: [MCP tools protocol](https://modelcontextprotocol.io/specification/2026-07-28/server/tools), [OTLP JSON encoding](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding), [OTel MCP conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/mcp.md), [OTel tool execution conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/execute-tool.md).

## Read the report

By default, machine-readable JSON is written to stdout, consistently sorted by server and tool. Use `observedTools` as evidence for a policy review, not as an automatic replacement for the approved policy.

| Exit | Meaning |
| --- | --- |
| `0` | No violation in the attributed observations against the supplied policy. |
| `1` | At least one attributed observation is outside the approved policy. |
| `2` | Input error (stderr, no report), or incomplete evidence (report still emitted). Incomplete means no attributable executions, unattributed executions, or attributed observations absent from the catalog. It takes precedence over `1`; known violations stay in the report. |

`exposedWithoutObservation`, `exposedWithoutApproval` and `approvedNotInCatalog` are review lists, not CI violations. The policy is an execution allowlist, not a declaration of which tools the server is permitted to advertise. Only identifiers and counts enter the report: tool arguments, outputs, descriptions and raw span payloads are not copied. Identifiers themselves can still be sensitive. Keep input files and reports private where appropriate.

Sampling, an incorrect scope, missing instrumentation, a forged export, or a stale catalog can all hide or misattribute behavior. A clean report means only that the supplied evidence did not show a violation. The tool neither invokes MCP tools nor changes any live policy.

Run tests with `python -B -m unittest discover -s tests -v`. [MIT license](LICENSE).


---

[Project index](https://github.com/7w0nder5)　·　[CI runs](https://github.com/7w0nder5/011-toolscope-audit/actions)
