##########################################################################
# If not stated otherwise in this file or this component's Licenses.txt
# file the following copyright and licenses apply:
#
# Copyright 2026 RDK Management
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
##########################################################################

"""
FileName: reporting.py

Purpose: Format run summaries and errors, redact sensitive data from reports and logs, and persist
    atomic local JSON evidence. Build and convert self-contained HTML reports with embedded debug
    logs, styling, and browser-side filtering.

Constants:
    STYLE: CSS palette, layout, responsive rules, and print styles for the report page.
    SCRIPT: Browser-side JavaScript that renders and filters report data and logs.
    PAGE: HTML document shell with placeholders for the title, styles, data, and script.

Used by: runner, pytest_plugin, diagnostics, transport, provision, session, and fireboltcertificationlib.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

import httpx

STATUSES = ("SUCCESS", "FAILURE", "BLOCKED", "SKIPPED", "DISCOVERED")


def timestamp() -> str:
    """
    FunctionName: timestamp
    Description: Returns the current UTC time in ISO 8601 format.
    Parameters:
        none
    Returns: str, timezone-aware timestamp.
    Used by: runner and provision.
    """
    return datetime.now(timezone.utc).isoformat()


def describe_error(error: BaseException) -> str:
    """
    FunctionName: describe_error
    Description: Formats an exception as an actionable message, including the contacted URL when
                 available.
    Parameters:
        error: exception to describe
    Returns: str, readable error message.
    Used by: transport.Device request handling.
    """
    if isinstance(error, httpx.RequestError):
        try:
            target = str(error.request.url)
        except RuntimeError:
            target = "the device"
        reason = str(error)
        if isinstance(error, httpx.ConnectTimeout):
            return f"Timed out connecting to {target}"
        if isinstance(error, httpx.TimeoutException):
            return f"No answer from {target} within the timeout"
        if isinstance(error, httpx.ConnectError):
            return f"Cannot connect to {target}: {reason or 'connection failed'}"
        return f"Request to {target} failed: {type(error).__name__}{': ' + reason if reason else ''}"
    if isinstance(error, httpx.HTTPStatusError):
        return f"{error.request.url} answered HTTP {error.response.status_code}"
    return str(error) or ("operation timed out" if isinstance(error, TimeoutError)
                          else "no error message; see the debug log")


def error_details(error: BaseException) -> dict:
    """
    FunctionName: error_details
    Description: Builds a structured error mapping and includes optional phase and hint attributes.
    Parameters:
        error: exception to describe
    Returns: dict with type, message, and optional context.
    Used by: runner, session, pytest_plugin, diagnostics, and transport.
    """
    details = {"type": type(error).__name__, "message": describe_error(error)}
    for key in ("phase", "hint"):  # set by the code that knows what it was doing / how to retry by hand
        if getattr(error, key, None):
            details[key] = getattr(error, key)
    return details


def format_error(details: dict) -> str:
    """
    FunctionName: format_error
    Description: Formats structured error details as a readable block with optional phase and hint.
    Parameters:
        details: error mapping
    Returns: str, formatted error text.
    Used by: run_summary and pytest_plugin.
    """
    phase = details.get("phase")
    text = f"While {phase}: {details['message']}" if phase else details["message"]
    return f"{text}\n{details['hint']}" if details.get("hint") else text


def attempt_failure(attempt: dict) -> str:
    """
    FunctionName: attempt_failure
    Description: Summarizes the first failed step, error, and cleanup failures for one attempt.
    Parameters:
        attempt: attempt evidence mapping
    Returns: str, one-line failure summary.
    Used by: runner and pytest_plugin.
    """
    step = next((item for item in attempt.get("steps", []) if item.get("status") != "SUCCESS"), None)
    where = ""
    if step:
        target = next((value for value in (step.get("method"), step.get("task"), step.get("event"))
                       if isinstance(value, str) and value), "")
        action = f"{step['op']} {target}".strip()
        where = action if step.get("name") in (None, step["op"]) else f"{step['name']} ({action})"
    message = attempt.get("error", {}).get("message", "")
    text = ": ".join(part for part in (where, message) if part)
    cleanup = "; ".join(f"cleanup failed: {error['message']}" for error in attempt.get("cleanup_errors", []))
    return "; ".join(part for part in (text, cleanup) if part) or "no details were recorded"


COUNT_WORDS = (("SUCCESS", "successful"), ("FAILURE", "failed"), ("BLOCKED", "blocked"),
               ("SKIPPED", "skipped"), ("DISCOVERED", "discovered"))


def run_summary(report: dict) -> list[str]:
    """
    FunctionName: run_summary
    Description: Builds the closing report lines with result, errors, and evidence file paths.
    Parameters:
        report: finished run report
    Returns: list of summary strings.
    Used by: pytest_plugin and fireboltcertificationlib.
    """
    counts = report.get("summary", {})
    total = sum(counts.values())
    breakdown = ", ".join(f"{counts[key]} {word}" for key, word in COUNT_WORDS if counts.get(key))
    result = f"Result: {report['status']}" + (f" ({total} case{'s' if total != 1 else ''}: {breakdown})" if total else "")
    lines = [result]
    if report.get("error"):
        lines.append(f"Error:  {format_error(report['error'])}")
    for error in report.get("cleanup_errors", []):
        lines.append(f"Cleanup problem: {error['message']}")
    if report.get("report_path"):
        lines.append(f"Report: {report['report_path']}")
    if report.get("html_path"):
        lines.append(f"HTML:   {report['html_path']}")
    if report.get("log_path"):
        lines.append(f"Log:    {report['log_path']}")
    return lines


SENSITIVE_KEYS = ("authorization", "password", "token", "access_token", "refresh_token", "secret",
                  "cookie", "set-cookie")


class Redactor:
    """
    FunctionName: Redactor
    Description: Collects sensitive values and redacts them from streaming logs and report data.
    Parameters:
        config: loaded configuration with redaction settings
    Returns: Redactor instance.
    Used by: diagnostics, provision, and pytest_plugin.
    """

    def __init__(self, config: dict):
        """
        FunctionName: __init__
        Description: Initializes sensitive keys, methods, secrets, and URL replacements from
                     configuration.
        Parameters:
            config: loaded configuration with redaction settings
        Returns: None.
        Used by: Redactor construction in diagnostics, provision, pytest_plugin, and
                 tests/test_logging.py.
        """
        self.keys = {key.lower() for key in (*SENSITIVE_KEYS, *config.get("redact_keys", []))}
        self.methods = {self.method_name(method) for method in config.get("redact_methods", [])}
        self.secrets: set[str] = set()
        self.urls: dict[str, str] = {}
        for header in ("headers", "broker_headers"):
            self.remember(config.get(header, {}))
            for value in config.get(header, {}).values():
                scheme, separator, credential = value.partition(" ")
                if separator and scheme.lower() in ("bearer", "basic"):
                    self.remember(credential)
        for key in ("device_url", "broker_url"):
            if key in config:
                url = urlsplit(config[key])
                if url.query or url.fragment:
                    self.urls[config[key]] = urlunsplit((url.scheme, url.netloc, url.path, "[REDACTED]", ""))
                    for _, value in parse_qsl(url.query):
                        self.remember(value)
                        self.remember(quote(value, safe=""))
                    self.remember(url.fragment)
        self.collect(config)

    @staticmethod
    def method_name(value: Any) -> str:
        """
        FunctionName: method_name
        Description: Normalizes a method identifier to lowercase text.
        Parameters:
            value: method identifier
        Returns: str, lowercase method name.
        Used by: Redactor.__init__ and Redactor.collect.
        """
        return str(value).lower()

    def remember(self, value: Any) -> None:
        """
        FunctionName: remember
        Description: Adds nonempty strings from a value or its nested containers to the secret set.
        Parameters:
            value: value to inspect
        Returns: None.
        Used by: Redactor.__init__ and Redactor.collect.
        """
        if isinstance(value, str) and value:
            self.secrets.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                self.remember(item)
        elif isinstance(value, list):
            for item in value:
                self.remember(item)

    def collect(self, value: Any) -> None:
        """
        FunctionName: collect
        Description: Finds sensitive values in nested report data and remembers them for redaction.
        Parameters:
            value: report or nested value to inspect
        Returns: None.
        Used by: Redactor.__init__ and Redactor.redact.
        """
        if isinstance(value, dict):
            if self.method_name(value.get("method", "")) in self.methods:
                response = value.get("response", {})
                if isinstance(response, dict):
                    body = response.get("body", response)
                    while isinstance(body, dict) and any(key in body for key in ("report", "apiResponse")):
                        body = body["report"] if "report" in body else body["apiResponse"]
                    if isinstance(body, dict):
                        self.remember(body.get("result"))
                params = value.get("params")
                # The Firebolt wrapper repeats the method name next to the parameters; the name is not a secret.
                self.remember(params["methodParams"] if isinstance(params, dict) and "methodParams" in params
                              else params)
            for key, item in value.items():
                if key.lower() in self.keys:
                    self.remember(item)
                self.collect(item)
        elif isinstance(value, list):
            for item in value:
                self.collect(item)

    def visit(self, value: Any) -> Any:
        """
        FunctionName: visit
        Description: Recursively redacts sensitive keys, method payloads, URLs, and secret strings.
        Parameters:
            value: value to redact
        Returns: Redacted value with the same container structure.
        Used by: Redactor.redact.
        """
        if isinstance(value, dict):
            sensitive = self.method_name(value.get("method", "")) in self.methods
            return {key: "[REDACTED]" if key.lower() in self.keys or sensitive and key in ("response", "params")
                    else self.visit(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.visit(item) for item in value]
        if isinstance(value, str):
            for url, replacement in self.urls.items():
                value = value.replace(url, replacement)
            if self.secrets:
                pattern = "|".join(
                    re.escape(secret) if len(secret) >= 8 else rf"(?<!\w){re.escape(secret)}(?!\w)"
                    for secret in sorted(self.secrets, key=len, reverse=True))
                value = re.sub(pattern, lambda match: "[REDACTED]", value)
        return value

    def redact(self, value: Any) -> Any:
        """
        FunctionName: redact
        Description: Collects sensitive values from the input and returns its redacted representation.
        Parameters:
            value: value to redact
        Returns: Redacted value.
        Used by: diagnostics.Redactor usage, provision.run_setup, and pytest logging.
        """
        self.collect(value)
        return self.visit(value)


def redact(report: dict, config: dict) -> dict:
    """
    FunctionName: redact
    Description: Redacts a report using secrets and rules from configuration.
    Parameters:
        report: report mapping to redact
        config: loaded configuration with redaction settings
    Returns: dict, redacted report.
    Used by: finish, runner, and tests/test_interfaces.py.
    """
    return Redactor(config).redact(report)


def atomic_json(path: Path, value: dict) -> None:
    """
    FunctionName: atomic_json
    Description: Atomically writes a JSON mapping to disk, cleaning up any temporary file.
    Parameters:
        path: destination JSON path
        value: mapping to serialize
    Returns: None.
    Used by: finish.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".firebolt_cert-", suffix=".tmp", delete=False) as stream:
            name = stream.name
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name and Path(name).exists():
            Path(name).unlink()


