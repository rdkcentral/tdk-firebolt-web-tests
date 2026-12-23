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

"""FileName: diagnostics.py

Purpose: Configures run-scoped terminal and rotating debug logs without modifying application logging.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .reporting import Redactor

_LOGGER: ContextVar[logging.Logger | None] = ContextVar("firebolt_cert_logger", default=None)


def log_details(value):
    """FunctionName: log_details
    Description: Recursively removes correlation IDs from structured log details.
    Parameters: value: details value to sanitize.
    Returns: A sanitized copy for logging.
    Used by: DebugFormatter.format and ConsoleFormatter.format."""
    if isinstance(value, dict):
        return {key: log_details(item) for key, item in value.items() if key != "correlation_id"}
    if isinstance(value, (list, tuple)):
        return [log_details(item) for item in value]
    return value


class DebugFormatter(logging.Formatter):
    """FunctionName: DebugFormatter
    Description: Formats run log records with UTC timestamps, run ID, redacted details, and tracebacks.
    Parameters: run_id, redactor, and whether to include tracebacks.
    Returns: DebugFormatter instance.
    Used by: run_logging."""
    def __init__(self, run_id: str, redactor: Redactor, include_traceback: bool):
        """FunctionName: __init__
        Description: Stores run identity, redactor, and traceback policy for debug formatting.
        Parameters: run_id: log run identifier; redactor: value sanitizer; include_traceback: traceback flag.
        Returns: None.
        Used by: run_logging."""
        super().__init__()
        self.run_id, self.redactor, self.include_traceback = run_id, redactor, include_traceback

    def format(self, record: logging.LogRecord) -> str:
        """FunctionName: format
        Description: Produces a redacted, timestamped debug entry with configured traceback details.
        Parameters: record: logging record to format.
        Returns: Formatted log entry string.
        Used by: the logging handler configured by run_logging."""
        data = {"message": record.getMessage(), "details": log_details(getattr(record, "details", {}))}
        if record.exc_info and self.include_traceback:
            data["traceback"] = "".join(traceback.format_exception(*record.exc_info))
        clean = self.redactor.redact(data)
        timestamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
        line = f"{timestamp} {record.levelname:<7} run={self.run_id} {clean['message']}"
        if clean["details"]:
            line += " " + json.dumps(clean["details"], ensure_ascii=True, default=str)
        if "traceback" in clean:
            line += "\n" + clean["traceback"].rstrip()
        return line


class DebugFileHandler(RotatingFileHandler):
    """FunctionName: DebugFileHandler
    Description: Rotates debug logs and raises write errors instead of printing unsafe record arguments.
    Parameters: standard RotatingFileHandler construction arguments.
    Returns: DebugFileHandler instance.
    Used by: run_logging."""
    def handleError(self, record: logging.LogRecord) -> None:
        # The standard handler can swallow write failures and print unredacted arguments.
        """FunctionName: handleError
        Description: Raises a sanitized error when writing a debug log fails.
        Parameters: record: logging record whose write failed.
        Returns: None; raises OSError.
        Used by: Python logging when this handler encounters a write failure."""
        raise OSError("Unable to write the Firebolt certification framework debug log") from sys.exc_info()[1]


RESET, DIM, BOLD = "\033[0m", "\033[2m", "\033[1m"
COLORS = {"red": "\033[31m", "yellow": "\033[33m", "green": "\033[32m"}
TAGS = {logging.DEBUG: "debug", logging.INFO: "info", logging.WARNING: "warn", logging.ERROR: "error",
        logging.CRITICAL: "error"}
TONES = {"good": "green", "bad": "red"}


def supports_color(stream) -> bool:
    """FunctionName: supports_color
    Description: Determines whether a stream is a terminal that permits ANSI colors.
    Parameters: stream: output stream to inspect.
    Returns: True when color output is supported.
    Used by: provisioning_line and run_logging."""
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty()) and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def section_title(title: str, width: int | None = None) -> str:
    """FunctionName: section_title
    Description: Centers a provisioning section title within the requested or terminal width.
    Parameters: title: heading text; width: optional output width.
    Returns: Decorated heading string.
    Used by: provisioning_line, host_services, and provision."""
    width = shutil.get_terminal_size().columns if width is None else width
    return f" {title} ".center(max(width, len(title) + 4), "=")


def provisioning_line(text: str, stream) -> str:
    """FunctionName: provisioning_line
    Description: Colors provisioning headings and explicit statuses, but not redirected output.
    Parameters: text: output line; stream: destination stream used to detect color support.
    Returns: Original or ANSI-styled line.
    Used by: pytest_plugin and tests/test_logging.py."""
    heading = text.startswith("=") and text.endswith("=")
    if heading:
        text = section_title(text.strip("= "), getattr(stream, "width", None))
    if not supports_color(stream):
        return text
    if text.startswith("Status: ERROR"):
        style = COLORS["red"]
    elif text.startswith(("Note:", "Status: WARNING")):
        style = COLORS["yellow"]
    elif text.startswith("Status: SUCCESS"):
        style = COLORS["green"]
    elif heading:
        style = BOLD
    else:
        return text
    return f"{style}{text}{RESET}"


class ConsoleFormatter(logging.Formatter):
    """FunctionName: ConsoleFormatter
    Description: Formats concise local-time console records with optional color and redacted details.
    Parameters: redactor, color support flag, and whether to show details.
    Returns: ConsoleFormatter instance.
    Used by: run_logging.
    Console output uses one readable line per event without run IDs or JSON; detailed bodies and
    tracebacks appear only when configured for DEBUG, and color requires terminal support."""

    PREFIX = 17  # width of "12:32:49 error   " for continuation lines

    def __init__(self, redactor: Redactor, color: bool, show_details: bool):
        """FunctionName: __init__
        Description: Stores redaction, color, and detail-display settings for console formatting.
        Parameters: redactor: value sanitizer; color: whether to style output; show_details: detail flag.
        Returns: None.
        Used by: run_logging."""
        super().__init__()
        self.redactor, self.color, self.show_details = redactor, color, show_details

    def paint(self, text: str, *styles: str) -> str:
        """FunctionName: paint
        Description: Wraps text in ANSI styles when console color is enabled.
        Parameters: text to style and zero or more ANSI style sequences.
        Returns: Styled or unchanged text.
        Used by: ConsoleFormatter.format."""
        return "".join(styles) + text + RESET if self.color and styles else text

    def format(self, record: logging.LogRecord) -> str:
        """FunctionName: format
        Description: Renders a concise, redacted console entry with optional details and traceback.
        Parameters: record: logging record to format.
        Returns: Formatted console text.
        Used by: the console handlers configured by run_logging."""
        details = getattr(record, "details", {})
        data = {"message": record.getMessage(), "details": log_details(details) if self.show_details else {}}
        if record.exc_info and self.show_details:
            data["traceback"] = "".join(traceback.format_exception(*record.exc_info))
        clean = self.redactor.redact(data)
        colour = COLORS.get(TONES.get(details.get("tone", ""), "")) or (
            COLORS["yellow"] if record.levelno == logging.WARNING
            else COLORS["red"] if record.levelno >= logging.ERROR else "")
        stamp = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        first, *rest = clean["message"].split("\n")
        # `tag` replaces the level word for case results (SUCCESS, FAILURE, ...), which carry their own meaning.
        tag = self.paint(f"{details.get('tag') or TAGS.get(record.levelno, 'info'):<7}", colour)
        lines = [f"{self.paint(stamp, DIM)} {tag} {self.paint(first, colour)}"]
        lines += [" " * self.PREFIX + self.paint(line, colour) for line in rest]
        if clean["details"]:
            lines.append(" " * self.PREFIX + self.paint(json.dumps(clean["details"], ensure_ascii=True, default=str),
                                                         DIM))
        if "traceback" in clean:
            lines.append(self.paint(clean["traceback"].rstrip(), DIM))
        return "\n".join(lines)


class ConsoleFilter(logging.Filter):
    """FunctionName: ConsoleFilter
    Description: Filters out records marked for debug-file output only.
    Parameters: standard logging.Filter construction arguments.
    Returns: ConsoleFilter instance.
    Used by: run_logging."""

    def filter(self, record: logging.LogRecord) -> bool:
        """FunctionName: filter
        Description: Allows records unless they explicitly disable console output.
        Parameters: record: logging record to check.
        Returns: True if the record is eligible for console output.
        Used by: Python logging on the console handler configured by run_logging."""
        return getattr(record, "console", True)


TDK_EVENTS = {"suite_start", "setup_end", "case_start", "step_evidence", "case_end"}


def describe_check(rule: dict, root: str = "The response") -> str:
    """Describe an assertion for TDK output without changing its validation rules."""
    path, operation = rule.get("path", ""), rule.get("op", "")
    if path == "/result" and root == "The response":
        subject = "The result"
    elif path:
        subject = f"The value at {path}"
        if root != "The response":
            subject += f" in {root[0].lower() + root[1:]}"
    else:
        subject = root
    expected = rule.get("value")
    value = json.dumps(expected, ensure_ascii=True)
    if operation == "type":
        types = {"boolean": "a boolean value", "integer": "an integer value",
                 "number": "a number", "string": "a string value", "object": "an object",
                 "array": "an array", "null": "null"}
        check = "be " + types.get(expected, f"of type {value}")
    elif operation == "each" and isinstance(expected, list):
        item = "Each item in " + subject[0].lower() + subject[1:]
        return f"{subject} should be an array. " + " ".join(
            describe_check(child, item) for child in expected)
    elif operation == "range" and isinstance(expected, list) and len(expected) == 2:
        check = f"be between {json.dumps(expected[0])} and {json.dumps(expected[1])}, inclusive"
    elif operation == "approx":
        check = f"be within {json.dumps(rule.get('tolerance'))} of {value}"
    elif operation == "in_set":
        sets = {"iso639_2b": "a valid ISO 639-2/B language code",
                "iso3166_alpha2_or_empty": "a valid ISO 3166-1 alpha-2 country code or an empty string"}
        check = "be " + sets.get(expected, f"a valid value from {value}")
    elif operation == "display_size":
        check = "have positive integer width and height, with a TV connected"
    elif operation == "network_statistics":
        check = "contain network statistics with valid integer or null measurements and valid numeric ranges"
    else:
        checks = {
            "eq": f"equal {value}", "ne": f"not equal {value}",
            "exists": "exist", "not_exists": "be absent",
            "contains": f"contain {value}", "matches": f"match the pattern {value}",
            "lt": f"be less than {value}", "le": f"be less than or equal to {value}",
            "gt": f"be greater than {value}", "ge": f"be greater than or equal to {value}",
            "in": f"be one of {value}",
        }
        check = checks.get(operation, f"satisfy the {operation} check with expected value {value}")
    return f"{subject} should {check}."


class TDKConsoleFormatter(ConsoleFormatter):
    """Render case headings, API evidence, and one final status per TDK testcase."""

    BORDER = "#" + "=" * 78 + "#"

    def format(self, record: logging.LogRecord) -> str:
        details = getattr(record, "details", {})
        event = details.get("log_event")
        if event not in TDK_EVENTS:
            return super().format(record)
        details = self.redactor.redact(log_details(details))
        if event == "suite_start":
            return "\n#---------------------------- Suite setup ----------------------------#"
        if event == "setup_end":
            return "\n".join([
                f"\n#--------- [Pre-requisite Status] : {details['status']} ----------#",
                f"\nPlugin Pre-requisite Status: {details['status']}",
            ])
        if event == "case_start":
            return "\n" + "\n".join([
                self.BORDER,
                f"TEST CASE NAME  : {details['test_id']}",
                f"DESCRIPTION     : {details['test_name']}",
                self.BORDER,
            ])
        if event == "case_end":
            lines = []
            if details.get("reason"):
                lines.append(f"REASON          : {details['reason']}")
            if details.get("flaky"):
                lines.append(f"RETRIES         : Passed on attempt {details['attempts']}")
            lines.append(f"##--------- [TEST EXECUTION STATUS] : {details['status']} ----------##\n")
            return "\n".join(lines)
        evidence = details["evidence"]
        lines = []
        for key, label in (("method", "API NAME"), ("task", "TASK"), ("event", "EVENT"),
                           ("params", "INPUT PARAMETER")):
            if key in evidence:
                lines.append(f"{label:<16}: {json.dumps(evidence[key], ensure_ascii=True, default=str)}")
        if details.get("assertions"):
            lines.append("EXPECTED CHECKS : " + " ".join(
                describe_check(rule) for rule in details["assertions"]))
        if "response" in evidence:
            response = evidence["response"]
            if isinstance(response, dict):
                response = response.get("body", response)
            lines.append("RESPONSE        :\n" + json.dumps(
                response, indent=2, ensure_ascii=True, default=str))
        lines.append(f"TEST STEP STATUS: {evidence['status']}")
        if evidence.get("error"):
            lines.append(f"ERROR           : {evidence['error']['message']}")
        return "\n".join(lines) + "\n"


class TDKConsoleFilter(ConsoleFilter):
    """Show case/step events without enabling unrelated DEBUG traffic on the console."""

    def __init__(self, console_level: int):
        super().__init__()
        self.console_level = console_level

    def filter(self, record: logging.LogRecord) -> bool:
        return super().filter(record) and (
            record.levelno >= self.console_level
            or getattr(record, "details", {}).get("log_event") in TDK_EVENTS)


class NoticeFilter(logging.Filter):
    """FunctionName: NoticeFilter
    Description: Selects notices hidden by the configured console severity threshold.
    Parameters: standard logging.Filter arguments.
    Returns: NoticeFilter instance.
    Used by: run_logging."""

    def __init__(self, console_level: int):
        """FunctionName: __init__
        Description: Stores the regular console threshold used to select notices.
        Parameters: console_level: configured severity threshold.
        Returns: None.
        Used by: run_logging."""
        super().__init__()
        self.console_level = console_level

    def filter(self, record: logging.LogRecord) -> bool:
        """FunctionName: filter
        Description: Allows visible notices below the normal console severity threshold.
        Parameters: record: logging record to check.
        Returns: True for a notice needing its separate console handler.
        Used by: Python logging on the notices handler configured by run_logging."""
        return bool(getattr(record, "notice", False)) and record.levelno < self.console_level \
            and getattr(record, "console", True)


@contextmanager
def run_logging(config: dict, run_id: str, stream=None, *, show_notices: bool = True,
                style: str = "compact"):
    """FunctionName: run_logging
    Description: Context manager configuring run-specific file, console, and notice log handlers.
    Parameters: config, run_id, optional stream, notice visibility, and compact or TDK console style.
    Returns: Yields the debug-log path and restores logging state on exit.
    Used by: runner.run_async, pytest_plugin, and tests."""
    if style not in ("compact", "tdk"):
        raise ValueError("Log style must be compact or tdk")
    path = Path(config["firebolt_report_directory"]) / f"{run_id}.debug.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    redactor = Redactor(config)
    logger = logging.Logger(f"firebolt_cert.run.{run_id}", level=logging.DEBUG)
    logger.propagate = False
    file_handler = DebugFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(DebugFormatter(run_id, redactor, include_traceback=True))
    out = stream or sys.stderr
    formatter_type = TDKConsoleFormatter if style == "tdk" else ConsoleFormatter
    formatter = formatter_type(redactor, supports_color(out), show_details=config["log_level"] == "DEBUG")
    console = logging.StreamHandler(out)
    console.setLevel(config["log_level"])
    console_level = console.level
    console.setFormatter(formatter)
    if style == "tdk":
        console.setLevel(logging.DEBUG)
        console.addFilter(TDKConsoleFilter(console_level))
    else:
        console.addFilter(ConsoleFilter())
    notices = logging.StreamHandler(out)
    notices.setLevel(logging.INFO)
    notices.setFormatter(formatter)
    notices.addFilter(NoticeFilter(console_level))
    for handler in (file_handler, console, notices):
        if handler is notices and not show_notices:
            continue
        logger.addHandler(handler)
    token = _LOGGER.set(logger)
    try:
        yield path
    finally:
        _LOGGER.reset(token)
        for handler in (file_handler, console, notices):
            logger.removeHandler(handler)
            handler.close()


def log(level: int, message: str, *, exc_info: bool = False, notice: bool = False, console: bool = True,
        **details) -> None:
    """FunctionName: log
        Description: Writes an event to the active run logger or package logger when no run is active.
        Parameters: level and message; exc_info adds traceback; notice forces visibility; console=False keeps
            the record in the debug file only; remaining keyword arguments are structured details.
        Returns: None.
        Used by: runner, session, transport, host_services, provision, and reporting."""
    logger = _LOGGER.get()
    if logger is not None:
        logger.log(level, message, extra={"details": details, "notice": notice, "console": console},
                   exc_info=exc_info)
    else:
        logging.getLogger("firebolt_cert").log(level, message)
