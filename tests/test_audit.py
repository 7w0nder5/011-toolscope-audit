from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from toolscope_audit import (
    audit,
    audit_traces,
    InputError,
    load,
    load_trace_files,
    markdown,
    MAX_SPANS,
    METHOD,
    observe_traces,
    OP,
    SERVER,
    TOOL,
)


ROOT = Path(__file__).resolve().parents[1]


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.catalog, self.trace, self.policy = (
            load(ROOT / "examples" / f"{kind}.json", kind)
            for kind in ("catalog", "trace", "policy")
        )
        self.spans = self.trace["resourceSpans"][0]["scopeSpans"][0]["spans"]

    def run_audit(self):
        return audit(self.catalog, self.trace, self.policy)

    def test_markdown_uses_aggregates_and_encodes_names_as_text(self):
        _, report = self.run_audit()
        report["scope"] = "演示|`<b>&@here"
        report["observedTools"][0]["tool"] = "read|[x](url)"
        text = markdown(report)
        self.assertIn("演示&#124;&#96;&#60;b&#62;&#38;&#64;here", text)
        self.assertIn("read&#124;&#91;x&#93;&#40;url&#41;", text)
        self.assertNotIn("<b>", text)
        self.assertNotIn("@here", text)
        self.assertIn("Observed without approval (1)", text)
        self.assertIn("| <code>tickets</code> | <code>read</code> | 1 |", text)

    def test_markdown_cli_preserves_status_and_incomplete_evidence(self):
        command = [sys.executable, str(ROOT / "toolscope_audit.py"), "--format", "markdown",
                   "--catalog", str(ROOT / "examples/catalog.json"),
                   "--trace", str(ROOT / "examples/trace.json"),
                   "--policy", str(ROOT / "examples/policy.json")]
        for minimum, expected in [(1, 1), (3, 2)]:
            result = subprocess.run(command + ["--min-tool-spans", str(minimum)], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, expected)
            self.assertFalse(result.stderr)
            self.assertIn(f"| 2 | 2 | 2 | 0 | {minimum} |", result.stdout.decode("utf-8"))
            self.assertEqual(b"insufficient_attributed_tool_spans" in result.stdout, expected == 2)
            self.assertIn(b"Observed without approval (1)", result.stdout)
        invalid = subprocess.run(command + ["--min-tool-spans", "0"], capture_output=True, timeout=10)
        self.assertEqual(invalid.returncode, 2)
        self.assertFalse(invalid.stdout)
        self.assertTrue(invalid.stderr)

    def test_same_tool_on_two_servers_is_not_same_permission(self):
        status, report = self.run_audit()
        self.assertEqual(status, 1)
        self.assertEqual(report["observedWithoutApproval"], [{"server": "tickets", "tool": "read", "spans": 1}])
        self.assertEqual(report["exposedWithoutObservation"], [{"server": "documents", "tool": "search"}])

    def test_approved_observation_passes_even_if_other_tools_are_exposed(self):
        self.spans.pop()
        status, report = self.run_audit()
        self.assertEqual(status, 0)
        self.assertEqual(report["observedWithoutApproval"], [])
        self.assertEqual(len(report["exposedWithoutObservation"]), 2)
        self.assertEqual(len(report["exposedWithoutApproval"]), 2)

    def test_native_mcp_span_does_not_require_recommended_genai_operation(self):
        original = self.run_audit()
        self.spans[0]["attributes"][0] = {"key": METHOD, "value": {"stringValue": "tools/call"}}
        self.assertEqual(self.run_audit(), original)
        self.spans[0]["attributes"][0]["value"]["stringValue"] = "tools/list"
        with self.assertRaisesRegex(InputError, "conflicting MCP tool execution markers"):
            self.run_audit()

    def test_no_tool_evidence_is_not_a_pass(self):
        self.spans[:] = [{"attributes": [{"key": OP, "value": {"stringValue": "chat"}}]}]
        status, report = self.run_audit()
        self.assertEqual(status, 2)
        self.assertEqual(report["evidence"]["incompleteReasons"], ["no_attributed_tool_spans"])

    def test_missing_server_is_incomplete_but_keeps_known_violation(self):
        self.spans[0]["attributes"] = [a for a in self.spans[0]["attributes"] if a["key"] != SERVER]
        status, report = self.run_audit()
        self.assertEqual(status, 2)
        self.assertEqual(report["evidence"]["unattributedToolSpans"], 1)
        self.assertEqual(report["observedWithoutApproval"][0]["server"], "tickets")

    def test_missing_catalog_entry_and_case_sensitive_identity(self):
        for attr in self.spans[0]["attributes"]:
            if attr["key"] == TOOL:
                attr["value"]["stringValue"] = "Read"
        status, report = self.run_audit()
        self.assertEqual(status, 2)
        self.assertEqual(report["observedNotInCatalog"], [{"server": "documents", "tool": "Read", "spans": 1}])

    def test_same_span_deduplicated_only_on_otlp_ids(self):
        duplicate = deepcopy(self.spans[0])
        duplicate["traceId"] = duplicate["traceId"].upper()
        self.spans.append(duplicate)
        self.assertEqual(self.run_audit()[1]["evidence"]["uniqueToolSpans"], 2)
        duplicate["attributes"][-1]["value"]["stringValue"] = "tickets"
        with self.assertRaisesRegex(InputError, "conflicting duplicate"):
            self.run_audit()

    def test_multiple_resource_and_scope_groups_are_combined(self):
        second = deepcopy(self.spans[0])
        second["traceId"] = "3" * 32
        second["spanId"] = "4" * 16
        self.trace["resourceSpans"].append({"scopeSpans": [{"spans": [second]}]})
        status, report = self.run_audit()
        self.assertEqual(status, 1)
        self.assertEqual(report["evidence"]["inputSpans"], 3)
        self.assertEqual(
            report["observedTools"],
            [
                {"server": "documents", "tool": "read", "spans": 2},
                {"server": "tickets", "tool": "read", "spans": 1},
            ],
        )

    def test_span_limit_is_aggregate_across_trace_files(self):
        first_count = MAX_SPANS // 2
        first = {"resourceSpans": [{"scopeSpans": [{"spans": [{}] * first_count}]}]}
        second = {
            "resourceSpans": [{"scopeSpans": [{"spans": [{}] * (MAX_SPANS - first_count + 1)}]}]
        }
        with self.assertRaisesRegex(InputError, f"exceed {MAX_SPANS} spans"):
            observe_traces((first, second))

    def test_span_limit_precedes_validation_of_over_limit_content(self):
        at_limit = {
            "resourceSpans": [{"scopeSpans": [{"spans": [{}] * MAX_SPANS}]}]
        }
        malformed_overflow = {
            "resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": "invalid"}]}]}]
        }
        with self.assertRaisesRegex(InputError, f"exceed {MAX_SPANS} spans"):
            observe_traces((at_limit, malformed_overflow))

    def test_bad_attribution_is_not_silently_ignored(self):
        self.spans[0]["attributes"].append(deepcopy(self.spans[0]["attributes"][0]))
        with self.assertRaisesRegex(InputError, "duplicate audit span attribute"):
            self.run_audit()

    def test_partial_catalog_is_rejected(self):
        self.catalog["documents"]["result"]["nextCursor"] = "page-2"
        with self.assertRaisesRegex(InputError, "complete and unpaginated"):
            self.run_audit()

    def test_catalog_requires_versioned_complete_shape(self):
        result = self.catalog["documents"]["result"]
        for key in ("resultType", "ttlMs", "cacheScope"):
            with self.subTest(key=key):
                saved = result.pop(key)
                with self.assertRaises(InputError):
                    self.run_audit()
                result[key] = saved
        result["tools"][0]["inputSchema"]["type"] = "array"
        with self.assertRaisesRegex(InputError, "root type"):
            self.run_audit()

    def test_duplicate_json_keys_and_invalid_utf8_are_rejected(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "invalid.json"
            for contents in (b'{"x":1,"x":2}', b'{"x":NaN}', b'"\xff"'):
                with self.subTest(contents=contents):
                    file.write_bytes(contents)
                    with self.assertRaises(InputError):
                        load(file, "test")

    def test_policy_rejects_unknown_fields_and_duplicate_grants(self):
        policy = deepcopy(self.policy)
        self.policy["Scope"] = self.policy["scope"]
        with self.assertRaises(InputError):
            self.run_audit()
        self.policy = policy
        self.policy["allow"].append(deepcopy(policy["allow"][0]))
        with self.assertRaisesRegex(InputError, "duplicate policy tool"):
            self.run_audit()

    def test_evidence_floor_excludes_overlapping_exports_and_background_spans(self):
        self.spans.append({})
        status, report = audit_traces(self.catalog, (self.trace, self.trace), self.policy,
                                      min_tool_spans=3)
        self.assertEqual(status, 2)
        self.assertEqual(report["evidence"]["inputSpans"], 6)
        self.assertEqual(report["evidence"]["attributedToolSpans"], 2)
        self.assertEqual(report["evidence"]["minToolSpans"], 3)
        self.assertEqual(report["evidence"]["incompleteReasons"],
                         ["insufficient_attributed_tool_spans"])
        self.assertEqual(report["observedWithoutApproval"], self.run_audit()[1]["observedWithoutApproval"])
        self.assertEqual(audit(self.catalog, self.trace, self.policy, min_tool_spans=2)[0], 1)

    def test_invalid_floor_does_not_consume_traces(self):
        for count in (0, True, 1.5, MAX_SPANS + 1):
            traces = iter([self.trace])
            with self.assertRaisesRegex(InputError, "minimum tool spans"):
                audit_traces(self.catalog, traces, self.policy, min_tool_spans=count)
            self.assertIs(next(traces), self.trace)

    def test_cli_sample_floor(self):
        cmd = [sys.executable, str(ROOT / "toolscope_audit.py"),
               "--catalog", str(ROOT / "examples/catalog.json"),
               "--trace", str(ROOT / "examples/trace.json"),
               "--policy", str(ROOT / "examples/policy.json"), "--min-tool-spans", "3"]
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["evidence"]["attributedToolSpans"], 2)

    def test_expected_scope_binds_the_policy_before_trace_processing(self):
        self.assertEqual(
            audit_traces(self.catalog, (self.trace,), self.policy, self.policy["scope"]),
            self.run_audit(),
        )
        unread = iter([{"resourceSpans": "must not be consumed"}])
        with self.assertRaisesRegex(InputError, "policy scope does not match --expect-scope"):
            audit_traces(self.catalog, unread, self.policy, "release-review")
        self.assertEqual(next(unread), {"resourceSpans": "must not be consumed"})
        with self.assertRaisesRegex(InputError, "invalid expected policy scope"):
            audit_traces(self.catalog, (), self.policy, f" {self.policy['scope']}")

    def test_tool_payloads_excluded_and_output_independent_of_order(self):
        before = self.run_audit()
        self.spans[0]["attributes"].append({"key": "gen_ai.tool.call.arguments",
                                            "value": {"stringValue": "private-value"}})
        self.spans.reverse()
        after = self.run_audit()
        self.assertEqual(before, after)
        self.assertNotIn("private-value", json.dumps(after))

    def test_overlapping_exports_count_once_and_conflicts_fail_closed(self):
        cmd = [sys.executable, str(ROOT / "toolscope_audit.py"),
               "--catalog", str(ROOT / "examples/catalog.json"),
               "--policy", str(ROOT / "examples/policy.json"),
               "--trace", str(ROOT / "examples/trace.json")]
        with TemporaryDirectory() as directory:
            second = Path(directory) / "later.json"
            cmd.extend(["--trace", str(second)])
            self.spans.pop()
            extra = deepcopy(self.spans[0])
            extra["spanId"] = "3" * 16
            self.spans.append(extra)
            second.write_text(json.dumps(self.trace), encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["evidence"]["inputSpans"], 4)
            self.assertEqual(report["evidence"]["uniqueToolSpans"], 3)
            self.assertEqual(report["observedTools"][0]["spans"], 2)

            self.spans[0]["attributes"][-1]["value"]["stringValue"] = "tickets"
            second.write_text(json.dumps(self.trace), encoding="utf-8")
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            self.assertIn(b"conflicting duplicate", result.stderr)

    def test_checked_in_rotation_example_deduplicates_and_keeps_new_evidence(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "toolscope_audit.py"),
             "--catalog", str(ROOT / "examples/catalog.json"),
             "--policy", str(ROOT / "examples/policy.json"),
             "--expect-scope", "support-triage-demo",
             "--trace", str(ROOT / "examples/trace.json"),
             "--trace", str(ROOT / "examples/trace-continued.json")],
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["evidence"], {
            "inputSpans": 4,
            "uniqueToolSpans": 3,
            "unattributedToolSpans": 0,
            "incompleteReasons": [],
        })
        self.assertEqual(report["observedTools"], [
            {"server": "documents", "tool": "read", "spans": 2},
            {"server": "tickets", "tool": "read", "spans": 1},
        ])

    def test_repeating_the_same_trace_file_is_rejected(self):
        trace = str(ROOT / "examples/trace.json")
        result = subprocess.run(
            [sys.executable, str(ROOT / "toolscope_audit.py"),
             "--catalog", str(ROOT / "examples/catalog.json"),
             "--policy", str(ROOT / "examples/policy.json"),
             "--trace", trace, "--trace", trace],
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse(result.stdout)
        self.assertEqual(
            result.stderr.rstrip(b"\r\n"),
            b"toolscope-audit: trace: duplicate trace file",
        )

    def test_hardlinks_and_independent_exports_with_identical_bytes(self):
        with TemporaryDirectory() as directory:
            first = Path(directory) / "first.json"
            second = Path(directory) / "second.json"
            alias = Path(directory) / "alias.json"
            first.write_text(json.dumps(self.trace), encoding="utf-8")
            second.write_bytes(first.read_bytes())
            alias.hardlink_to(first)
            self.assertEqual(list(load_trace_files([first, second])), [self.trace, self.trace])
            with self.assertRaisesRegex(InputError, "trace: duplicate trace file"):
                list(load_trace_files([first, alias]))

    def test_byte_limit_includes_the_exact_file_size(self):
        with TemporaryDirectory() as directory, patch("toolscope_audit.LIMIT", 2):
            path = Path(directory) / "trace.json"
            path.write_bytes(b"{}")
            self.assertEqual(load(path, "trace"), {})
            path.write_bytes(b"{} ")
            with self.assertRaisesRegex(InputError, "file exceeds"):
                load(path, "trace")

    def test_rotated_trace_cannot_produce_a_partial_report(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "current.json"
            path.write_text("{}", encoding="utf-8")
            original = path.stat()
            path.write_text('{"resourceSpans":[]}', encoding="utf-8")
            with patch.object(Path, "stat", side_effect=[path.stat(), original]):
                with self.assertRaisesRegex(InputError, "trace: file changed during reading"):
                    load(path, "trace")

    def test_cli_status_and_channels(self):
        cmd = [sys.executable, str(ROOT / "toolscope_audit.py")]
        for kind in ("catalog", "trace", "policy"):
            cmd.extend((f"--{kind}", str(ROOT / "examples" / f"{kind}.json")))
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(result.stderr)
        self.assertEqual(json.loads(result.stdout), self.run_audit()[1])
        cmd[-1] += ".absent"
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(result.stdout)
        self.assertIn(b"policy:", result.stderr)
        self.assertNotIn(b".absent", result.stderr)

    def test_cli_expected_scope_matches_exactly(self):
        base = [sys.executable, str(ROOT / "toolscope_audit.py"),
                "--catalog", str(ROOT / "examples/catalog.json"),
                "--trace", str(ROOT / "examples/trace.json"),
                "--policy", str(ROOT / "examples/policy.json"),
                "--expect-scope"]
        matched = subprocess.run(base + [self.policy["scope"]], capture_output=True, timeout=10)
        self.assertEqual(matched.returncode, 1, matched.stderr)
        self.assertEqual(json.loads(matched.stdout)["scope"], self.policy["scope"])

        mismatched = subprocess.run(base + ["release-review"], capture_output=True, timeout=10)
        self.assertEqual(mismatched.returncode, 2)
        self.assertFalse(mismatched.stdout)
        self.assertEqual(
            mismatched.stderr.rstrip(b"\r\n"),
            b"toolscope-audit: policy scope does not match --expect-scope",
        )