def finish(report: dict, config: dict) -> dict:
    """
    FunctionName: finish
    Description: Finalizes a report, computes summary counts, redacts it, and writes JSON and optional
                 HTML.
    Parameters:
        report: run report to finish
        config: loaded configuration
    Returns: dict, finalized redacted report.
    Used by: runner and pytest_plugin.
    """
    report["finished_at"] = timestamp()
    report["summary"] = {status: sum(test["status"] == status for test in report["tests"])
                         for status in STATUSES}
    directory = Path(config["firebolt_report_directory"])
    path = directory / f"{report['run_id']}.json"
    report["report_path"] = str(path)
    result = redact(report, config)
    if config.get("html_report", True):
        write_page(result, directory / f"{result['run_id']}.html")
    atomic_json(path, result)
    atomic_json(directory / "latest.json", {
        "run_id": result["run_id"], "report_path": str(path),
        **({"html_path": result["html_path"]} if "html_path" in result else {}),
        **({"log_path": result["log_path"]} if "log_path" in result else {}),
    })
    return result


def write_page(result: dict, path: Path) -> None:
    """
    FunctionName: write_page
    Description: Adds an HTML report when possible without allowing HTML errors to fail the run.
    Parameters:
        result: redacted report to render
        path: HTML output path
    Returns: None.
    Used by: finish.
    """
    from .diagnostics import log  # deferred: diagnostics imports this module

    try:
        write_html(result, path)
        result["html_path"] = str(path)
    except Exception as error:
        log(logging.WARNING, f"The HTML report could not be written ({type(error).__name__}: {error}); "
            "the JSON report is complete", exc_info=True)


MAX_LOG_CHARS = 6_000_000
MAX_LINE_CHARS = 2_000
MAX_TRACEBACK_CHARS = 6_000
LOG_RECORD = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}) (\w+)\s+run=\S+ ?(.*)$")
TEST_ID = re.compile(r'"test_id": "((?:[^"\\]|\\.)*)"')
MEASURED = ("test", "warmup")
DOTTED = re.compile(r"^[A-Za-z_][\w]*(?:\.[\w]+)+$")


def method_of(step: dict) -> str:
    """
    FunctionName: method_of
    Description: Selects the API method or event name recorded for a step.
    Parameters:
        step: step evidence mapping
    Returns: str, method/event name or empty string.
    Used by: primary_step and describe_test.
    """
    return next((value for value in (step.get("method"), step.get("event")) if isinstance(value, str) and value), "")


def primary_step(test: dict, requirement: str = "") -> dict | None:
    """
    FunctionName: primary_step
    Description: Finds the measured API step, optionally matching a requirement, without substituting
                 setup steps.
    Parameters:
        test: test-case report mapping
        requirement: optional API requirement to match
    Returns: Step mapping, or None if no suitable step ran.
    Used by: describe_test.
    """
    attempts = test.get("attempts") or []
    steps = attempts[-1].get("steps", []) if attempts else []
    for wanted in (MEASURED, None):
        for step in steps:
            if (method_of(step) and (not requirement or method_of(step).lower() == requirement.lower())
                    and (wanted is None or step.get("phase") in wanted)):
                return step
    return None


