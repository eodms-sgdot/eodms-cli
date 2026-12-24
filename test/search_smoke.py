"""Opt-in live smoke test for the non-interactive search command."""

import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from unittest.mock import patch

from click import Abort, echo, style
from click.testing import CliRunner
from shapely.geometry import shape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eodms_cli import cli, make_aaa, make_search, resolve_credentials


DEFAULT_SUMMARY_PATH = "search_smoke_summary.log"
STATUS_COLORS = {"PASS": "green", "FAIL": "red", "WARN": "magenta", "SKIP": "yellow"}
SKIPPED_QUERYABLES = {"end_datetime"}
UNSUPPORTED_OPERATORS = {"A_EQUALS", "A_CONTAINS", "A_OVERLAPS"}


def quote(value):
    return "'" + value.replace("'", "''") + "'"


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def sample_day(value):
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.astimezone(timezone.utc).date().isoformat()


def enum_accepts(schema, value):
    allowed = schema.get("enum")
    if allowed is not None:
        if not isinstance(allowed, list):
            raise ValueError("invalid enum schema")
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            if value not in allowed and " ".join(value) not in allowed:
                return False
        elif not any((type(candidate) is type(value) or (
                type(candidate) in (int, float) and type(value) in (int, float)
        )) and candidate == value for candidate in allowed):
            return False
    items = schema.get("items")
    if isinstance(value, list) and isinstance(items, dict):
        return all(enum_accepts(items, item) for item in value)
    return True


