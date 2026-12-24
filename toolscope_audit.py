"""Read-only MCP permission audit using exported OTLP JSON evidence."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import stat
import sys


LIMIT = 32 * 1024 * 1024
MAX_SPANS = 100_000
OP = "gen_ai.operation.name"
METHOD = "mcp.method.name"
TOOL = "gen_ai.tool.name"
SERVER = "toolscope.audit.server_id"


class InputError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InputError(message)


def obj(value, message):
    require(isinstance(value, dict), message)
    return value


def array(value, message):
    require(isinstance(value, list), message)
    return value


def label(value, message):
    require(isinstance(value, str) and 0 < len(value) <= 256
            and value.isprintable() and value.strip() == value, message)
    return value


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON member")
    return result


def reject_constant(_):
    raise InputError("non-JSON constant")


def snapshot(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def load(path, kind, *, seen=None):
    try:
        initial = path.stat()
        require(stat.S_ISREG(initial.st_mode), "expected a regular file")
        with path.open("rb") as file:
            opened = os.fstat(file.fileno())
            require(snapshot(initial) == snapshot(opened), "file changed before reading")
            if seen is not None:
                identity = (opened.st_dev, opened.st_ino) if opened.st_ino else path.resolve()
                require(identity not in seen, "duplicate trace file")
                seen.add(identity)
            require(opened.st_size <= LIMIT, "file exceeds 32 MiB")
            raw = file.read(opened.st_size + 1)
            # Windows stat and fstat can report different ctimes for an unchanged file.
            final = os.fstat(file.fileno())
            require(len(raw) == opened.st_size and opened.st_ctime_ns == final.st_ctime_ns
                    and snapshot(opened) == snapshot(final) == snapshot(path.stat()),
                    "file changed during reading")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    except InputError as exc:
        raise InputError(f"{kind}: {exc}") from None
    except (ValueError, OSError, RecursionError):
        raise InputError(f"{kind}: unreadable file or invalid UTF-8 JSON") from None


def parse_catalog(value):
    sources = obj(value, "catalog must be an object keyed by server ID")
    require(bool(sources), "catalog must include a server")
    exposed = set()
    for server, response in sources.items():
        label(server, "invalid catalog server ID")
        response = obj(response, "MCP response must be an object")
        require(response.get("jsonrpc") == "2.0" and "error" not in response
                and type(response.get("id")) in (str, int), "invalid MCP response envelope")
        result = obj(response.get("result"), "MCP response requires an object result")
        require("nextCursor" not in result and result.get("resultType") == "complete",
                "MCP response must be complete and unpaginated")
        require(type(result.get("ttlMs")) is int and result["ttlMs"] >= 0
                and result.get("cacheScope") in ("public", "private"),
                "invalid MCP catalog cache metadata")
        for tool in array(result.get("tools"), "MCP result requires a tools array"):
            tool = obj(tool, "MCP tool must be an object")
            name = label(tool.get("name"), "invalid MCP tool name")
            schema = obj(tool.get("inputSchema"), "MCP tool requires an inputSchema object")
            require(schema.get("type") == "object", "MCP inputSchema root type must be object")
            require((server, name) not in exposed, "duplicate tool in MCP catalog")
            exposed.add((server, name))
    return exposed


def parse_policy(value):
    value = obj(value, "policy must be an object")
    require(set(value) == {"schemaVersion", "scope", "allow"}
            and type(value["schemaVersion"]) is int and value["schemaVersion"] == 1,
            "policy must contain schemaVersion 1, scope and allow")
    scope = label(value["scope"], "invalid policy scope")
    allowed = set()
    for row in array(value["allow"], "policy allow must be an array"):
        require(isinstance(row, dict) and set(row) == {"server", "tool"},
                "policy entries require server and tool")
        key = (label(row["server"], "invalid policy server ID"),
               label(row["tool"], "invalid policy tool name"))
        require(key not in allowed, "duplicate policy tool")
        allowed.add(key)
    return scope, allowed


def span_fields(span):
    fields = {}
    for attribute in array(span.get("attributes", []), "span attributes must be an array"):
        attribute = obj(attribute, "span attribute must be an object")
        key = attribute.get("key")
        require(isinstance(key, str) and bool(key), "invalid span attribute key")
        if key in (OP, METHOD, TOOL, SERVER):
            require(key not in fields, "duplicate audit span attribute")
            value = obj(attribute.get("value"), "audit attribute value must be an object")
            require(set(value) == {"stringValue"}, "audit attribute must be an OTLP stringValue")
            fields[key] = label(value["stringValue"], "invalid audit attribute string")
    return fields


def hex_id(value, length):
    require(isinstance(value, str) and len(value) == length
            and re.fullmatch(r"[0-9a-fA-F]+", value) and value != "0" * length,
            "tool span requires valid OTLP traceId and spanId")
    return value.lower()


def iter_spans(value):
    trace = obj(value, "trace must be an OTLP JSON object")
    for resource in array(trace.get("resourceSpans"), "trace requires a resourceSpans array"):
        resource = obj(resource, "resourceSpans entry must be an object")
        for scope in array(resource.get("scopeSpans", []), "scopeSpans must be an array"):
            scope = obj(scope, "scopeSpans entry must be an object")
            for span in array(scope.get("spans", []), "spans must be an array"):
                yield obj(span, "span must be an object")


def observe(value):
    return observe_traces((value,))


def observe_traces(traces):
    seen = {}
    total = 0
    spans = (span for trace in traces for span in iter_spans(trace))
    for span in spans:
        total += 1
        require(total <= MAX_SPANS,
                f"trace files exceed {MAX_SPANS} spans")
        fields = span_fields(span)
        method = fields.get(METHOD)
        operation = fields.get(OP)
        if method != "tools/call" and operation != "execute_tool" and SERVER not in fields:
            continue
        require((method == "tools/call" and operation in (None, "execute_tool"))
                or (method is None and operation == "execute_tool"),
                "conflicting MCP tool execution markers")
        identity = (hex_id(span.get("traceId"), 32), hex_id(span.get("spanId"), 16))
        key = (fields.get(SERVER), fields.get(TOOL))
        require(identity not in seen or seen[identity] == key, "conflicting duplicate tool span")
        seen[identity] = key
    observed = Counter(key for key in seen.values() if None not in key)
    return observed, len(seen) - sum(observed.values()), total


def report_rows(keys, observed, counts=False):
    return [dict(server=server, tool=tool,
                 **({"spans": observed[server, tool]} if counts else {}))
            for server, tool in sorted(keys)]


def audit(catalog, trace, policy, expected_scope=None, *, min_tool_spans=1):
    return audit_traces(catalog, (trace,), policy, expected_scope, min_tool_spans=min_tool_spans)


def audit_traces(catalog, traces, policy, expected_scope=None, *, min_tool_spans=1):
    require(type(min_tool_spans) is int and 1 <= min_tool_spans <= MAX_SPANS,
            f"minimum tool spans must be between 1 and {MAX_SPANS}")
    exposed = parse_catalog(catalog)
    scope, allowed = parse_policy(policy)
    if expected_scope is not None:
        expected_scope = label(expected_scope, "invalid expected policy scope")
        require(scope == expected_scope, "policy scope does not match --expect-scope")
    observed, unattributed, total = observe_traces(traces)
    known = set(observed)
    attributed = sum(observed.values())

    reasons = []
    if unattributed:
        reasons.append("unattributed_tool_spans")
    if not known:
        reasons.append("no_attributed_tool_spans")
    elif attributed < min_tool_spans:
        reasons.append("insufficient_attributed_tool_spans")
    if known - exposed:
        reasons.append("observed_tools_missing_from_catalog")
    violations = known - allowed
    status = 2 if reasons else 1 if violations else 0
    evidence = {"inputSpans": total, "uniqueToolSpans": attributed + unattributed,
                "unattributedToolSpans": unattributed, "incompleteReasons": reasons}
    if min_tool_spans > 1:
        evidence.update(minToolSpans=min_tool_spans, attributedToolSpans=attributed)
    return status, {
        "schemaVersion": 1,
        "scope": scope,
        "status": ("no_observed_violation", "observed_violation", "incomplete_evidence")[status],
        "evidence": evidence,
        "observedTools": report_rows(known, observed, counts=True),
        "observedWithoutApproval": report_rows(violations, observed, counts=True),
        "observedNotInCatalog": report_rows(known - exposed, observed, counts=True),
        "exposedWithoutObservation": report_rows(exposed - known, observed),
        "exposedWithoutApproval": report_rows(exposed - allowed, observed),
        "approvedNotInCatalog": report_rows(allowed - exposed, observed),
    }


def load_trace_files(paths):
    seen = set()
    for path in paths:
        yield load(path, "trace", seen=seen)


def markdown(report):
    """Render only aggregate evidence and public report fields."""
    def cell(text):
        # Labels can contain pipes, backticks, mentions and HTML. Keep the
        # table structure independent of all untrusted names in the export.
        body = "".join(c if c.isalnum() or c in " ._-" else f"&#{ord(c)};" for c in text)
        return "<code>" + body + "</code>"

    evidence = report["evidence"]
    unique = evidence["uniqueToolSpans"]
    missing = evidence["unattributedToolSpans"]
    lines = ["# Tool permission audit", "", f"**{report['status']}**", "",
             f"Policy scope {cell(report['scope'])}", "",
             "| Input spans | Distinct tool spans | Attributed | Unattributed | Required attributed |",
             "| ---: | ---: | ---: | ---: | ---: |",
             f"| {evidence['inputSpans']} | {unique} | {unique - missing} | {missing} | "
             f"{evidence.get('minToolSpans', 1)} |"]
    if evidence["incompleteReasons"]:
        lines.extend(["", "## Evidence gaps", ""])
        lines.extend(f"- `{reason}`" for reason in evidence["incompleteReasons"])
    for key, title in [
        ("observedWithoutApproval", "Observed without approval"),
        ("observedNotInCatalog", "Observed outside the catalog"),
        ("exposedWithoutObservation", "Exposed without an observed call"),
        ("exposedWithoutApproval", "Exposed without approval"),
        ("approvedNotInCatalog", "Approved outside the catalog"),
        ("observedTools", "All attributed calls"),
    ]:
        rows = report[key]
        lines.extend(["", f"## {title} ({len(rows)})", ""])
        if not rows:
            lines.append("No entries.")
            continue
        counted = "spans" in rows[0]
        lines.extend(["| Server | Tool |" + (" Spans |" if counted else ""),
                      "| --- | --- |" + (" ---: |" if counted else "")])
        for row in rows:
            count = f" {row['spans']} |" if counted else ""
            lines.append(f"| {cell(row['server'])} | {cell(row['tool'])} |{count}")
    lines.extend(["", "The lists overlap. Unobserved tools require review before changing permissions."])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--trace", required=True, type=Path, action="append",
                        help="OTLP JSON file. Repeat for exports in the same policy scope.")
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--format", choices=("json", "markdown"), default="json",
                        help="Choose the report format without changing the exit status.")
    parser.add_argument("--expect-scope",
                        help="Require the policy scope to equal this exact value.")
    parser.add_argument("--min-tool-spans", type=int, default=1,
                        help="Minimum distinct, attributed tool spans after deduplication.")
    args = parser.parse_args(argv)
    try:
        traces = load_trace_files(args.trace)
        status, report = audit_traces(load(args.catalog, "catalog"), traces,
                                      load(args.policy, "policy"), args.expect_scope,
                                      min_tool_spans=args.min_tool_spans)
    except InputError as exc:
        print(f"toolscope-audit: {exc}", file=sys.stderr)
        return 2
    output = markdown(report) if args.format == "markdown" else json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    sys.stdout.buffer.write(output.encode("utf-8"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