def describe_test(index: int, test: dict, labels: dict[str, str]) -> dict:
    """
    FunctionName: describe_test
    Description: Adds display labels, module, and attempts to a test report.
    Parameters:
        index: zero-based position in the report
        test: test-case report mapping
        labels: known module label mapping, updated as needed
    Returns: dict, display-ready test model.
    Used by: build_model.
    """
    requirement = next((item for item in test.get("requirements", []) if DOTTED.match(item)), "")
    step = primary_step(test, requirement)
    method = method_of(step) if step else ""
    if not method and requirement:
        method = requirement
    # The catalog's own spelling (Accessibility.audioDescription) beats the lower-case wire name.
    label = requirement if requirement and requirement.lower() == method.lower() else method
    params = step.get("params") if step else None
    # Only for the measured step; a failed setup step says nothing about what the case itself does.
    if (step and step.get("phase") in MEASURED and isinstance(params, dict)
            and isinstance(params.get("listen"), bool)):
        label += " (Subscribe)" if params["listen"] else " (Unsubscribe)"
    namespace = method.rsplit(".", 1)[0] if "." in method else ""
    module = labels.setdefault(namespace.lower(), namespace) if namespace else "(none)"
    attempts = []
    for attempt in test.get("attempts") or []:
        attempts.append({key: value for key, value in attempt.items() if key != "samples_ms"})
    return {**{key: value for key, value in test.items() if key != "attempts"},
            "n": index + 1, "method": method, "label": label, "module": module, "attempts": attempts}


def within_budget(entries: list[list], include_debug: bool) -> tuple[list[list], bool]:
    """
    FunctionName: within_budget
    Description: Keeps log entries within the page-size budget, optionally dropping DEBUG entries.
    Parameters:
        entries: log entry list
        include_debug: whether DEBUG entries may be retained
    Returns: Tuple of retained entries and whether truncation occurred.
    Used by: parse_log.
    """
    kept, size = [], 0
    for entry in entries:
        if not include_debug and entry[1] == "DEBUG":
            continue
        size += len(entry[2]) + 40
        if size > MAX_LOG_CHARS:
            return kept, True
        kept.append(entry)
    return kept, False


def parse_log(text: str, test_index: dict[str, int]) -> dict:
    """
    FunctionName: parse_log
    Description: Parses timestamped log records and associates each with its test index when possible.
    Parameters:
        text: debug log text
        test_index: mapping from test IDs to zero-based indices
    Returns: dict containing entries, truncation status, and explanatory note.
    Used by: build_model.
    """
    records: list[list] = []
    for line in text.splitlines():
        match = LOG_RECORD.match(line)
        if match:
            records.append([match[1], match[2], match[3]])
        elif records:
            records[-1][2] += "\n" + line  # a traceback continues the previous record
    current = -1
    entries: list[list] = []
    for timestamp, level, message in records:
        if message.startswith("Step evidence "):  # repeats the report's own step record in full
            continue
        finished = message.startswith("Test attempt finished")
        if message.startswith("Test attempt started"):
            found = TEST_ID.search(message)
            try:
                current = test_index.get(json.loads(f'"{found[1]}"'), -1) if found else -1
            except ValueError:
                current = -1
        limit = MAX_TRACEBACK_CHARS if "\n" in message else MAX_LINE_CHARS
        if len(message) > limit:
            message = f"{message[:limit]} … [{len(message) - limit} more characters]"
        entries.append([timestamp, level, message, current])
        if finished:
            current = -1
    kept, truncated = within_budget(entries, include_debug=True)
    if truncated:  # over budget: keep INFO and above first
        kept, _ = within_budget(entries, include_debug=False)
    note = ("The debug log is larger than this page keeps, so it was shortened "
            "(DEBUG lines dropped first); the full log file is unchanged." if truncated else "")
    return {"entries": kept, "truncated": truncated, "note": note}


def build_model(report: dict, log_text: str | None = None, log_note: str = "") -> dict:
    """
    FunctionName: build_model
    Description: Validates a report and builds the display model for the HTML page.
    Parameters:
        report: JSON run report
        log_text: optional debug log text
        log_note: optional explanation about log inclusion
    Returns: dict containing run metadata, described tests, and optional log.
    Used by: render_html.
    """
    tests = report.get("tests") if isinstance(report, dict) else None
    if not isinstance(tests, list) or not all(isinstance(test, dict) for test in tests):
        raise ValueError("Not a Firebolt Certification report: expected a JSON object with a 'tests' list")
    labels: dict[str, str] = {}
    for test in tests:
        for requirement in test.get("requirements", []):
            if isinstance(requirement, str) and DOTTED.match(requirement):
                namespace = requirement.rsplit(".", 1)[0]
                labels.setdefault(namespace.lower(), namespace)
    described = [describe_test(index, test, labels) for index, test in enumerate(tests)]
    run_keys = ("run_id", "suite_id", "runner", "status", "exit_code", "started_at", "finished_at", "duration_ms",
                "dry_run", "framework_version", "report_version",
                "report_path", "log_path", "metadata", "error", "cleanup_errors", "startup", "suite_steps")
    run = {key: report[key] for key in run_keys if key in report}
    run["suite"] = run.pop("suite_id", "")
    run["log_note"] = log_note
    log = None
    if log_text:
        log = parse_log(log_text, {test["id"]: index for index, test in enumerate(described)})
        run["log_note"] = log_note or f"{len(log['entries'])} lines"
    return {"run": run, "tests": described, "log": log}


def embed(data: Any) -> str:
    """
    FunctionName: embed
    Description: Serializes data as JSON escaped against closing or commenting out a script element.
    Parameters:
        data: JSON-serializable data
    Returns: str, safe JSON text.
    Used by: render_html.
    """
    text = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_html(report: dict, log_text: str | None = None, log_note: str = "") -> str:
    """
    FunctionName: render_html
    Description: Renders the report model into the self-contained HTML document.
    Parameters:
        report: JSON run report
        log_text: optional debug log text
        log_note: optional explanation about log inclusion
    Returns: str, complete HTML page.
    Used by: write_html and tests/test_html_report.py.
    """
    model = build_model(report, log_text, log_note)
    run = model["run"]
    title = " - ".join(part for part in ("Firebolt Certification Report", run.get("suite"),
                                         str(run.get("run_id", ""))[:8]) if part)
    return (PAGE.replace("__TITLE__", escape(title)).replace("__STYLE__", STYLE)
            .replace("__DATA__", embed(model)).replace("__SCRIPT__", SCRIPT))