def expressions(name, schema, value, alternatives=None):
    """Return (operator, CQL2 expression, sample must match) cases."""
    field = identifier(name)
    kind = schema.get("type")
    fmt = schema.get("format")
    observed_strings = None
    if not enum_accepts(schema, value):
        raise ValueError("sample is not an advertised enum value")
    allowed = schema.get("enum")
    null_cases = [("IS NULL", f"{field} IS NULL", False),
                  ("IS NOT NULL", f"{field} IS NOT NULL", True)]
    if kind == "geometry-any" or fmt == "geometry-any":
        geometry = shape(value)
        if geometry.is_empty:
            raise ValueError("empty geometry")
        operands = {
            "S_CONTAINS": geometry.representative_point().wkt,
            "S_WITHIN": geometry.envelope.buffer(0.01).wkt,
        }
        return [
            (op, f"{op}({field}, {operands.get(op, geometry.wkt)})",
             op in ("S_INTERSECTS", "S_CONTAINS", "S_WITHIN"))
            for op in ("S_INTERSECTS", "S_CONTAINS", "S_WITHIN", "S_EQUALS",
                       "S_DISJOINT", "S_TOUCHES", "S_OVERLAPS", "S_CROSSES")
        ] + null_cases
    if kind == "array":
        if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
            raise ValueError("array has no supported string sample")
        literal = "(" + ", ".join(quote(v) for v in value) + ")"
        return [(op, f"{op}({field}, {literal})", True)
                for op in ("A_EQUALS", "A_CONTAINS", "A_CONTAINEDBY", "A_OVERLAPS")] + null_cases
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError("sample is not a boolean")
        literal = "TRUE" if value else "FALSE"
        other = "FALSE" if value else "TRUE"
        unequal = f"{field} <> {other}" if enum_accepts(schema, not value) else None
        return [("=", f"{field} = {literal}", True), ("<>", unequal, True),
                ("IN", f"{field} IN ({literal})", True),
                ("NOT", f"NOT ({field} <> {literal})", True),
                ("AND", f"({field} = {literal}) AND ({field} IS NOT NULL)", True),
                ("OR", f"({field} = {literal}) OR ({field} IS NULL)", True)] + null_cases
    if kind in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("sample is not a finite number")
        literal, lower, upper = str(value), str(value - 1), str(value + 1)
        sort_key = lambda candidate: candidate
        format_literal = str
    elif kind == "string" and fmt in ("date-time", "date"):
        if not isinstance(value, str):
            raise ValueError("sample is not a date string")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        delta = timedelta(days=1) if fmt == "date" else timedelta(seconds=1)
        constructor = "DATE" if fmt == "date" else "TIMESTAMP"

        def date_literal(date):
            text = date.date().isoformat() if fmt == "date" else date.isoformat()
            return f"{constructor}({quote(text)})"

        literal, lower, upper = (date_literal(parsed), date_literal(parsed - delta),
                                 date_literal(parsed + delta))
        def sort_key(candidate):
            date = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            return date if date.tzinfo else date.replace(tzinfo=timezone.utc)

        format_literal = lambda candidate: f"{constructor}({quote(candidate)})"
    elif kind == "string":
        if not isinstance(value, str) or (not value and allowed is None):
            raise ValueError("sample is not a non-empty string")
        literal = quote(value)
        lower = upper = None
        if allowed is None:
            observed_strings = [value] + [
                candidate for candidate in (alternatives or [])
                if isinstance(candidate, str) and candidate
            ]
        sort_key = lambda candidate: candidate
        format_literal = quote
    else:
        raise ValueError(f"unsupported queryable type {kind!r}")

    unequal = upper
    between_lower, between_upper = lower, upper
    if allowed is not None or observed_strings is not None:
        choices = allowed if allowed is not None else observed_strings
        candidates = [candidate for candidate in choices
                      if (kind == "string" and isinstance(candidate, str))
                      or (kind in ("integer", "number") and type(candidate) in (int, float)
                          and math.isfinite(candidate))]
        sample_key = sort_key(value)
        ordered = []
        for candidate in candidates:
            try:
                ordered.append((candidate, sort_key(candidate)))
            except ValueError:
                continue
        below = next((candidate for candidate, key in ordered if key < sample_key), None)
        above = next((candidate for candidate, key in ordered if key > sample_key), None)
        different = next((candidate for candidate, key in ordered if key != sample_key), None)
        literal = format_literal(value)
        lower = format_literal(below) if below is not None else None
        upper = format_literal(above) if above is not None else None
        unequal = format_literal(different) if different is not None else None
        between_lower = between_upper = literal

    cases = [(op, f"{field} {op} {operand}" if operand is not None else None, True) for op, operand in (
        ("=", literal), ("<>", unequal), ("<", upper), ("<=", literal),
        (">", lower), (">=", literal),
    )]
    cases.append(("IN", f"{field} IN ({literal})", True))
    if kind in ("integer", "number"):
        cases.append(("BETWEEN", f"{field} BETWEEN {between_lower} AND {between_upper}", True))
    cases.extend([
        ("NOT", f"NOT ({field} <> {literal})", True),
        ("AND", f"({field} = {literal}) AND ({field} IS NOT NULL)", True),
        ("OR", f"({field} = {literal}) OR ({field} IS NULL)", True),
    ])
    if kind == "string" and fmt not in ("date-time", "date"):
        cases.append(("LIKE", f"{field} LIKE {quote(value)}", True))
    return cases + null_cases


class Report:
    def __init__(self):
        self.counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
        self.details = []

    def add(self, status, label, detail=""):
        self.counts[status] += 1
        line = f"{status} {label}" + (f": {detail}" if detail else "")
        self.details.append(line)
        echo(style(status, fg=STATUS_COLORS[status]) + line[len(status):],
             color=False if os.environ.get("NO_COLOR") else None)

    def finish(self, output):
        summary = "Summary: " + ", ".join(f"{key}={value}" for key, value in self.counts.items())
        colored_summary = "Summary: " + ", ".join(
            style(f"{key}={value}", fg=STATUS_COLORS[key]) for key, value in self.counts.items()
        )
        echo(colored_summary, color=False if os.environ.get("NO_COLOR") else None)
        try:
            with open(output, "w", encoding="utf-8") as stream:
                stream.write(summary + "\n")
                for status in ("PASS", "FAIL", "SKIP", "WARN"):
                    group = [line for line in self.details if line.startswith(status + " ")]
                    if group:
                        stream.write("\n" + "\n".join(group) + "\n")
        except OSError as exc:
            print(f"Could not write summary to {output}: {exc}", file=sys.stderr)
            return 1
        print(f"Summary saved to {os.path.abspath(output)}")
        return int(self.counts["FAIL"] > 0)


