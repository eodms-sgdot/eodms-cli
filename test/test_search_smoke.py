import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from click.testing import CliRunner
from requests import Request

import search_smoke


class SearchSmokeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.default_output = os.path.join(self.directory, "summary.log")
        self.default_patch = patch.object(search_smoke, "DEFAULT_SUMMARY_PATH", self.default_output)
        self.default_patch.start()
        self.addCleanup(self.default_patch.stop)
        self.check_temporal_extent = search_smoke.check_temporal_extent
        temporal = patch.object(search_smoke, "check_temporal_extent")
        self.mock_temporal = temporal.start()
        self.addCleanup(temporal.stop)

    def test_terminal_status_colors_and_plain_summary(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        output = Terminal()
        report = search_smoke.Report()
        with patch.dict(os.environ, {"NO_COLOR": ""}), contextlib.redirect_stdout(output):
            report.add("PASS", "passed")
            report.add("FAIL", "failed")
            report.add("WARN", "warning")
            report.add("SKIP", "skipped")
            report.finish(self.default_output)
        text = output.getvalue()
        for color, status in (("32", "PASS"), ("31", "FAIL"), ("35", "WARN"), ("33", "SKIP")):
            self.assertIn(f"\x1b[{color}m{status}\x1b[0m", text)
            self.assertIn(f"\x1b[{color}m{status}=1\x1b[0m", text)
        with open(self.default_output, encoding="utf-8") as stream:
            summary = stream.read()
        self.assertIn("FAIL failed", summary)
        self.assertIn("WARN warning", summary)
        self.assertIn("SKIP skipped", summary)
        self.assertNotIn("\x1b[", summary)

    def test_status_colors_disabled_for_redirects_and_no_color(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        for output, no_color in ((io.StringIO(), ""), (Terminal(), "1")):
            with self.subTest(no_color=no_color), \
                 patch.dict(os.environ, {"NO_COLOR": no_color}), \
                 contextlib.redirect_stdout(output):
                search_smoke.Report().add("FAIL", "failed")
            self.assertEqual(output.getvalue(), "FAIL failed\n")

    def test_summary_groups_all_results_by_status(self):
        report = search_smoke.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            report.add("WARN", "warning", "unexpected result\nURL: https://example.test/search")
            report.add("PASS", "first pass")
            report.add("SKIP", "skipped")
            report.add("FAIL", "failed", "HTTP 400\nURL: https://example.test/failure")
            report.add("PASS", "second pass")
            report.finish(self.default_output)
        with open(self.default_output, encoding="utf-8") as stream:
            summary = stream.read()
        self.assertEqual(summary, (
            "Summary: PASS=2, FAIL=1, WARN=1, SKIP=1\n"
            "\nPASS first pass\nPASS second pass\n"
            "\nFAIL failed: HTTP 400\nURL: https://example.test/failure\n"
            "\nSKIP skipped\n"
            "\nWARN warning: unexpected result\nURL: https://example.test/search\n"
        ))

    def test_only_http_4xx_and_5xx_problems_fail(self):
        report = search_smoke.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            for code in (400, 404, 408, 429, 500, 503, 599):
                search_smoke.report_problem(
                    report, str(code), search_smoke.SearchFailure("error", status_code=code)
                )
            for code in (None, 200, 302, 399, 600):
                search_smoke.report_problem(
                    report, str(code), search_smoke.SearchFailure("error", status_code=code)
                )
            search_smoke.report_problem(report, "misleading text", ValueError("HTTP 400"))
            self.assertEqual(report.finish(self.default_output), 1)
        self.assertEqual(report.counts, {"PASS": 0, "FAIL": 7, "WARN": 6, "SKIP": 0})

        warnings = search_smoke.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            search_smoke.report_problem(warnings, "semantic mismatch", ValueError("no items"))
            self.assertEqual(warnings.finish(self.default_output), 0)
        with open(self.default_output, encoding="utf-8") as stream:
            self.assertIn("WARN semantic mismatch: no items", stream.read())

    def test_request_capture_records_http_status_and_clears_stale_status(self):
        api = unittest.mock.Mock()
        session = api.client._stac_io.session
        request = Request("GET", "https://example.test/search").prepare()
        session.send.return_value = unittest.mock.Mock(status_code=503)
        with self.assertRaises(search_smoke.SearchFailure) as error:
            with search_smoke.RequestCapture(api):
                session.send(request)
                raise RuntimeError("service error")
        self.assertEqual(search_smoke.http_error_status(error.exception), 503)

        session.send.side_effect = [unittest.mock.Mock(status_code=503), TimeoutError("offline")]
        with self.assertRaises(search_smoke.SearchFailure) as error:
            with search_smoke.RequestCapture(api):
                session.send(request)
                session.send(request)
        self.assertIsNone(search_smoke.http_error_status(error.exception))

    def test_type_specific_expressions(self):
        strings = search_smoke.expressions("eo:name", {"type": "string"}, "O'Brien")
        self.assertEqual([case[0] for case in strings], [
            "=", "<>", "<", "<=", ">", ">=", "IN", "NOT", "AND", "OR",
            "LIKE", "IS NULL", "IS NOT NULL",
        ])
        self.assertEqual(strings[0][1], '"eo:name" = \'O\'\'Brien\'')
        self.assertEqual(
            [case[0] for case in search_smoke.expressions("flag", {"type": "boolean"}, True)],
            ["=", "<>", "IN", "NOT", "AND", "OR", "IS NULL", "IS NOT NULL"],
        )
        self.assertIn("TIMESTAMP(", search_smoke.expressions(
            "datetime", {"type": "string", "format": "date-time"}, "2020-01-01T12:00:00Z"
        )[0][1])
        self.assertEqual(
            len(search_smoke.expressions("geometry", {"type": "geometry-any"}, {
                "type": "Point", "coordinates": [1, 2],
            })),
            10,
        )
        arrays = search_smoke.expressions("tags", {"type": "array"}, ["a", "b"])
        self.assertEqual(len(arrays), 6)
        self.assertEqual(arrays[0][1], 'A_EQUALS("tags", (\'a\', \'b\'))')

    def test_enum_expressions_use_only_allowed_values(self):
        cases = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "resolution", {"type": "integer", "enum": [1, 3, 5]}, 3
        ))
        self.assertEqual(cases["<>"], '"resolution" <> 1')
        self.assertEqual(cases["<"], '"resolution" < 5')
        self.assertEqual(cases[">"], '"resolution" > 1')
        self.assertEqual(cases["BETWEEN"], '"resolution" BETWEEN 3 AND 3')

        single = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "mode", {"type": "string", "enum": ["SLC"]}, "SLC"
        ))
        self.assertIsNone(single["<>"])
        self.assertIsNone(single["<"])
        self.assertIsNone(single[">"])
        self.assertEqual(single["LIKE"], '"mode" LIKE \'SLC\'')
        self.assertNotIn("BETWEEN", single)

        boolean = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "enabled", {"type": "boolean", "enum": [True]}, True
        ))
        self.assertIsNone(boolean["<>"])
        dates = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "time", {"type": "string", "format": "date-time",
                     "enum": ["2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z"]},
            "2020-01-01T00:00:00Z",
        ))
        self.assertEqual(dates["<"], '"time" < TIMESTAMP(\'2020-01-02T00:00:00Z\')')
        self.assertIsNone(dates[">"])
        self.assertNotIn("BETWEEN", dates)
        with self.assertRaisesRegex(ValueError, "advertised enum"):
            search_smoke.expressions("mode", {"type": "string", "enum": ["SLC"]}, "GRD")
        with self.assertRaisesRegex(ValueError, "advertised enum"):
            search_smoke.expressions("enabled", {"type": "boolean", "enum": [1]}, True)

    def test_between_is_only_generated_for_numeric_queryables(self):
        for kind, value in (("integer", 3), ("number", 3.5)):
            with self.subTest(kind=kind):
                cases = dict((op, expression) for op, expression, _ in search_smoke.expressions(
                    "field", {"type": kind}, value
                ))
                self.assertEqual(cases["BETWEEN"], f'"field" BETWEEN {value - 1} AND {value + 1}')
                self.assertIn("IN", cases)
                self.assertNotIn("LIKE", cases)
        for fmt, value in (("date", "2020-01-01"), ("date-time", "2020-01-01T00:00:00Z")):
            with self.subTest(fmt=fmt):
                operators = [op for op, _, _ in search_smoke.expressions(
                    "field", {"type": "string", "format": fmt}, value
                )]
                self.assertNotIn("BETWEEN", operators)
                self.assertNotIn("LIKE", operators)
                self.assertIn("IN", operators)
                self.assertIn(">=", operators)

    def test_string_without_enum_uses_only_observed_values(self):
        cases = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "beam_mode", {"type": "string"}, "Standard",
            alternatives=["Standard", "Fine", "Wide"],
        ))
        self.assertEqual(cases["<>"], '"beam_mode" <> \'Fine\'')
        self.assertEqual(cases["<"], '"beam_mode" < \'Wide\'')
        self.assertEqual(cases[">"], '"beam_mode" > \'Fine\'')
        self.assertNotIn("BETWEEN", cases)
        self.assertTrue(all("Standardz" not in expression and "'Standar'" not in expression
                            for expression in cases.values() if expression is not None))

        single = dict((op, expression) for op, expression, _ in search_smoke.expressions(
            "beam_mode", {"type": "string"}, "Standard"
        ))
        self.assertIsNone(single["<>"])
        self.assertIsNone(single["<"])
        self.assertIsNone(single[">"])

    def test_string_search_uses_values_from_other_samples(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.return_value = {"properties": {
            "beam_mode": {"type": "string"},
            "resolution": {"type": "number"},
            "datetime": {"type": "string", "format": "date-time"},
        }}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        api.client.search.return_value.items_as_dicts.return_value = iter([
            {"id": "one", "properties": {
                "datetime": "2020-01-01T00:00:00Z", "beam_mode": "Standard", "resolution": 10,
            }},
            {"id": "two", "properties": {"datetime": "2020-01-01T00:00:00Z", "beam_mode": "Fine"}},
        ])
        filters = []

        def fake_search(runner, api, args, output):
            if "-f" in args:
                filters.append(args[args.index("-f") + 1])
            return [{"id": "one"}], None

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", side_effect=fake_search), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main([])
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn('"beam_mode" <> \'Fine\'', filters)
        for operator in ("<", "<=", ">", ">="):
            self.assertFalse(any(f'"beam_mode" {operator} ' in expression for expression in filters))
            self.assertIn(f"SKIP collection / beam_mode / {operator}: "
                          "ordering comparisons not tested for text strings", output.getvalue())
            self.assertTrue(any(f'"resolution" {operator} ' in expression for expression in filters))
            self.assertTrue(any(f'"datetime" {operator} ' in expression for expression in filters))

    def test_array_enum_samples_respect_advertised_values(self):
        schema = {"type": "array", "enum": ["HH", "HH HV"]}
        self.assertEqual(
            search_smoke.expressions("polarizations", schema, ["HH", "HV"])[0][1],
            'A_EQUALS("polarizations", (\'HH\', \'HV\'))',
        )
        with self.assertRaisesRegex(ValueError, "advertised enum"):
            search_smoke.expressions("polarizations", schema, ["VV"])
        with self.assertRaisesRegex(ValueError, "advertised enum"):
            search_smoke.expressions(
                "polarizations", {"type": "array", "items": {"enum": ["HH"]}}, ["HV"]
            )

    def test_known_cases_are_skipped_at_their_configured_scope(self):
        collections = []
        for name in ("Radarsat2RawProducts", "other"):
            collection = unittest.mock.Mock()
            collection.id = name
            collection.get_queryables.return_value = {"properties": {
                "sar:polarizations": {"type": "array", "enum": ["HH"]},
                "geometry": {"type": "geometry-any"},
                "end_datetime": {"type": "string", "format": "date-time"},
                "datetime": {"type": "string", "format": "date-time"},
            }}
            collections.append(collection)
        sample = {"id": "sample", "geometry": {"type": "Point", "coordinates": [0, 0]}, "properties": {
            "datetime": "2020-01-01T00:00:00Z", "sar:polarizations": ["HH"],
            "end_datetime": "2020-01-01T01:00:00Z",
        }}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = collections
        api.client.search.side_effect = lambda **kwargs: unittest.mock.Mock(
            items_as_dicts=unittest.mock.Mock(return_value=iter([sample]))
        )
        filters = []

        def fake_search(runner, api, args, output):
            if "-f" in args:
                filters.append((args[args.index("-c") + 1], args[args.index("-f") + 1]))
            return [sample], None

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", side_effect=fake_search), \
             contextlib.redirect_stdout(output):
            self.assertEqual(search_smoke.main([]), 0)
        self.assertEqual(self.mock_temporal.call_count, 2)
        self.assertIn("SKIP Radarsat2RawProducts / sar:polarizations / A_EQUALS: known unsupported",
                      output.getvalue())
        self.assertIn("SKIP other / sar:polarizations / A_EQUALS: known unsupported",
                      output.getvalue())
        self.assertIn("SKIP Radarsat2RawProducts / sar:polarizations / A_CONTAINS: known unsupported",
                      output.getvalue())
        self.assertIn("SKIP other / sar:polarizations / A_CONTAINS: known unsupported",
                      output.getvalue())
        self.assertIn("SKIP Radarsat2RawProducts / sar:polarizations / A_OVERLAPS: known unsupported",
                      output.getvalue())
        self.assertIn("SKIP other / sar:polarizations / A_OVERLAPS: known unsupported",
                      output.getvalue())
        for name in ("Radarsat2RawProducts", "other"):
            for operator in ("IS NULL", "IS NOT NULL"):
                self.assertIn(f"SKIP {name} / geometry / {operator}: geometry null checks disabled",
                              output.getvalue())
        self.assertFalse(any(name == "Radarsat2RawProducts" and "A_EQUALS" in expr
                             for name, expr in filters))
        self.assertFalse(any(name == "Radarsat2RawProducts" and "A_CONTAINS" in expr
                             for name, expr in filters))
        self.assertFalse(any("A_EQUALS" in expr for _, expr in filters))
        self.assertTrue(any("A_CONTAINEDBY" in expr for _, expr in filters))
        self.assertFalse(any("A_CONTAINS" in expr for _, expr in filters))
        self.assertFalse(any("A_OVERLAPS" in expr for _, expr in filters))
        self.assertFalse(any('"geometry" IS NULL' in expr or '"geometry" IS NOT NULL' in expr
                             for _, expr in filters))
        self.assertTrue(any("S_INTERSECTS" in expr for _, expr in filters))
        self.assertTrue(any('"datetime" IS NOT NULL' in expr for _, expr in filters))
        for name in ("Radarsat2RawProducts", "other"):
            self.assertIn(f"SKIP {name} / end_datetime: known skipped queryable", output.getvalue())
        self.assertFalse(any('"end_datetime"' in expr for _, expr in filters))
        self.assertTrue(any('"datetime"' in expr for _, expr in filters))
        with open(self.default_output, encoding="utf-8") as stream:
            summary = stream.read()
        self.assertIn("A_EQUALS: known unsupported", summary)
        self.assertIn("Radarsat2RawProducts / geometry / IS NULL: geometry null checks disabled", summary)

    def test_queryables_are_skipped_without_samples(self):
        collection = unittest.mock.Mock()
        collection.id = "empty"
        collection.get_queryables.return_value = {"properties": {
            "end_datetime": {"type": "string", "format": "date-time"},
            "datetime": {"type": "string", "format": "date-time"},
        }}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        api.client.search.return_value.items_as_dicts.return_value = iter([])
        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", return_value=([], None)), \
             contextlib.redirect_stdout(output):
            self.assertEqual(search_smoke.main([]), 0)
        self.assertIn("SKIP empty / end_datetime: known skipped queryable", output.getvalue())
        self.assertIn("SKIP empty / datetime: no sample item", output.getvalue())

    def test_temporal_extent_queries_strict_boundaries(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.extent.temporal.intervals = [[
            datetime(2020, 1, 1, tzinfo=timezone.utc),
            datetime(2020, 1, 10, tzinfo=timezone.utc),
        ]]
        sample = {"id": "sample", "properties": {
            "datetime": "2020-01-05T00:00:00Z", "end_datetime": "2020-01-05T01:00:00Z",
        }}
        api = unittest.mock.Mock()
        intervals = []

        def search(**kwargs):
            self.assertEqual(kwargs["method"], "GET")
            self.assertEqual(kwargs["collections"], ["collection"])
            self.assertEqual(kwargs["limit"], 1)
            self.assertEqual(kwargs["max_items"], 1)
            self.assertNotIn("filter", kwargs)
            interval = kwargs["datetime"]
            intervals.append(interval)
            return unittest.mock.Mock(items_as_dicts=unittest.mock.Mock(return_value=iter([])))

        api.client.search.side_effect = search
        report = search_smoke.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            self.check_temporal_extent(api, collection, [sample], report)
        self.assertEqual(report.counts, {"PASS": 3, "FAIL": 0, "WARN": 0, "SKIP": 0})
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0], "../2019-12-31T23:59:59.999999Z")
        self.assertEqual(intervals[1], "2020-01-10T00:00:00.000001Z/..")

    def test_temporal_extent_flags_bad_bounds_and_missing_endpoints(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        api = unittest.mock.Mock()
        api.client.search.side_effect = lambda **kwargs: unittest.mock.Mock(
            items_as_dicts=unittest.mock.Mock(return_value=iter([]))
        )
        collection.extent.temporal.intervals = [[None, "invalid"]]
        report = search_smoke.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            self.check_temporal_extent(api, collection, [], report)
        self.assertEqual(report.counts, {"PASS": 0, "FAIL": 0, "WARN": 2, "SKIP": 1})
        self.assertTrue(any("endpoint is open" in detail for detail in report.details))
        self.assertTrue(any("invalid ISO timestamp: 'invalid'" in detail for detail in report.details))
        api.client.search.assert_not_called()

    def test_malformed_sample_timestamps_fail_without_demoting_other_warnings(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.extent.temporal.intervals = [["2020-01-01T00:00:00Z", "2020-01-10T00:00:00Z"]]
        samples = [
            {"id": "bad-start", "properties": {"datetime": "2020-01-05T00:00:00+00:00Z"}},
            {"id": "bad-end", "properties": {
                "datetime": "2020-01-05T00:00:00Z", "end_datetime": "not-a-date",
            }},
            {"id": "reversed", "properties": {
                "start_datetime": "2020-01-06T00:00:00Z", "end_datetime": "2020-01-05T00:00:00Z",
            }},
        ]
        api = unittest.mock.Mock()
        api.client.search.return_value.items_as_dicts.return_value = iter([])
        report = search_smoke.Report()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.check_temporal_extent(api, collection, samples, report, sample_url="https://example.test/sample")
            self.assertEqual(report.finish(self.default_output), 1)
        self.assertIn("FAIL collection / temporal extent / samples", output.getvalue())
        self.assertIn("bad-start: invalid ISO timestamp: '2020-01-05T00:00:00+00:00Z'",
                      output.getvalue())
        self.assertIn("bad-end: invalid ISO timestamp: 'not-a-date'", output.getvalue())
        self.assertIn("WARN collection / temporal extent / samples: reversed: item start is after its end",
                      output.getvalue())
        with open(self.default_output, encoding="utf-8") as stream:
            summary = stream.read()
        self.assertIn("FAIL collection / temporal extent / samples", summary)
        self.assertIn("URL: https://example.test/sample", summary)

    def test_temporal_extent_reports_items_outside_both_boundaries(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.extent.temporal.intervals = [["2020-01-01T00:00:00Z", "2020-01-10T00:00:00Z"]]
        api = unittest.mock.Mock()
        report = search_smoke.Report()
        with patch("search_smoke.temporal_probe", side_effect=[
                ({"id": "before"}, "https://example.test/before"),
                ({"id": "after"}, "https://example.test/after"),
        ]) as probe, contextlib.redirect_stdout(io.StringIO()):
            try:
                raise search_smoke.SearchFailure("unrelated", status_code=408)
            except search_smoke.SearchFailure:
                self.check_temporal_extent(api, collection, [], report)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(report.counts, {"PASS": 0, "FAIL": 2, "WARN": 0, "SKIP": 1})
        self.assertTrue(any("FAIL collection / temporal extent / start: item before exists before" in detail
                            and "URL: https://example.test/before" in detail
                            for detail in report.details))
        self.assertTrue(any("FAIL collection / temporal extent / end: item after exists after" in detail
                            and "URL: https://example.test/after" in detail
                            for detail in report.details))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(report.finish(self.default_output), 1)

    def test_temporal_extent_reports_http_failure_and_checks_other_boundary(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.extent.temporal.intervals = [["2020-01-01T00:00:00Z", "2048-01-01T00:00:00Z"]]
        report = search_smoke.Report()
        with patch("search_smoke.temporal_probe", side_effect=[
                search_smoke.SearchFailure("timeout", "https://example.test/start", 408),
                (None, "https://example.test/end"),
        ]) as probe, contextlib.redirect_stdout(io.StringIO()):
            self.check_temporal_extent(unittest.mock.Mock(), collection, [], report)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(report.counts, {"PASS": 1, "FAIL": 1, "WARN": 0, "SKIP": 1})
        self.assertTrue(any("HTTP 408" in detail and "URL: https://example.test/start" in detail
                            for detail in report.details))

    def test_enum_run_skips_invalid_sample_and_unavailable_alternatives(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.return_value = {"properties": {
            "mode": {"type": "string", "enum": ["SLC"]},
        }}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        api.client.search.return_value.items_as_dicts.return_value = iter([
            {"id": "bad", "properties": {"datetime": "2020-01-01T00:00:00Z", "mode": "GRD"}},
            {"id": "good", "properties": {"datetime": "2020-01-01T00:00:00Z", "mode": "SLC"}},
        ])
        filters = []

        def fake_search(runner, api, args, output):
            if "-f" in args:
                filters.append(args[args.index("-f") + 1])
            return [{"id": "good"}], None

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", side_effect=fake_search), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main([])
        self.assertEqual(code, 0, output.getvalue())
        self.assertTrue(filters)
        self.assertTrue(all("GRD" not in expression and "SLCz" not in expression for expression in filters))
        self.assertIn("SKIP collection / mode / <>", output.getvalue())
        for operator in ("<", "<=", ">", ">="):
            self.assertIn(f"SKIP collection / mode / {operator}: "
                          "ordering comparisons not tested for text strings", output.getvalue())
            self.assertFalse(any(f'"mode" {operator} ' in expression for expression in filters))

    def test_live_runner_reports_failures_skips_and_pagination(self):
        sample = {
            "type": "Feature", "id": "one",
            "properties": {"datetime": "2020-01-01T12:00:00Z", "name": "sample"},
            "geometry": None,
        }

        class FakeIO:
            def __init__(self):
                self.session = unittest.mock.Mock()

            def get_pages(self, *args, **kwargs):
                yield {"features": [sample]}
                yield {"features": [dict(sample, id="two")]}

        class FakeItems:
            def __init__(self, items):
                self.items = items

            def items_as_dicts(self):
                return iter(self.items)

        class FakeCollection:
            id = "collection"

            def get_queryables(self):
                return {"properties": {"name": {"type": "string"}, "missing": {"type": "number"}}}

        class FakeApi:
            def __init__(self):
                self.client = self
                self._stac_io = FakeIO()

            def get_collections(self):
                return [FakeCollection()]

            def compose_filter(self, filter_text, geometry_wkt):
                return filter_text

            def search(self, **kwargs):
                if kwargs.get("limit") is not None:
                    request = Request(
                        "GET", "https://example.test/search",
                        params={"collections": kwargs["collections"][0], "limit": kwargs["limit"],
                                "api_key": "test-secret"},
                    ).prepare()
                    self._stac_io.session.send(request)
                    return FakeItems([sample])
                request = Request(
                    "GET", "https://example.test/search",
                    params={"filter": kwargs.get("filter"), "api_key": "test-secret"},
                ).prepare()
                self._stac_io.session.send(request)
                if kwargs.get("filter") and " LIKE " in kwargs["filter"]:
                    return FakeItems([])
                items = []
                for page in self._stac_io.get_pages():
                    items.extend(page["features"])
                return FakeItems(items[:kwargs["max_items"]])

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=FakeApi()), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main(["--pagination-limit", "2"])
        text = output.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("WARN collection / name / LIKE", text)
        self.assertIn("SKIP collection / missing", text)
        self.assertIn("PASS pagination: 2 pages, 2 items", text)
        self.assertIn("SKIP multi-collection", text)
        self.assertEqual(self.mock_temporal.call_args.kwargs["sample_url"],
                         "https://example.test/search?collections=collection&limit=20&api_key=%5BREDACTED%5D")
        with open(self.default_output, encoding="utf-8") as stream:
            summary = stream.read()
        self.assertIn("Summary: PASS=", summary)
        self.assertIn("WARN collection / name / LIKE", summary)
        self.assertIn("SKIP collection / missing", summary)
        self.assertIn("PASS pagination", summary)
        self.assertIn("URL: https://example.test/search?filter=", summary)
        self.assertIn("api_key=%5BREDACTED%5D", summary)
        self.assertNotIn("test-secret", summary)
        self.assertIn("URL: https://example.test/search?filter=", text)

    def test_http_failure_in_search_causes_nonzero_exit(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.return_value = {"properties": {"name": {"type": "string"}}}
        sample = {"id": "sample", "properties": {
            "datetime": "2020-01-01T00:00:00Z", "name": "sample",
        }}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        api.client.search.return_value.items_as_dicts.return_value = iter([sample])

        def fake_search(runner, api, args, output):
            if "-f" in args and " LIKE " in args[args.index("-f") + 1]:
                raise search_smoke.SearchFailure("bad request", "https://example.test/search", 400)
            return [sample], "https://example.test/search"

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", side_effect=fake_search), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main([])
        self.assertEqual(code, 1)
        self.assertIn("FAIL collection / name / LIKE: HTTP 400", output.getvalue())
        with open(self.default_output, encoding="utf-8") as stream:
            self.assertIn("URL: https://example.test/search", stream.read())

    def test_empty_or_missing_collections_warn(self):
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = []
        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(search_smoke.main(["--output"]), 0)
        with open(self.default_output, encoding="utf-8") as stream:
            self.assertIn("WARN catalog discovery", stream.read())

    def test_default_summary_is_written_to_log(self):
        self.default_patch.stop()
        original_directory = os.getcwd()
        os.chdir(self.directory)
        self.addCleanup(os.chdir, original_directory)
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = []
        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(search_smoke.main([]), 0)
        with open("search_smoke_summary.log", encoding="utf-8") as stream:
            self.assertIn("WARN catalog discovery", stream.read())

    def test_collection_metadata_failure_still_checks_extent(self):
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.side_effect = ValueError("queryables unavailable")
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(search_smoke.main([]), 0)
        self.mock_temporal.assert_called_once()
        self.assertEqual(self.mock_temporal.call_args.args[2], [])

    def test_skip_collections_excludes_multiple_ids_and_reports_them(self):
        excluded = [unittest.mock.Mock(), unittest.mock.Mock()]
        excluded[0].id = "Radarsat-1-FRED"
        excluded[1].id = "other"
        included = unittest.mock.Mock()
        included.id = "included"
        included.get_queryables.return_value = {"properties": {"flag": {"type": "boolean"}}}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = excluded + [included]
        api.client.search.return_value.items_as_dicts.return_value = iter([
            {"id": "sample", "properties": {"datetime": "2020-01-01T00:00:00Z", "flag": True}},
        ])
        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", return_value=([{"id": "sample"}], None)), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main([
                "--skip-collections", "Radarsat-1-FRED, other",
                "--skip-collections", "missing",
            ])
        self.assertEqual(code, 0, output.getvalue())
        for collection in excluded:
            collection.get_queryables.assert_not_called()
            self.assertIn(f"SKIP {collection.id}: excluded by --skip-collections", output.getvalue())
        self.assertIn("SKIP missing: excluded collection not found or not accessible", output.getvalue())
        with open(self.default_output, encoding="utf-8") as stream:
            self.assertIn("SKIP Radarsat-1-FRED: excluded by --skip-collections", stream.read())

    def test_excluding_all_collections_warns(self):
        collection = unittest.mock.Mock()
        collection.id = "only"
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(output):
            self.assertEqual(search_smoke.main(["--skip-collections", "only"]), 0)
        self.assertIn("SKIP only: excluded by --skip-collections", output.getvalue())
        self.assertIn("WARN catalog discovery: no collections available to test", output.getvalue())
        collection.get_queryables.assert_not_called()

    def test_custom_output_and_write_errors(self):
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = []
        output = os.path.join(self.directory, "custom.txt")
        stderr = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(search_smoke.main(["--output", output]), 0)
            self.assertEqual(search_smoke.main(["--output", self.directory]), 1)
            self.assertEqual(search_smoke.Report().finish(self.directory), 1)
        with open(output, encoding="utf-8") as stream:
            self.assertIn("WARN catalog discovery", stream.read())
        self.assertIn("Could not write summary", stderr.getvalue())

    def test_request_url_redacts_credentials(self):
        url = ("https://user:password@example.test/search?filter=a%2Bb&"
               "access_token=secret&api_key=another&X-Amz-Signature=signed#fragment")
        self.assertEqual(
            search_smoke.safe_request_url(url),
            "https://example.test/search?filter=a%2Bb&access_token=%5BREDACTED%5D&"
            "api_key=%5BREDACTED%5D&X-Amz-Signature=%5BREDACTED%5D",
        )

    def test_request_url_is_preserved_when_search_raises(self):
        api = unittest.mock.Mock()
        request = Request("GET", "https://example.test/search", params={"filter": "id = 'one'"}).prepare()

        def fail_search(**kwargs):
            api.client._stac_io.session.send(request)
            raise RuntimeError("search failed")

        api.client.search.side_effect = fail_search
        output = os.path.join(self.directory, "results.geojson")
        with self.assertRaises(search_smoke.SearchFailure) as error:
            search_smoke.invoke_search(CliRunner(), api, [
                "search", "--anonymous", "-c", "collection", "-d", "2020-01-01", "-l", "1",
            ], output)
        detail = search_smoke.failure_detail(error.exception)
        self.assertIn("search failed", detail)
        self.assertIn("URL: " + request.url, detail)
        self.assertIn("URL: unavailable", search_smoke.failure_detail(ValueError("failed")))

    def test_ctrl_c_during_cli_search_stops_the_run(self):
        sample = {"id": "sample", "properties": {"datetime": "2020-01-01T00:00:00Z"}}
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.return_value = {"properties": {"id": {"type": "string"}}}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        sample_search = unittest.mock.Mock()
        sample_search.items_as_dicts.return_value = iter([sample])
        api.client.search.side_effect = [sample_search, KeyboardInterrupt()]
        with open(self.default_output, "w", encoding="utf-8") as stream:
            stream.write("previous summary")

        with patch("search_smoke.make_search", return_value=api), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                search_smoke.main([])
        self.assertEqual(api.client.search.call_count, 2)
        with open(self.default_output, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "previous summary")

    def test_filters_are_restricted_to_sample_when_id_is_queryable(self):
        sample = {"id": "sample", "properties": {"datetime": "2020-01-01T00:00:00Z"}}
        collection = unittest.mock.Mock()
        collection.id = "collection"
        collection.get_queryables.return_value = {"properties": {"id": {"type": "string"}}}
        api = unittest.mock.Mock()
        api.client.get_collections.return_value = [collection]
        api.client.search.return_value.items_as_dicts.return_value = iter([sample])
        filters = []

        def fake_search(runner, api, args, output):
            if "-f" not in args:
                return [sample], None
            expression = args[args.index("-f") + 1]
            filters.append(expression)
            items = [] if expression.startswith('("id" IS NULL)') else [sample]
            return items, None

        output = io.StringIO()
        with patch("search_smoke.make_search", return_value=api), \
             patch("search_smoke.invoke_search", side_effect=fake_search), \
             contextlib.redirect_stdout(output):
            code = search_smoke.main([])
        self.assertEqual(code, 0, output.getvalue())
        self.assertTrue(filters)
        self.assertTrue(all('AND ("id" = \'sample\')' in expression for expression in filters))
        self.assertIn("IS NULL: sample excluded", output.getvalue())


if __name__ == "__main__":
    unittest.main()