def read_log(path: Path) -> str | None:
    """
    FunctionName: read_log
    Description: Reads a debug log as UTF-8, replacing invalid bytes and ignoring file errors.
    Parameters:
        path: debug log path
    Returns: str log contents, or None if unreadable.
    Used by: write_html.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def locate_log(report: dict, report_file: Path | None) -> Path | None:
    """
    FunctionName: locate_log
    Description: Finds an existing debug log using report metadata or the report file location.
    Parameters:
        report: JSON run report
        report_file: source report file, if available
    Returns: Path to an existing log, or None.
    Used by: write_html.
    """
    candidates = []
    if report.get("log_path"):
        candidates.append(Path(report["log_path"]))
    if report_file is not None and report.get("run_id"):
        candidates.append(report_file.parent / f"{report['run_id']}.debug.log")
    return next((path for path in candidates if path.is_file()), None)


def atomic_text(path: Path, text: str) -> None:
    """
    FunctionName: atomic_text
    Description: Atomically writes text to a destination file.
    Parameters:
        path: destination path
        text: text to write
    Returns: None.
    Used by: write_html.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".firebolt_cert-",
                                         suffix=".tmp", delete=False) as stream:
            name = stream.name
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name and Path(name).exists():
            Path(name).unlink()


def write_html(report: dict, output: Path, *, report_file: Path | None = None,
               log_path: Path | None = None, include_log: bool = True) -> Path:
    """
    FunctionName: write_html
    Description: Writes the HTML view for a loaded report and embeds its debug log when available.
    Parameters:
        report: JSON run report
        output: HTML destination path
        report_file: source report file, used to locate a log
        log_path: explicit debug log path
        include_log: whether to include a debug log
    Returns: Path to the written HTML file.
    Used by: reporting.write_page, convert, and tests/test_html_report.py.
    """
    text, note = None, ""
    if include_log:
        source = log_path or locate_log(report, report_file)
        text = read_log(source) if source else None
        if text is None:
            note = "not included: the debug log file was not found" if report.get("log_path") or log_path else ""
    else:
        note = "not included (disabled)"
    atomic_text(output, render_html(report, text, note))
    return output


def resolve_report(path: str | Path) -> Path:
    """
    FunctionName: resolve_report
    Description: Resolves a report file, latest.json pointer, or report directory to its JSON report.
    Parameters:
        path: report file, pointer file, or report directory
    Returns: Path to the resolved report file; raises ValueError when missing.
    Used by: convert.
    """
    target = Path(path)
    if target.is_dir():
        target = target / "latest.json"
    if not target.is_file():
        raise ValueError(f"No report found at {target}")
    loaded = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(loaded, dict) and "tests" not in loaded and loaded.get("report_path"):
        pointed = Path(loaded["report_path"])
        if not pointed.is_file():
            pointed = target.parent / f"{loaded.get('run_id', '')}.json"
        if not pointed.is_file():
            raise ValueError(f"The report named by {target} was not found: {loaded['report_path']}")
        return pointed
    return target


def convert(path: str | Path, output: str | Path | None = None, *, log: str | Path | None = None,
            include_log: bool = True) -> Path:
    """
    FunctionName: convert
    Description: Loads a report and writes its HTML page, choosing a sibling output by default.
    Parameters:
        path: report, latest pointer, or directory
        output: optional HTML output path
        log: optional debug log path
        include_log: whether to include a debug log
    Returns: Path to the written HTML file.
    Used by: tests/test_html_report.py.
    """
    source = resolve_report(path)
    report = json.loads(source.read_text(encoding="utf-8"))
    target = Path(output) if output else source.with_suffix(".html")
    return write_html(report, target, report_file=source, log_path=Path(log) if log else None,
                      include_log=include_log)