def safe_request_url(url):
    parts = urlsplit(url)
    sensitive = ("token", "password", "passwd", "secret", "credential", "signature",
                 "auth", "key", "user")
    query = []
    for parameter in parts.query.split("&") if parts.query else []:
        key, separator, value = parameter.partition("=")
        if any(term in unquote_plus(key).lower() for term in sensitive):
            value = "%5BREDACTED%5D"
            separator = "="
        query.append(key + separator + value)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1],
                       parts.path, "&".join(query), ""))


class SearchFailure(RuntimeError):
    def __init__(self, message, url=None, status_code=None):
        super().__init__(message)
        self.url = url
        self.status_code = status_code


class RequestCapture:
    def __init__(self, api):
        self.session = api.client._stac_io.session
        self.url = None
        self.status_code = None

    def __enter__(self):
        self.send = self.session.send
        self.patcher = patch.object(self.session, "send", side_effect=self._send)
        self.patcher.start()
        return self

    def _send(self, request, *args, **kwargs):
        self.url = safe_request_url(request.url) if request.url else None
        self.status_code = None
        try:
            response = self.send(request, *args, **kwargs)
        except Exception as exc:
            self.status_code = getattr(getattr(exc, "response", None), "status_code", None)
            raise
        self.status_code = getattr(response, "status_code", None)
        return response

    def __exit__(self, exc_type, exc, traceback):
        self.patcher.stop()
        if isinstance(exc, Exception):
            raise SearchFailure(str(exc), self.url, self.status_code) from exc
        return False