STYLE = r"""
:root {
  --bg: #f3f6fb; --surface: #ffffff; --surface-2: #f6f8fc; --border: #dde4ee; --border-strong: #c7d1e0;
  --text: #1b2433; --muted: #566174; --accent: #2457c5; --accent-soft: #e6eefc;
  --code-bg: #f6f8fc; --code-text: #16202e;
  --pass: #10643a; --pass-bg: #e2f5e9; --pass-line: #9bd5b1;
  --fail: #b0202f; --fail-bg: #fdebed; --fail-line: #f0a8b1;
  --error: #a14407; --error-bg: #ffefdd; --error-line: #efbd88;
  --blocked: #5a3db0; --blocked-bg: #eeeafb; --blocked-line: #c5b6ee;
  --skipped: #7d5700; --skipped-bg: #fff5d1; --skipped-line: #e8cd74;
  --discovered: #1d5aa3; --discovered-bg: #e4effb; --discovered-line: #a6c6ec;
}
.s-SUCCESS { --c: var(--pass); --cbg: var(--pass-bg); --line: var(--pass-line); }
.s-FAILURE { --c: var(--fail); --cbg: var(--fail-bg); --line: var(--fail-line); }
.s-BLOCKED { --c: var(--blocked); --cbg: var(--blocked-bg); --line: var(--blocked-line); }
.s-SKIPPED { --c: var(--skipped); --cbg: var(--skipped-bg); --line: var(--skipped-line); }
.s-DISCOVERED { --c: var(--discovered); --cbg: var(--discovered-bg); --line: var(--discovered-line); }
* { box-sizing: border-box; }
html { background: var(--bg); }
body { margin: 0; color: var(--text); background: var(--bg);
  font: 14px/1.45 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
.page { max-width: 1680px; margin: 0 auto; padding: 24px 28px 48px; }
h1 { margin: 0 0 2px; font-size: 26px; letter-spacing: -0.01em; }
.suite { margin: 0 0 6px; font-size: 16px; color: var(--text); }
.meta { margin: 0 0 18px; color: var(--muted); font-size: 13px; }
.badge { display: inline-block; padding: 1px 9px; border: 1px solid var(--line, var(--border-strong));
  border-radius: 999px; background: var(--cbg, var(--surface)); color: var(--c, var(--text));
  font-size: 11px; font-weight: 700; letter-spacing: 0.04em; white-space: nowrap; vertical-align: middle; }
.banner { margin: 0 0 16px; padding: 10px 14px; border: 1px solid var(--line); border-left-width: 4px;
  border-radius: 8px; background: var(--cbg); color: var(--text); white-space: pre-wrap; }
.banner strong { color: var(--c); }
.tabs { display: flex; gap: 4px; margin: 0 0 16px; border-bottom: 1px solid var(--border-strong); }
.tab { padding: 8px 16px; border: 0; border-bottom: 3px solid transparent; background: none;
  color: var(--muted); font: inherit; font-weight: 600; cursor: pointer; }
.tab:hover { color: var(--text); }
.tab[aria-selected="true"] { color: var(--accent); border-bottom-color: var(--accent); }
.cards { display: flex; flex-wrap: wrap; gap: 12px; margin: 0 0 20px; }
.card { min-width: 118px; padding: 10px 16px; border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface); color: var(--text); font: inherit; text-align: left; cursor: pointer;
  box-shadow: 0 1px 2px rgba(27, 36, 51, 0.05); }
.card:hover { border-color: var(--border-strong); }
.card[aria-pressed="true"] { border-color: var(--accent); background: var(--accent-soft);
  box-shadow: 0 0 0 1px var(--accent); }
.card .label { display: block; color: var(--muted); font-size: 12px; }
.card .count { display: block; font-size: 26px; font-weight: 700; line-height: 1.15; color: var(--c, var(--text)); }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 0 0 12px; }
.toolbar label { color: var(--muted); font-size: 13px; }
.toolbar select, .toolbar input[type="search"] { height: 32px; padding: 0 10px; border: 1px solid var(--border-strong);
  border-radius: 6px; background: var(--surface); color: var(--text); font: inherit; }
.toolbar input[type="search"] { width: 280px; max-width: 100%; }
.btn { height: 32px; padding: 0 12px; border: 1px solid var(--border-strong); border-radius: 6px;
  background: var(--surface); color: var(--text); font: inherit; cursor: pointer; }
.btn:hover { background: var(--accent-soft); border-color: var(--accent); }
.btn[aria-pressed="true"] { background: var(--accent); border-color: var(--accent); color: #ffffff; }
.spacer { flex: 1; }
.count-label { color: var(--muted); font-size: 13px; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.table-wrap { border: 1px solid var(--border); border-radius: 10px; background: var(--surface); overflow: hidden; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; }
th { position: sticky; top: 0; z-index: 2; padding: 10px 14px; background: #eef2f8; color: #4a5568;
  font-size: 12px; letter-spacing: 0.06em; text-align: left; text-transform: uppercase;
  border-bottom: 1px solid var(--border-strong); }
td { padding: 12px 14px; vertical-align: top; border-bottom: 1px solid var(--border); overflow-wrap: anywhere; }
tr:last-child td { border-bottom: 0; }
tbody tr:hover td { background: #fafcff; }
.col-num { width: 78px; } .col-method { width: 24%; } .col-desc { width: 22%; } .col-status { width: 112px; }
td.num { color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
.method-name { font-weight: 700; font-size: 14px; }
.sub { color: var(--muted); font-size: 12px; }
.flaky { margin-top: 2px; color: var(--skipped); font-size: 11px; font-weight: 700; text-transform: uppercase; }
.chips { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
.chip { padding: 0 7px; border: 1px solid var(--border); border-radius: 4px; background: var(--surface-2);
  color: var(--muted); font-size: 11px; }
.log { position: relative; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px;
  background: var(--code-bg); color: var(--code-text); font-size: 12px; }
.log.collapsed { max-height: 168px; overflow: hidden; cursor: pointer; }
.log.collapsed::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 56px;
  background: linear-gradient(to bottom, rgba(246, 248, 252, 0), var(--code-bg) 78%); pointer-events: none; }
.more { display: block; margin: 8px auto 0; padding: 2px 10px; border: 0; background: none;
  color: var(--accent); font: inherit; font-size: 12px; font-weight: 600; cursor: pointer; }
.log.collapsed .more { position: absolute; left: 0; right: 0; bottom: 4px; z-index: 1; margin: 0 auto; }
.field { margin: 0 0 10px; }
.field:last-child { margin-bottom: 0; }
.field .label { margin-bottom: 2px; color: var(--muted); font-size: 10.5px; font-weight: 600;
  letter-spacing: 0.07em; text-transform: uppercase; }
.field.reason { padding: 6px 9px; border: 1px solid var(--line); border-left-width: 3px; border-radius: 6px;
  background: var(--cbg); }
.field.reason .label { color: var(--c); }
.value { font-size: 13px; }
pre.code { margin: 0; font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  white-space: pre-wrap; overflow-wrap: anywhere; }
.step { margin: 10px 0; padding: 8px 0 0; border-top: 1px dashed var(--border-strong); }
.step:first-of-type { border-top: 0; padding-top: 0; }
.step-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; margin: 0 0 6px; }
.phase { padding: 0 6px; border-radius: 4px; background: var(--accent-soft); color: var(--accent);
  font-size: 10.5px; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; }
.op { font-weight: 600; }
.attempt { margin: 10px 0 4px; padding: 4px 8px; border-radius: 6px; background: var(--surface); font-weight: 600; }
.note { margin: 8px 0 0; color: var(--muted); font-style: italic; }
.loglines { margin: 6px 0 0; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px;
  background: var(--surface); max-height: 360px; overflow: auto; }
.logline { display: grid; grid-template-columns: 92px 64px 1fr; gap: 8px; padding: 1px 0;
  font: 11.5px/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.logline .t { color: var(--muted); } .logline .m { white-space: pre-wrap; overflow-wrap: anywhere; }
.lv-DEBUG { color: var(--muted); } .lv-INFO { color: var(--accent); font-weight: 600; }
.lv-WARNING { color: var(--skipped); font-weight: 700; } .lv-ERROR, .lv-CRITICAL { color: var(--fail); font-weight: 700; }
.empty { padding: 40px; text-align: center; color: var(--muted); }
.panel { padding: 18px 20px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface);
  margin: 0 0 16px; }
.panel h2 { margin: 0 0 10px; font-size: 16px; }
dl.facts { display: grid; grid-template-columns: max-content 1fr; gap: 6px 18px; margin: 0; }
dl.facts dt { color: var(--muted); } dl.facts dd { margin: 0; overflow-wrap: anywhere; }
details { margin: 6px 0; } summary { cursor: pointer; font-weight: 600; }
.mini { width: 100%; border-collapse: collapse; table-layout: auto; font-size: 13px; }
.mini th { position: static; } .mini td { padding: 6px 10px; }
.logview { max-height: 70vh; overflow: auto; padding: 8px 10px; border: 1px solid var(--border);
  border-radius: 8px; background: var(--code-bg); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
@media (max-width: 900px) {
  .col-desc, td.desc, th.desc { display: none; }
  .page { padding: 16px; }
}
@media print {
  .toolbar, .tabs, .more, .cards { display: none; }
  .log.collapsed { max-height: none; overflow: visible; cursor: auto; }
  .log.collapsed::after { display: none; }
  th { position: static; }
}
"""