def http_error_status(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        code = exc.code if isinstance(exc, HTTPError) else getattr(exc, "status_code", None)
        if type(code) is not int:
            code = getattr(getattr(exc, "response", None), "status_code", None)
        if type(code) is int and 400 <= code <= 599:
            return code
        exc = exc.__cause__ or exc.__context__
    return None


def failure_detail(exc, url=None):
    url = getattr(exc, "url", None) or url
    return f"{exc}\nURL: {url or 'unavailable (no search request captured)'}"


def report_problem(report, label, exc, url=None):
    code = http_error_status(exc)
    detail = failure_detail(exc, url)
    if code is not None:
        detail = f"HTTP {code}: {detail}"
    report.add("FAIL" if code is not None else "WARN", label, detail)


class InvalidTimestamp(ValueError):
    pass


def utc_datetime(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidTimestamp(f"invalid ISO timestamp: {value!r}") from exc
    if not isinstance(value, datetime):
        raise ValueError("expected an ISO date or datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def temporal_probe(api, collection_id, start, end):
    def endpoint(value):
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z") if value else ".."

    interval = f"{endpoint(start)}/{endpoint(end)}"
    with RequestCapture(api) as capture:
        item = next(api.client.search(
            method="GET", collections=[collection_id], datetime=interval, limit=1, max_items=1,
        ).items_as_dicts(), None)
    return item, capture.url


def check_temporal_extent(api, collection, samples, report, sample_url=None):
    label = f"{collection.id} / temporal extent"
    get_href = getattr(collection, "get_self_href", None)
    href = get_href() if callable(get_href) else None
    metadata_url = safe_request_url(href) if isinstance(href, str) else None
    try:
        intervals = collection.extent.temporal.intervals
        if not isinstance(intervals, list) or not intervals or len(intervals[0]) != 2:
            raise ValueError("missing or invalid advertised temporal interval")
        raw_start, raw_end = intervals[0]
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        report_problem(report, label, exc, metadata_url)
        return

    if not samples:
        report.add("SKIP", f"{label} / samples", "no sample items")
    else:
        issues = []
        invalid_timestamps = []
        for item in samples:
            item_id = item.get("id", "<unknown>") if isinstance(item, dict) else "<unknown>"
            try:
                properties = item.get("properties", {})
                item_start = utc_datetime(properties.get("start_datetime") or properties.get("datetime"))
                item_end = utc_datetime(properties.get("end_datetime") or properties.get("datetime"))
                if item_start > item_end:
                    raise ValueError("item start is after its end")
            except InvalidTimestamp as exc:
                invalid_timestamps.append(f"{item_id}: {exc}")
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                issues.append(f"{item_id}: {exc}")
        if invalid_timestamps:
            detail = failure_detail(ValueError("; ".join(invalid_timestamps)), sample_url)
            report.add("FAIL", f"{label} / samples", detail)
        if issues:
            report_problem(report, f"{label} / samples", ValueError("; ".join(issues)), sample_url)
        if not invalid_timestamps and not issues:
            report.add("PASS", f"{label} / samples", f"{len(samples)} item(s) have valid timestamps")

    for side, raw_bound in (("start", raw_start), ("end", raw_end)):
        boundary_label = f"{label} / {side}"
        if raw_bound is None:
            report_problem(report, boundary_label, ValueError("advertised endpoint is open"), metadata_url)
            continue
        url = None
        try:
            bound = utc_datetime(raw_bound)
            epsilon = timedelta(microseconds=1)
            start, end = ((None, bound - epsilon) if side == "start"
                          else (bound + epsilon, None))
            outside, url = temporal_probe(api, collection.id, start, end)
        except Exception as exc:
            report_problem(report, boundary_label, exc, url)
            continue
        if outside is not None:
            item_id = outside.get("id", "<unknown>")
            detail = f"item {item_id} exists {'before' if side == 'start' else 'after'} the advertised endpoint"
            report.add("FAIL", boundary_label, failure_detail(ValueError(detail), url))
        else:
            report.add("PASS", boundary_label,
                       f"no item found {'before' if side == 'start' else 'after'} the advertised endpoint")


def invoke_search(runner, api, args, output):
    if os.path.exists(output):
        os.remove(output)
    with RequestCapture(api) as capture:
        with patch("eodms_cli.make_search", return_value=api), \
             patch("eodms_cli.make_aaa", return_value=None):
            result = runner.invoke(cli, args + ["--output", output])
        exception = result.exception
        abort = exception.__context__ if isinstance(exception, SystemExit) else None
        if isinstance(abort, Abort) and isinstance(abort.__cause__, KeyboardInterrupt):
            raise KeyboardInterrupt from abort
        if result.exit_code:
            detail = str(result.exception) if result.exception else result.output
            raise RuntimeError(f"exit {result.exit_code}: {detail}\n{result.output.strip()}") from result.exception
        if os.path.exists(output):
            with open(output, encoding="utf-8") as stream:
                data = json.load(stream)
            if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
                raise ValueError("output is not a GeoJSON FeatureCollection")
            return data["features"], capture.url
        if "No items found." not in result.output:
            raise ValueError("CLI produced neither results nor a no-results message")
        return [], capture.url


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", choices=("prod", "staging"), default="prod")
    parser.add_argument("--authenticated", action="store_true",
                        help="Use credentials from the CLI configuration.")
    parser.add_argument("--collection", action="append",
                        help="Restrict to a collection; repeat for multiple collections.")
    parser.add_argument("--skip-collections", action="append", default=[], metavar="IDS",
                        help="Exclude comma-separated collection IDs; may be repeated.")
    parser.add_argument("--sample-size", type=int, default=20,
                        help="Maximum sample items per collection (default: 20).")
    parser.add_argument("--pagination-limit", type=int, default=1100,
                        help="Maximum items to retrieve for the pagination check (default: 1100).")
    parser.add_argument("--output", nargs="?", const=DEFAULT_SUMMARY_PATH, default=DEFAULT_SUMMARY_PATH,
                        metavar="PATH", help=f"Summary file (default: {DEFAULT_SUMMARY_PATH}).")
    args = parser.parse_args(argv)
    if args.sample_size < 1 or args.pagination_limit < 2:
        parser.error("--sample-size must be positive and --pagination-limit must be at least 2")
    skipped_collections = set()
    for group in args.skip_collections:
        names = [name.strip() for name in group.split(",")]
        if any(not name for name in names):
            parser.error("--skip-collections requires non-empty collection IDs")
        skipped_collections.update(names)

    report = Report()
    runner = CliRunner()
    try:
        if args.authenticated:
            username, password = resolve_credentials(None, None)
            if not username or not password:
                raise ValueError("configured username and password are required")
            aaa = make_aaa(username, password, args.env)
        else:
            aaa = None
        api = make_search(aaa, args.env)
        with RequestCapture(api):
            collections = list(api.client.get_collections())
        found = {c.id for c in collections}
        if args.collection:
            for missing in sorted(set(args.collection) - found):
                report_problem(report, missing, ValueError("collection not found or not accessible"))
            collections = [c for c in collections if c.id in args.collection]
        for missing in sorted(skipped_collections - found):
            report.add("SKIP", missing, "excluded collection not found or not accessible")
        for collection in collections:
            if collection.id in skipped_collections:
                report.add("SKIP", collection.id, "excluded by --skip-collections")
        collections = [c for c in collections if c.id not in skipped_collections]
        if not collections:
            raise ValueError("no collections available to test")
    except Exception as exc:
        report_problem(report, "catalog discovery", exc)
        return report.finish(args.output)

    common = ["search", "--env", args.env]
    if not args.authenticated:
        common.append("--anonymous")
    pagination_candidates = []
    with tempfile.TemporaryDirectory(prefix="eodms-search-smoke-") as directory:
        output = os.path.join(directory, "results.geojson")
        for collection in collections:
            name = collection.id
            request_url = None
            try:
                with RequestCapture(api) as sample_capture:
                    schema = collection.get_queryables()
                    properties = schema.get("properties")
                    if not isinstance(properties, dict) or not properties:
                        raise ValueError("no advertised queryables")
                    samples = list(api.client.search(
                        method="GET", collections=[name], limit=args.sample_size,
                        max_items=args.sample_size,
                    ).items_as_dicts())
            except Exception as exc:
                report_problem(report, name, exc, request_url)
                check_temporal_extent(api, collection, [], report)
                continue

            check_temporal_extent(api, collection, samples, report, sample_url=sample_capture.url)
            try:
                if not samples:
                    report.add("SKIP", name, "collection contains no sample items")
                    day = datetime.now(timezone.utc).date().isoformat()
                    invoke_search(runner, api, common + ["-c", name, "-d", day, "-l", "1"], output)
                    report.add("PASS", f"{name} / unfiltered search")
                    for field in properties:
                        reason = "known skipped queryable" if field in SKIPPED_QUERYABLES else "no sample item"
                        report.add("SKIP", f"{name} / {field}", reason)
                    continue
                report.add("PASS", name, f"{len(properties)} queryables, {len(samples)} sample items")
                sample_date = samples[0].get("properties", {}).get("datetime")
                if sample_date:
                    day = sample_day(sample_date)
                    items, request_url = invoke_search(
                        runner, api, common + ["-c", name, "-d", day, "-l", "1"], output,
                    )
                    if not items:
                        raise ValueError("unfiltered search did not return the sampled item date")
                    report.add("PASS", f"{name} / unfiltered search")
                    pagination_candidates.append((name, day))
                else:
                    report.add("SKIP", f"{name} / unfiltered search", "sample has no datetime")
            except Exception as exc:
                report_problem(report, name, exc, request_url)
                continue

            for field, definition in properties.items():
                if field in SKIPPED_QUERYABLES:
                    report.add("SKIP", f"{name} / {field}", "known skipped queryable")
                    continue
                if not isinstance(definition, dict):
                    report.add("SKIP", f"{name} / {field}", "invalid queryable schema")
                    continue
                selected = None
                sample_values = [
                    sample.get(field, sample.get("properties", {}).get(field))
                    for sample in samples
                ]
                for sample in samples:
                    value = sample.get(field, sample.get("properties", {}).get(field))
                    date = sample.get("properties", {}).get("datetime")
                    if value is not None and date:
                        try:
                            cases = expressions(field, definition, value, alternatives=sample_values)
                            day = sample_day(date)
                            sample_id = sample.get("id")
                            id_schema = properties.get("id")
                            if not isinstance(id_schema, dict) or not enum_accepts(id_schema, sample_id):
                                sample_id = None
                            selected = (cases, day, sample_id)
                            break
                        except (TypeError, ValueError, OverflowError):
                            continue
                if not selected:
                    report.add("SKIP", f"{name} / {field}", "no usable sample or unsupported type")
                    continue
                cases, day, sample_id = selected
                for operator, expression, must_match in cases:
                    label = f"{name} / {field} / {operator}"
                    if field == "geometry" and operator in ("IS NULL", "IS NOT NULL"):
                        report.add("SKIP", label, "geometry null checks disabled")
                        continue
                    if (definition.get("type") == "string"
                            and definition.get("format") not in ("date", "date-time")
                            and operator in ("<", "<=", ">", ">=")):
                        report.add("SKIP", label, "ordering comparisons not tested for text strings")
                        continue
                    if operator in UNSUPPORTED_OPERATORS:
                        report.add("SKIP", label, "known unsupported")
                        continue
                    if expression is None:
                        source = "enum" if definition.get("enum") is not None else "sampled"
                        report.add("SKIP", label, f"no suitable alternative {source} value")
                        continue
                    request_url = None
                    try:
                        if sample_id is not None:
                            expression = f"({expression}) AND ({identifier('id')} = {quote(str(sample_id))})"
                        items, request_url = invoke_search(
                            runner, api, common + ["-c", name, "-d", day, "-l", "1",
                                                   "-f", expression], output,
                        )
                        if must_match and not items:
                            raise ValueError("known sample should match but search returned no items")
                        if sample_id is not None and items and not any(
                                item.get("id") == sample_id for item in items):
                            raise ValueError("search returned an item other than the selected sample")
                        if sample_id is not None and not must_match and operator == "IS NULL" and items:
                            raise ValueError("IS NULL matched a non-null sample")
                        if not must_match:
                            detail = ("sample excluded" if operator == "IS NULL" and sample_id is not None
                                      else "request accepted; no match assertion")
                        else:
                            detail = "" if sample_id is not None else "sample not isolated"
                        report.add("PASS", label, detail)
                    except Exception as exc:
                        report_problem(report, label, exc, request_url)
        pagination_passed = False
        for name, day in pagination_candidates:
            pages = []
            request_url = None
            io = api.client._stac_io
            original = io.get_pages

            def counted_pages(*positional, **kwargs):
                for page in original(*positional, **kwargs):
                    pages.append(page)
                    yield page

            try:
                with patch.object(io, "get_pages", side_effect=counted_pages):
                    items, request_url = invoke_search(
                        runner, api, common + ["-c", name, "-d", day, "-l",
                                               str(args.pagination_limit)], output,
                    )
                if len(items) > args.pagination_limit:
                    raise ValueError("CLI exceeded the requested total limit")
                if len(pages) >= 2:
                    first_ids = {item.get("id") for item in pages[0].get("features", [])}
                    later_ids = {
                        item.get("id") for page in pages[1:]
                        for item in page.get("features", [])
                    } - first_ids - {None}
                    returned_ids = {item.get("id") for item in items}
                    if not later_ids.intersection(returned_ids):
                        raise ValueError("no distinct item from a subsequent page was returned")
                    report.add("PASS", "pagination", f"{len(pages)} pages, {len(items)} items")
                    pagination_passed = True
                    break
            except Exception as exc:
                report_problem(report, f"pagination / {name}", exc, request_url)
        if not pagination_passed:
            report.add("SKIP", "pagination", "no tested collection produced two pages within the limit")

    report.add("SKIP", "multi-collection", "CLI search accepts only one collection")
    return report.finish(args.output)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nSmoke test interrupted.", file=sys.stderr)
        sys.exit(130)