SCRIPT = r"""
(function () {
  'use strict';
  const DATA = JSON.parse(document.getElementById('report-data').textContent);
  const RUN = DATA.run, TESTS = DATA.tests, LOG = DATA.log;
  const STATUSES = ['SUCCESS', 'FAILURE', 'BLOCKED', 'SKIPPED', 'DISCOVERED'];
  const LABELS = { SUCCESS: 'Success', FAILURE: 'Failure', BLOCKED: 'Blocked', SKIPPED: 'Skipped', DISCOVERED: 'Discovered' };
  const OVERALL = { SUCCESS: 'SUCCESS', FAILURE: 'FAILURE', DISCOVERED: 'DISCOVERED' };
  const PAGE_SIZE = 200, LOG_PAGE = 500, VALUE_LIMIT = 20000, STEP_LIMIT = 50;

  // Every dynamic value reaches the page as a text node or attribute value, never as markup.
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) {
      for (const key of Object.keys(props)) {
        const value = props[key];
        if (value == null || value === false) continue;
        if (key === 'class') el.className = value;
        else if (key === 'text') el.textContent = value;
        else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
        else el.setAttribute(key, value === true ? '' : String(value));
      }
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
    return el;
  }
  const badge = (status) => h('span', { class: `badge s-${status}`, text: status });
  const isEmpty = (v) => v == null || v === '' || (Array.isArray(v) && !v.length) ||
    (typeof v === 'object' && !Array.isArray(v) && !Object.keys(v).length);

  function pretty(value) {
    let text;
    try { text = typeof value === 'string' ? value : JSON.stringify(value, null, 2); } catch (e) { text = String(value); }
    if (text === undefined) text = String(value);
    return text.length > VALUE_LIMIT
      ? `${text.slice(0, VALUE_LIMIT)}\n… truncated (${text.length - VALUE_LIMIT} more characters); the JSON report has the full value`
      : text;
  }
  function duration(ms) {
    if (ms == null || isNaN(ms)) return '';
    if (ms < 1000) return `${Math.round(ms)} ms`;
    const s = ms / 1000;
    if (s < 10) return `${s.toFixed(1)}s`;
    if (s < 60) return `${Math.round(s)}s`;
    return `${Math.floor(s / 60)}m ${String(Math.round(s % 60)).padStart(2, '0')}s`;
  }
  function when(iso) {
    const d = new Date(iso);
    return isNaN(d) ? String(iso) : `${d.toISOString().slice(0, 19).replace('T', ' ')} UTC`;
  }
  const field = (label, content, cls) => h('div', { class: `field${cls ? ` ${cls}` : ''}` }, h('div', { class: 'label', text: label }), content);
  const pre = (text) => h('pre', { class: 'code', text });
  const errorText = (e) => `${e.type ? `${e.type}: ` : ''}${e.phase ? `While ${e.phase}: ` : ''}${e.message || ''}${e.hint ? `\n${e.hint}` : ''}`;
  const responseBody = (step) => {
    const r = step.response;
    return r && typeof r === 'object' && !Array.isArray(r) && 'body' in r ? r.body : r;
  };

  TESTS.forEach((t) => { t.type = t.type || 'unknown'; t.tags = t.tags || []; t.requirements = t.requirements || []; });
  const counts = Object.fromEntries(STATUSES.map((s) => [s, 0]));
  TESTS.forEach((t) => { counts[t.status] = (counts[t.status] || 0) + 1; });
  const byTest = new Map();
  ((LOG && LOG.entries) || []).forEach((entry) => {
    if (entry[3] >= 0) { if (!byTest.has(entry[3])) byTest.set(entry[3], []); byTest.get(entry[3]).push(entry); }
  });

  const state = { status: null, module: '', type: '', tag: '', q: '', expandAll: false };
  let view = [], rendered = 0;
  let cardsEl, tbody, countEl, moreBtn, emptyEl, selects = {}, searchEl, expandToggle;

  function updateExpandToggle() {
    expandToggle.setAttribute('aria-pressed', String(state.expandAll));
    expandToggle.textContent = `Expand all: ${state.expandAll ? 'On' : 'Off'}`;
  }

  function reasonText(t) {
    if (t.status === 'SUCCESS') return '';
    if (t.status === 'SKIPPED') return t.skip_reason || 'Skipped';
    if (t.status === 'DISCOVERED') return 'Dry run: the case was validated; nothing was sent to the device.';
    const attempts = t.attempts || [];
    if (!attempts.length) return `Not run: ${RUN.error ? errorText(RUN.error) : 'the device session could not be started.'}`;
    const last = attempts[attempts.length - 1], lines = [];
    if (last.error) lines.push(errorText(last.error));
    (last.cleanup_errors || []).forEach((e) => lines.push(`Cleanup: ${errorText(e)}`));
    return lines.join('\n');
  }

  const PHASES = { test: 'step', listener_cleanup: 'listener cleanup' };
  function stepView(step, seen) {
    const target = step.method || step.event || step.task || step.listener || (step.command || []).join(' ');
    const parts = [h('div', { class: 'step-head' },
      step.phase ? h('span', { class: 'phase', text: PHASES[step.phase] || step.phase }) : null,
      h('span', { class: 'op', text: [step.op, target].filter(Boolean).join(' ') }),
      badge(step.status),
      step.duration_ms != null ? h('span', { class: 'sub', text: duration(step.duration_ms) }) : null,
    )];
    if (!isEmpty(step.params)) parts.push(field('Parameters', pre(pretty(step.params))));
    const body = responseBody(step);
    if (body !== undefined) {
      parts.push(field('Actual response', pre(pretty(body))));
    }
    if (step.error && !(seen && seen.has(errorText(step.error)))) {
      parts.push(field('Error', pre(errorText(step.error)), 'reason s-FAILURE'));
    }
    return h('div', { class: 'step' }, parts);
  }

  function logLines(entries, cap) {
    const box = h('div', { class: 'loglines' });
    entries.slice(0, cap).forEach((e) => box.append(h('div', { class: 'logline' },
      h('span', { class: 't', text: String(e[0]).slice(11, 23) }),
      h('span', { class: `lv-${e[1]}`, text: e[1] }),
      h('span', { class: 'm', text: e[2] }))));
    if (entries.length > cap) box.append(h('div', { class: 'note', text: `Showing the first ${cap} of ${entries.length} lines; see the Run log tab.` }));
    return box;
  }

  function logSections(t) {
    const out = [], reason = reasonText(t);
    if (reason) out.push(field(t.status === 'SKIPPED' || t.status === 'DISCOVERED' ? 'Note' : 'Reason', pre(reason), `reason s-${t.status}`));
    out.push(field('API', h('div', { class: 'value', text: t.method || t.id })));
    const attempts = t.attempts || [];
    const last = attempts[attempts.length - 1];
    // The reason box already says this; do not repeat it inside the step that produced it.
    const seen = new Set(last ? [...(last.error ? [errorText(last.error)] : []), ...(last.cleanup_errors || []).map(errorText)] : []);
    attempts.forEach((a, i) => {
      if (attempts.length > 1) out.push(h('div', { class: 'attempt' }, `Attempt ${a.number || i + 1} of ${attempts.length} `, badge(a.status)));
      const steps = a.steps || [];
      steps.slice(0, STEP_LIMIT).forEach((s) => out.push(stepView(s, a === last ? seen : null)));
      if (steps.length > STEP_LIMIT) out.push(h('div', { class: 'note', text: `Showing the first ${STEP_LIMIT} of ${steps.length} steps; the JSON report has all of them.` }));
      if (!isEmpty(a.metrics)) out.push(field('Metrics', pre(pretty(a.metrics))));
    });
    const info = [t.id, t.type === 'unknown' ? '' : t.type, ...t.requirements.filter((r) => r !== t.method)].filter(Boolean).join(' · ');
    out.push(field('Test', h('div', { class: 'value', text: info })));
    const lines = byTest.get(t.n - 1);
    if (lines && lines.length) {
      let shown = null;
      const toggle = h('button', { type: 'button', class: 'btn', text: `Show debug log (${lines.length} lines)` });
      toggle.addEventListener('click', (event) => {
        event.stopPropagation();
        if (shown) { shown.remove(); shown = null; toggle.textContent = `Show debug log (${lines.length} lines)`; return; }
        shown = logLines(lines, LOG_PAGE);
        toggle.after(shown);
        toggle.textContent = 'Hide debug log';
      });
      out.push(h('div', { class: 'field' }, toggle));
    }
    return out;
  }

  function logBox(t) {
    const box = h('div', { class: 'log collapsed' }, h('div', null, logSections(t)));
    const toggle = h('button', { type: 'button', class: 'more', 'aria-expanded': 'false', text: 'Click to expand' });
    box.set = (open) => {
      box.classList.toggle('collapsed', !open);
      toggle.textContent = open ? 'Click to collapse' : 'Click to expand';
      toggle.setAttribute('aria-expanded', String(open));
      if (!open && state.expandAll) {
        state.expandAll = false;
        updateExpandToggle();
      }
    };
    toggle.addEventListener('click', (event) => { event.stopPropagation(); box.set(box.classList.contains('collapsed')); });
    box.addEventListener('click', () => { if (box.classList.contains('collapsed')) box.set(true); });
    box.append(toggle);
    box.set(state.expandAll);
    return box;
  }

  function row(t) {
    return h('tr', { class: `row s-${t.status}` },
      h('td', { class: 'num', text: String(t.n) }),
      h('td', { class: 'method' }, h('div', { class: 'method-name', text: t.label || t.id }), t.label ? h('div', { class: 'sub', text: t.id }) : null),
      h('td', { class: 'desc' }, h('div', { text: t.description || t.name || '' }), (t.tags || []).length ? h('div', { class: 'chips' }, t.tags.map((tag) => h('span', { class: 'chip', text: tag }))) : null),
      h('td', { class: 'status' }, badge(t.status), h('div', { class: 'sub', text: duration(t.duration_ms) }), t.flaky ? h('div', { class: 'flaky', text: 'flaky' }) : null),
      h('td', { class: 'logcell' }, logBox(t)));
  }

  function searchText(t) {
    if (t.search === undefined) {
      const bits = [t.id, t.name, t.description, t.label, t.module, t.status, ...(t.tags || []), ...(t.requirements || []), t.skip_reason || ''];
      (t.attempts || []).forEach((a) => {
        if (a.error) bits.push(errorText(a.error));
        (a.steps || []).slice(0, STEP_LIMIT).forEach((s) => {
          bits.push(s.method || '', s.event || '', s.task || '', (s.command || []).join(' '));
          if (!isEmpty(s.params)) bits.push(pretty(s.params));
          const body = responseBody(s);
          if (body !== undefined) bits.push(pretty(body));
          if (s.error) bits.push(errorText(s.error));
        });
      });
      t.search = bits.join('\n').toLowerCase();
    }
    return t.search;
  }
  const matches = (t) => (!state.status || t.status === state.status) && (!state.module || t.module === state.module) &&
    (!state.type || t.type === state.type) && (!state.tag || (t.tags || []).includes(state.tag)) &&
    (!state.q || searchText(t).includes(state.q));

  function more() {
    const end = Math.min(view.length, rendered + PAGE_SIZE), frag = document.createDocumentFragment();
    for (; rendered < end; rendered++) frag.append(row(view[rendered]));
    tbody.append(frag);
    const left = view.length - rendered;
    moreBtn.hidden = left <= 0;
    moreBtn.textContent = `Show ${Math.min(PAGE_SIZE, left)} more (${left} remaining)`;
    emptyEl.hidden = view.length > 0;
  }
  function refresh() {
    view = TESTS.filter(matches);
    rendered = 0;
    tbody.replaceChildren();
    more();
    if (state.expandAll) while (rendered < view.length) more();
    countEl.textContent = `Showing ${view.length} of ${TESTS.length} results`;
    for (const card of cardsEl.children) card.setAttribute('aria-pressed', String((card.dataset.status || '') === (state.status || '')));
  }
  function clearFilters() {
    Object.assign(state, { status: null, module: '', type: '', tag: '', q: '' });
    searchEl.value = '';
    Object.keys(selects).forEach((key) => { selects[key].value = ''; });
    refresh();
  }

  function select(key, allLabel, entries) {
    const el = h('select', { 'aria-label': allLabel }, h('option', { value: '', text: allLabel }),
      entries.map(([value, n]) => h('option', { value, text: `${value} (${n})` })));
    el.addEventListener('change', () => { state[key] = el.value; refresh(); });
    selects[key] = el;
    return el;
  }
  function tally(pick) {
    const map = new Map();
    TESTS.forEach((t) => pick(t).forEach((value) => map.set(value, (map.get(value) || 0) + 1)));
    return [...map.entries()].sort((a, b) => a[0].toLowerCase().localeCompare(b[0].toLowerCase()));
  }

  function resultsPanel() {
    cardsEl = h('div', { class: 'cards', role: 'group', 'aria-label': 'Filter by status' });
    [['', 'Total', TESTS.length, null], ...STATUSES.filter((s) => s !== 'DISCOVERED' || counts.DISCOVERED)
      .map((s) => [s, LABELS[s], counts[s], s])].forEach(([value, label, n, status]) => {
      const card = h('button', { type: 'button', class: `card${status ? ` s-${status}` : ''}`, 'aria-pressed': 'false' },
        h('span', { class: 'label', text: label }), h('span', { class: 'count', text: String(n) }));
      card.dataset.status = value;
      card.addEventListener('click', () => { state.status = value && state.status !== value ? value : null; refresh(); });
      cardsEl.append(card);
    });
    searchEl = h('input', { type: 'search', placeholder: 'Search API, description or log…', 'aria-label': 'Search' });
    let timer = null;
    searchEl.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => { state.q = searchEl.value.trim().toLowerCase(); refresh(); }, 150); });
    const modules = tally((t) => [t.module]), types = tally((t) => [t.type]), tags = tally((t) => t.tags || []);
    expandToggle = h('button', {
      type: 'button', class: 'btn', 'aria-label': 'Expand all', 'aria-pressed': 'false',
      title: 'Toggle expansion of all filtered result logs',
      onclick: () => {
        const open = !state.expandAll;
        state.expandAll = open;
        if (open) while (rendered < view.length) more();
        tbody.querySelectorAll('.log').forEach((box) => box.set(open));
        updateExpandToggle();
      }
    });
    updateExpandToggle();
    countEl = h('span', { class: 'count-label' });
    const toolbar = h('div', { class: 'toolbar' },
      h('label', { text: 'Module' }), select('module', `All modules (${TESTS.length})`, modules),
      types.length > 1 ? select('type', 'All types', types) : null,
      tags.length ? select('tag', 'All tags', tags) : null,
      searchEl,
      expandToggle,
      h('button', { type: 'button', class: 'btn', text: 'Clear filters', onclick: clearFilters }),
      h('span', { class: 'spacer' }), countEl);
    tbody = h('tbody');
    emptyEl = h('div', { class: 'empty', text: 'No results match the current filters.', hidden: true });
    moreBtn = h('button', { type: 'button', class: 'btn', onclick: more });
    const table = h('table', null,
      h('colgroup', null, h('col', { class: 'col-num' }), h('col', { class: 'col-method' }), h('col', { class: 'col-desc' }), h('col', { class: 'col-status' }), h('col')),
      h('thead', null, h('tr', null, h('th', { text: 'SL NO' }), h('th', { text: 'API' }), h('th', { class: 'desc', text: 'Description' }), h('th', { text: 'Status' }), h('th', { text: 'Log' }))),
      tbody);
    return h('section', null, cardsEl, toolbar, h('div', { class: 'table-wrap' }, table, emptyEl),
      h('div', { style: 'margin:12px 0;text-align:center' }, moreBtn));
  }

  function fact(label, value) {
    return value == null || value === '' ? [] : [h('dt', { text: label }), h('dd', { text: String(value) })];
  }
  function runPanel() {
    const facts = [].concat(
      fact('Run ID', RUN.run_id), fact('Suite', RUN.suite), fact('Runner', RUN.runner), fact('Status', RUN.status),
      fact('Exit code', RUN.exit_code), fact('Started', RUN.started_at && when(RUN.started_at)),
      fact('Finished', RUN.finished_at && when(RUN.finished_at)), fact('Duration', duration(RUN.duration_ms)),
      fact('Dry run', RUN.dry_run), fact('Framework version', RUN.framework_version), fact('Report version', RUN.report_version),
      fact('JSON report', RUN.report_path), fact('Debug log', RUN.log_path), fact('Debug log in this page', RUN.log_note));
    const root = h('section', null, h('div', { class: 'panel' }, h('h2', { text: 'Run' }), h('dl', { class: 'facts' }, facts)));
    if (RUN.error) root.append(h('div', { class: 'panel' }, h('h2', { text: 'Run error' }), pre(errorText(RUN.error))));
    if ((RUN.cleanup_errors || []).length) root.append(h('div', { class: 'panel' }, h('h2', { text: 'Cleanup problems' }), pre(RUN.cleanup_errors.map(errorText).join('\n\n'))));
    if (!isEmpty(RUN.metadata)) root.append(h('div', { class: 'panel' }, h('h2', { text: 'Metadata' }), pre(pretty(RUN.metadata))));
    if ((RUN.startup || []).length) {
      root.append(h('div', { class: 'panel' }, h('h2', { text: 'Startup' }), RUN.startup.map((item) => h('details', null,
        h('summary', null, `${item.phase || 'step'}${item.step ? ` · ${item.step}` : ''} `, item.status ? badge(item.status) : null),
        pre(pretty(item))))));
    }
    if ((RUN.suite_steps || []).length) {
      root.append(h('div', { class: 'panel log' }, h('h2', { text: 'Suite setup / cleanup steps' }), RUN.suite_steps.map((step) => stepView(step))));
    }
    return root;
  }

  function logPanel() {
    const level = h('select', { 'aria-label': 'Log level' }, h('option', { value: '', text: 'All levels' }),
      [['INFO', 'INFO and above'], ['WARNING', 'WARNING and above'], ['ERROR', 'ERROR only']].map(([v, text]) => h('option', { value: v, text })));
    const query = h('input', { type: 'search', placeholder: 'Search the log…', 'aria-label': 'Search the log' });
    const info = h('span', { class: 'count-label' }), holder = h('div', { class: 'logview' }), btn = h('button', { type: 'button', class: 'btn' });
    const rank = { DEBUG: 0, INFO: 1, WARNING: 2, ERROR: 3, CRITICAL: 3 };
    let list = [], shown = 0, timer = null;
    function page() {
      const frag = document.createDocumentFragment(), end = Math.min(list.length, shown + LOG_PAGE);
      for (; shown < end; shown++) {
        const e = list[shown], test = e[3] >= 0 ? TESTS[e[3]] : null;
        frag.append(h('div', { class: 'logline' }, h('span', { class: 't', text: String(e[0]).slice(11, 23) }), h('span', { class: `lv-${e[1]}`, text: e[1] }),
          h('span', { class: 'm', text: (test ? `[${test.id}] ` : '') + e[2] })));
      }
      holder.append(frag);
      btn.hidden = shown >= list.length;
      btn.textContent = `Show ${Math.min(LOG_PAGE, list.length - shown)} more lines`;
    }
    function apply() {
      const min = level.value ? rank[level.value] : -1, q = query.value.trim().toLowerCase();
      list = LOG.entries.filter((e) => (rank[e[1]] ?? 0) >= min && (!q || e[2].toLowerCase().includes(q) || (e[3] >= 0 && TESTS[e[3]].id.toLowerCase().includes(q))));
      shown = 0;
      holder.replaceChildren();
      info.textContent = `${list.length} of ${LOG.entries.length} lines`;
      page();
    }
    level.addEventListener('change', apply);
    query.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(apply, 200); });
    btn.addEventListener('click', page);
    apply();
    return h('section', null, h('div', { class: 'toolbar' }, h('label', { text: 'Level' }), level, query, h('span', { class: 'spacer' }), info),
      holder, h('div', { style: 'margin:12px 0;text-align:center' }, btn),
      LOG.truncated ? h('p', { class: 'note', text: LOG.note || 'The log was shortened to fit this page.' }) : null);
  }

  function build() {
    const app = document.getElementById('app');
    const parts = [RUN.runner, RUN.started_at ? `Started ${when(RUN.started_at)}` : '',
      RUN.finished_at ? `Finished ${when(RUN.finished_at)}` : '', RUN.duration_ms != null ? `Duration ${duration(RUN.duration_ms)}` : '',
      `${TESTS.length} test${TESTS.length === 1 ? '' : 's'}`].filter(Boolean);
    app.append(h('div', { class: 'page' },
      h('h1', { text: 'Firebolt Certification Report' }),
      RUN.suite ? h('p', { class: 'suite', text: RUN.suite }) : null,
      h('p', { class: 'meta' }, `${parts.join(' · ')} · Overall `, h('span', { class: `badge s-${RUN.status}`, text: OVERALL[RUN.status] || RUN.status })),
      RUN.error ? h('div', { class: 'banner s-FAILURE' }, h('strong', { text: 'Run failure: ' }), errorText(RUN.error)) : null,
      RUN.dry_run ? h('div', { class: 'banner s-DISCOVERED' }, h('strong', { text: 'Dry run: ' }), 'cases were validated only; nothing was sent to the device.') : null,
      (() => {
        const panels = [['Results', resultsPanel()], ['Run details', runPanel()]];
        if (LOG && LOG.entries.length) panels.push(['Run log', null]);
        const tabs = h('div', { class: 'tabs', role: 'tablist' }), body = h('div'), mounted = {};
        const show = (name) => {
          [...tabs.children].forEach((b) => b.setAttribute('aria-selected', String(b.dataset.name === name)));
          body.replaceChildren(mounted[name] || (mounted[name] = name === 'Run log' ? logPanel() : panels.find((p) => p[0] === name)[1]));
        };
        panels.forEach(([name]) => {
          const tab = h('button', { type: 'button', role: 'tab', class: 'tab', text: name, 'aria-selected': 'false' });
          tab.dataset.name = name;
          tab.addEventListener('click', () => show(name));
          tabs.append(tab);
        });
        refresh();
        show('Results');
        return h('div', null, tabs, body);
      })()));
  }
  build();
})();
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>__STYLE__</style>
</head>
<body>
<div id="app"></div>
<noscript><p style="padding:24px">This report needs JavaScript. The same results are in the JSON report.</p></noscript>
<script id="report-data" type="application/json">__DATA__</script>
<script>__SCRIPT__</script>
</body>
</html>
"""
