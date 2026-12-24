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

"""FileName: runner.py

Purpose: Executes selected certification cases and persists their run reports.

Used by:
    pytest_plugin: Context, apply_outcome, execute_case, new_report,
                   validate_selection.
    fireboltcertificationlib: run.
    tests: runner and integration tests exercise run/run_async and Context."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import statistics
import time
import uuid
from pathlib import Path
from typing import Any, TextIO

from .definitions import LOG_LEVELS, load_config, load_suite, substitute, validate_steps
from .diagnostics import log, run_logging
from .reporting import SENSITIVE_KEYS, Redactor, attempt_failure, error_details, finish, timestamp
from .session import DeviceSession
from .transport import Device, FireboltClient, ProtocolError, ready
from .validation import MISSING, api_result, assertions, pointer, ssh_reference, unwrap


class Context:
    """FunctionName: Context
    Description: Holds per-suite or per-case state and executes suite steps.
    Parameters: config, firebolt_webapp client, device, variables, and optional case metadata.
    Returns: Context instance.
    Used by: execute_case, _execute_run, pytest_plugin, and tests/test_runner.py."""
    def __init__(self, config: dict, firebolt: FireboltClient, device: Device,
                 variables: dict, test_id: str = "suite", attempt: int = 0):
        """FunctionName: __init__
        Description: Initializes case state, variable copies, listeners, and redaction settings.
        Parameters: config, firebolt, device, variables, test_id, and attempt.
        Returns: None.
        Used by: execute_case, _execute_run, and tests/test_runner.py."""
        self.config, self.firebolt, self.device = config, firebolt, device
        self.variables = copy.deepcopy(variables)
        self.listeners: dict[str, str] = {}
        self.consumed: dict[str, list] = {}
        self.test_id, self.attempt = test_id, attempt
        self.primary_app_id = config["firebolt_cert_app_id"]
        self.hidden_methods = {Redactor.method_name(method) for method in config.get("redact_methods", [])}
        self.hidden_keys = frozenset(key.lower() for key in (*SENSITIVE_KEYS, *config.get("redact_keys", [])))

    def reveals(self, step: dict) -> bool:
        """FunctionName: reveals
        Description: Checks whether failure messages may reveal values for this step.
        Parameters: step: the step whose method sensitivity is checked.
        Returns: True if the method is not configured as sensitive.
        Used by: step and wait_event."""
        return Redactor.method_name(step.get("method", "")) not in self.hidden_methods

    async def step(self, original: dict, records: list, phase: str, iteration: int = 0) -> dict:
        """FunctionName: step
        Description: Substitutes, validates, executes, and records one suite step.
        Parameters: original step, evidence records, phase name, and optional iteration number.
        Returns: The completed step record.
        Used by: steps and cleanup."""
        record = {"op": original["op"], "name": original.get("name", original["op"]),
                  "phase": phase, "iteration": iteration, "status": "FAILURE"}
        records.append(record)
        started = time.monotonic()
        identity = {"test_id": self.test_id, "attempt": self.attempt, "phase": phase,
                    "iteration": iteration, "step": record["name"], "op": original["op"]}
        log(logging.DEBUG, "Step started", **identity, method=original.get("method", ""))
        step = original
        try:
            step = substitute(original, self.variables)
            validate_steps([step])
            operation = step["op"]
            record.update({key: step[key] for key in
                           ("method", "task", "event", "params", "firebolt_cert_app_id", "command", "output") if key in step})
            timeout = step.get("timeout_seconds", self.config["request_timeout_seconds"])
            if operation == "sleep" and "timeout_seconds" not in step:
                timeout = max(timeout, step["seconds"] + 1)
            if operation == "launch_app" and "timeout_seconds" not in step:
                timeout = self.config["startup_timeout_seconds"] + self.config["request_timeout_seconds"] + 1
            log(logging.DEBUG, "Step configuration", **identity, timeout_seconds=timeout,
                method=step.get("method", ""), params=step.get("params", {}),
                assertion_count=len(step.get("assertions", [])), captures=list(step.get("save", {})))
            async with asyncio.timeout(timeout + (1 + step.get("quiet_seconds", 0) if operation == "wait_event" else 0)):
                response = await self.execute(step, record, timeout)
                assertions(response, step.get("assertions", []), self.reveals(step), self.hidden_keys)
                log(logging.DEBUG, "Step assertions passed", **identity,
                    assertion_count=len(step.get("assertions", [])))
                for name, path in step.get("save", {}).items():
                    value = pointer(response, path)
                    if value is MISSING:
                        raise AssertionError(f"Cannot save missing response path: {path}")
                    self.variables[name] = copy.deepcopy(value)
            record["status"] = "SUCCESS"
            return record
        except Exception as error:
            record["status"] = "FAILURE"
            record["error"] = error_details(error)
            log(logging.DEBUG, "Step failed", **identity, status=record["status"],
                error=record["error"], exc_info=True)
            raise
        except asyncio.CancelledError:
            record["error"] = {"type": "CancelledError", "message": "Step cancelled by run/case deadline"}
            log(logging.DEBUG, "Step cancelled", **identity, error=record["error"])
            raise
        finally:
            record["duration_ms"] = (time.monotonic() - started) * 1000
            log(logging.DEBUG, "Step evidence", **identity, log_event="step_evidence", evidence=record,
                assertions=step.get("assertions", []))
            log(logging.DEBUG, "Step finished", **identity, status=record["status"],
                duration_ms=round(record["duration_ms"], 3))

    async def execute(self, step: dict, record: dict, timeout: float) -> Any:
        """FunctionName: execute
        Description: Dispatches one validated operation to the device or Firebolt transport.
        Parameters: step: operation definition; record: evidence record; timeout: request limit.
        Returns: Operation response, or None for a sleep operation.
        Used by: step."""
        operation = step["op"]
        if operation == "ssh":
            return await ssh_reference(self.config, step, record)
        if operation == "launch_app":
            record["response"] = []
            app_id = step.get("firebolt_cert_app_id", self.config["firebolt_cert_app_id"])
            await self.firebolt.use_app_id(app_id)
            await self.firebolt.close()
            await ready(self.config, self.device, self.firebolt, record["response"], app_id)
            return record["response"]
        if operation == "sleep":
            await asyncio.sleep(step["seconds"])
            return None
        if operation == "assert":
            record["response"] = step["value"]
            return step["value"]
        if operation == "rdkservice":
            response = await self.device.call(step["method"], step.get("params", {}))
            record["response"] = response
            return response
        if operation == "wait_event":
            return await self.wait_event(step, record, timeout)
        if operation == "call":
            task, params = "callMethod", {"method": step["method"], "methodParams": step.get("params", {})}
        elif operation == "register_event":
            task, params = "registerEvent", {"event": step["event"], "params": step.get("params", {})}
        elif operation == "clear_event":
            task, params = "clearEventHandler", {"event": step["listener"]}
        else:
            task, params = step["task"], step.get("params", {})
        reply = await self.firebolt.request(task, params, timeout)
        record["response"] = reply
        response = unwrap(reply["body"])
        if operation == "call":
            api_result(response, step.get("expect_error"))
        else:
            if isinstance(response, dict) and response.get("error") is not None:
                raise AssertionError("Firebolt command returned an error")
            if response is False or isinstance(response, dict) and (
                response.get("success") is False or response.get("status") in ("FAIL", "FAILURE", "ERROR", "BLOCKED")
            ):
                raise AssertionError("Firebolt command reported failure")
            if operation == "register_event":
                if not isinstance(response, dict) or not response.get("eventListenerId"):
                    raise AssertionError("Firebolt returned no event listener ID")
                self.listeners[response["eventListenerId"]] = step["event"]
                log(logging.DEBUG, "Event listener registered", test_id=self.test_id,
                    event=step["event"], listener=response["eventListenerId"])
                if response.get("eventListenerResponse", {}).get("error") is not None:
                    raise AssertionError("Firebolt event registration failed")
            if operation == "clear_event":
                self.listeners.pop(step["listener"], None)
                self.consumed.pop(step["listener"], None)
                log(logging.DEBUG, "Event listener cleared", test_id=self.test_id, listener=step["listener"])
        return response

    async def wait_event(self, step: dict, record: dict, timeout: float) -> Any:
        """FunctionName: wait_event
        Description: Polls a firebolt_webapp event listener for a new event or a quiet interval.
        Parameters: step: listener and expected event options; record: evidence; timeout: wait limit.
        Returns: The newly received event, or an empty list for a completed quiet interval.
        Used by: execute; recursively checks quiet intervals for expected events."""
        listener = step["listener"]
        if listener not in self.listeners:
            raise ValueError("wait_event requires a listener registered in this test/suite context")
        deadline = time.monotonic() + timeout
        seen = self.consumed.setdefault(listener, [])
        log(logging.DEBUG, "Observing event listener", test_id=self.test_id, listener=listener,
            timeout_seconds=timeout, absent=step.get("absent", False))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if step.get("absent", False):
                    record["response"] = []
                    log(logging.DEBUG, "Event quiet interval completed", listener=listener)
                    return []
                raise AssertionError("Expected event was not received")
            try:
                reply = await self.firebolt.request("getEventResponse",
                                              {"event": listener, "numberOfEvents": 100},
                                              min(remaining, self.config["request_timeout_seconds"]))
            except TimeoutError:
                # A poll cut short by the wait deadline is the deadline outcome, not a transport error.
                if time.monotonic() < deadline:
                    raise
                continue
            response = unwrap(reply["body"])
            rows = api_result(response) if isinstance(response, dict) and "result" in response else response
            rows = rows if isinstance(rows, list) else [rows]
            previously_seen = seen.copy()
            fresh = []
            for row in rows:
                if not isinstance(row, dict) or "timestamp" not in row or "value" not in row:
                    record["response"] = reply
                    raise AssertionError("Unsupported event response; expected Firebolt 2.0 event records")
                if row.get("listenerKey") not in (None, "", listener):
                    record["response"] = reply
                    raise AssertionError("Firebolt returned an event for a different listener")
                if row in previously_seen:
                    previously_seen.remove(row)
                else:
                    fresh.append(row)
            # Firebolt returns the listener's whole history; report only events not consumed by earlier waits.
            record["response"] = {**reply, "body": fresh}
            for row in fresh:
                if step.get("absent", False):
                    raise AssertionError(f"Unexpected event received during quiet interval: {len(fresh)} extra "
                                         f"notification(s), values {json.dumps([item['value'] for item in fresh])}")
                seen.append(copy.deepcopy(row))
                record["received_event"] = row
                log(logging.DEBUG, "New event consumed", test_id=self.test_id, listener=listener, response=row)
                if "quiet_seconds" in step:
                    # Check the value first so a wrong event is reported as such, not as a duplicate.
                    assertions(row, step.get("assertions", []), self.reveals(step), self.hidden_keys)
                    await self.wait_event({"listener": listener, "absent": True}, {}, step["quiet_seconds"])
                return row
            await asyncio.sleep(min(self.config["poll_interval_seconds"],
                                    max(0, deadline - time.monotonic())))

    async def steps(self, steps: list[dict], records: list, phase: str,
                    iteration: int = 0, continue_on_error: bool = False) -> list[dict]:
        """FunctionName: steps
        Description: Executes steps in order, optionally collecting errors and continuing.
        Parameters: steps: definitions; records: evidence list; phase; iteration; continue_on_error.
        Returns: Error details collected when continuing after failures.
        Used by: execute_case and _execute_run; cleanup also uses it for cleanup steps."""
        errors = []
        for step in steps:
            try:
                await self.step(step, records, phase, iteration)
            except Exception as error:
                errors.append(error_details(error))
                if not continue_on_error:
                    raise
        return errors

    async def cleanup(self, steps: list[dict], records: list) -> list[dict]:
        """FunctionName: cleanup
        Description: Runs cleanup steps and unregisters every remaining event listener.
        Parameters: steps: cleanup definitions; records: evidence list.
        Returns: Error details from cleanup steps and listener removal.
        Used by: execute_case and _execute_run."""
        log(logging.DEBUG, "Cleanup started", test_id=self.test_id, attempt=self.attempt,
            steps=len(steps), listeners=len(self.listeners))
        errors = await self.steps(steps, records, "cleanup", continue_on_error=True)
        for listener in list(self.listeners):
            try:
                await self.step({"op": "clear_event", "listener": listener}, records, "listener_cleanup")
            except Exception as error:
                errors.append(error_details(error))
        log(logging.DEBUG, "Cleanup finished", test_id=self.test_id, attempt=self.attempt, errors=errors)
        return errors

    async def restore_firebolt_app(self) -> None:
        """FunctionName: restore_firebolt_app
        Description: Restores the firebolt_webapp client to the configured primary application ID.
        Parameters: none.
        Returns: None.
        Used by: execute_case after each test attempt."""
        await self.firebolt.use_app_id(self.primary_app_id)


async def execute_case(test: dict, config: dict, firebolt: FireboltClient, device: Device,
                       variables: dict) -> dict:
    """FunctionName: execute_case
    Description: Runs a case with setup, iterations, retries, cleanup, and result aggregation.
    Parameters: test definition, config, firebolt_webapp client, device, and suite variables.
    Returns: Case result including attempts, status, and timing.
    Used by: _execute_run and pytest_plugin."""
    result = {key: copy.deepcopy(test[key]) for key in
              ("id", "name", "type", "source", "tags", "requirements") if key in test}
    result.setdefault("type", "functional")
    result["attempts"] = []
    log(logging.DEBUG, "Test case started", log_event="case_start", test_id=test["id"],
        test_name=test.get("name", test["id"]))
    if "skip" in test:
        log(logging.INFO, f"{test['id']}: skipped ({test['skip']})", tag="SKIP",
            log_event="case_end", test_id=test["id"], status="SKIPPED", reason=test["skip"])
        return {**result, "status": "SKIPPED", "skip_reason": test["skip"]}
    started = time.monotonic()
    for index in range(test.get("retries", 0) + 1):
        context = Context(config, firebolt, device, {**variables, **test.get("variables", {})},
                          test_id=test["id"], attempt=index + 1)
        log(logging.DEBUG, "Test attempt started", test_id=test["id"], attempt=index + 1,
            test_type=result["type"], timeout_seconds=test.get("timeout_seconds", 300),
            iterations=test.get("iterations", 1), warmup=test.get("warmup", 0))
        attempt = {"number": index + 1, "status": "SUCCESS", "steps": [], "samples_ms": []}
        result["attempts"].append(attempt)
        attempt_start = time.monotonic()
        samples = attempt["samples_ms"]
        try:
            async with asyncio.timeout(test.get("timeout_seconds", 300)):
                if "configuration_error" in test:
                    raise AssertionError(test["configuration_error"])
                await context.steps(test.get("setup", []), attempt["steps"], "setup")
                for warmup in range(test.get("warmup", 0)):
                    await context.steps(test["steps"], attempt["steps"], "warmup", warmup + 1)
                loop_start = time.monotonic()
                completed = 0
                for iteration in range(test.get("iterations", 1)):
                    if test.get("duration_seconds") and time.monotonic() - loop_start >= test["duration_seconds"]:
                        break
                    previous = len(attempt["steps"])
                    await context.steps(test["steps"], attempt["steps"], "test", iteration + 1)
                    completed += 1
                    if result["type"] == "performance":
                        samples.append(attempt["steps"][previous]["response"]["duration_ms"])
                attempt["iterations_completed"] = completed
                if completed == 0:
                    raise AssertionError("No test iterations completed")
                if result["type"] == "performance":
                    metrics = {"sample_count": len(samples), "mean_ms": statistics.mean(samples),
                               "max_ms": max(samples),
                               "p95_ms": sorted(samples)[math.ceil(0.95 * len(samples)) - 1]}
                    attempt["metrics"] = metrics
                    limits = ", ".join(f"{name.removesuffix('_ms')} <= {limit} ms"
                                       for name, limit in test["limits"].items())
                    log(logging.INFO, f"{test['id']}: {len(samples)} samples, mean {metrics['mean_ms']:.1f} ms, "
                        f"p95 {metrics['p95_ms']:.1f} ms, max {metrics['max_ms']:.1f} ms (limits: {limits})",
                        metrics=metrics, limits=test["limits"])
                    for metric, limit in test["limits"].items():
                        if metrics[metric] > limit:
                            raise AssertionError(f"{metric.removesuffix('_ms')} of {metrics[metric]:.1f} ms "
                                                 f"exceeds the limit of {limit} ms")
        except Exception as error:
            attempt["status"] = "FAILURE"
            attempt["error"] = error_details(error)
            log(logging.DEBUG, "Test attempt failed", test_id=test["id"], attempt=index + 1,
                status=attempt["status"], error=attempt["error"], exc_info=True)
        finally:
            cleanup_errors = await context.cleanup(
                [] if "configuration_error" in test else test.get("cleanup", []), attempt["steps"])
            try:
                await context.restore_firebolt_app()
            except Exception as error:
                cleanup_errors.append(error_details(error))
            if cleanup_errors:
                attempt["cleanup_errors"] = cleanup_errors
                attempt["status"] = "FAILURE"
            attempt["duration_ms"] = (time.monotonic() - attempt_start) * 1000
            log(logging.DEBUG, "Test attempt finished", test_id=test["id"], attempt=index + 1,
                status=attempt["status"], duration_ms=round(attempt["duration_ms"], 3))
        result["status"] = attempt["status"]
        if attempt["status"] == "SUCCESS" or cleanup_errors:
            break
        if index < test.get("retries", 0):
            log(logging.WARNING, f"{test['id']}: attempt {index + 1} of {test['retries'] + 1} failed "
                f"({attempt_failure(attempt)}); retrying")
    result["flaky"] = result["status"] == "SUCCESS" and len(result["attempts"]) > 1
    result["duration_ms"] = (time.monotonic() - started) * 1000
    passed = result["status"] == "SUCCESS"
    outcome = f"{test['id']}  ({result['duration_ms'] / 1000:.2f}s)"
    if result["flaky"]:
        outcome += f"  flaky: passed on attempt {len(result['attempts'])}"
    elif not passed:
        outcome += f": {attempt_failure(result['attempts'][-1])}"
    # One line per case: what ran, how long it took and, if it did not pass, why.
    log(logging.INFO, outcome, tag=result["status"], tone="good" if passed else "bad",
        log_event="case_end", test_id=test["id"], status=result["status"],
        reason="" if passed else attempt_failure(result["attempts"][-1]),
        attempts=len(result["attempts"]), flaky=result["flaky"], duration_ms=round(result["duration_ms"], 3))
    return result


def new_report(config: dict, dry_run: bool = False) -> dict:
    """FunctionName: new_report
    Description: Creates the initial run report with identity, metadata, and default status.
    Parameters: config: validated run configuration; dry_run: whether this is a discovery run.
    Returns: A new report dictionary.
    Used by: run_async and pytest_plugin."""
    return {"report_version": "1.0", "framework_version": "0.1.0", "run_id": str(uuid.uuid4()),
            "started_at": timestamp(), "dry_run": dry_run,
            "metadata": config["metadata"], "tests": [], "startup": [], "suite_steps": [],
            "status": "FAILURE", "exit_code": 1}


def apply_outcome(report: dict) -> None:
    """FunctionName: apply_outcome
    Description: Sets run status and exit code from case statuses; empty or all-skipped runs fail.
    Parameters: report: run report whose tests have completed.
    Returns: None.
    Used by: _execute_run and pytest_plugin."""
    statuses = [test["status"] for test in report["tests"]]
    passed = "SUCCESS" in statuses and all(status in ("SUCCESS", "SKIPPED") for status in statuses)
    report.update(status="SUCCESS" if passed else "FAILURE", exit_code=0 if passed else 1)


async def run_async(config: str | Path | dict, suite: str | Path, *,
                    test_ids: list[str] | None = None, tags: list[str] | None = None,
                    match: list[str] | None = None, dry_run: bool = False, log_level: str | None = None,
                    log_stream: TextIO | None = None, log_style: str = "compact") -> dict:
    """FunctionName: run_async
        Description: Runs a suite asynchronously and returns its persisted report.
        Parameters: config and suite sources; optional selectors (test_ids, tags, match substrings), dry_run, log_level, log_stream,
            and log_style (compact by default; tdk adds case headings and step evidence).
        Returns: Final report; run failures are reported in status and exit_code, invalid config raises.
        Used by: run and tests."""
    config = load_config(config)
    if log_level is not None:
        if log_level not in LOG_LEVELS:
            raise ValueError(f"log_level must be one of {', '.join(LOG_LEVELS)}")
        config["log_level"] = log_level
    started = time.monotonic()
    report = new_report(config, dry_run)
    with run_logging(config, report["run_id"], stream=log_stream, style=log_style) as log_path:
        report["log_path"] = str(log_path)
        log(logging.DEBUG, "Run started", suite=str(suite), dry_run=dry_run,
            log_path=str(log_path), console_level=config["log_level"])
        return await _execute_run(config, suite, report, started, test_ids, tags, match)


async def update_test_case_progress(firebolt: FireboltClient, test: dict, current: int,
                                    total: int, completed: int, status: str) -> None:
    """Send case-level display progress without changing the certification outcome."""
    try:
        reply = await firebolt.request("testCaseProgress", {
            "current": current, "total": total, "completed": completed,
            "id": test["id"], "name": test.get("name", test["id"]), "status": status,
        }, 2)
        if reply["body"] != {"status": "OK"}:
            raise ProtocolError("Web app did not acknowledge test case progress")
    except (OSError, RuntimeError, TimeoutError) as error:
        log(logging.WARNING, "Could not update test case progress on the device UI",
            test_id=test["id"], error=error_details(error))


async def _execute_run(config: dict, suite: str | Path, report: dict, started: float,
                       test_ids: list[str] | None, tags: list[str] | None,
                       match: list[str] | None = None) -> dict:
    """FunctionName: _execute_run
    Description: Loads and selects a suite, manages its session, and finalizes the run report.
    Parameters: config, suite source, initial report, start time, selected test IDs, and tags.
    Returns: Final persisted report.
    Used by: run_async."""
    dry_run = report["dry_run"]
    session, suite_context = None, None
    definition = None
    try:
        definition = load_suite(suite, config)
        log(logging.DEBUG, "Suite loaded", suite_id=definition["id"], source=definition["source"],
            case_count=len(definition["tests"]))
        report["suite_id"] = definition["id"]
        selected = [test for test in definition["tests"]
                    if (not test_ids or test["id"] in test_ids)
                    and (not tags or set(tags).issubset(test.get("tags", [])))
                    and (not match or any(token.lower() in " ".join(
                        [test["id"], test.get("name", ""), *test.get("tags", [])]).lower()
                        for token in match))]
        unknown = set(test_ids or []) - {test["id"] for test in definition["tests"]}
        if unknown:
            raise ValueError(f"Unknown test IDs: {', '.join(sorted(unknown))}")
        if not selected:
            raise ValueError("No tests selected")
        log(logging.INFO, f"Suite {definition['id']}: {len(selected)} case{'s' if len(selected) != 1 else ''} "
            f"selected" + (f" (tags: {', '.join(tags)})" if tags else "")
            + (f" (match: {', '.join(match)})" if match else ""), tests=[test["id"] for test in selected],
            log_event="suite_start", suite_id=definition["id"], suite_name=definition.get("name", definition["id"]),
            test_count=len(selected))
        report["tests"] = [{key: test[key] for key in ("id", "name", "source", "tags", "requirements")
                            if key in test} | {
                                "status": "SKIPPED" if "skip" in test else "BLOCKED",
                                **({"skip_reason": test["skip"]} if "skip" in test else {}),
                            } for test in selected]
        if dry_run:
            for test in report["tests"]:
                test["status"] = "DISCOVERED"
            report.update(status="DISCOVERED", exit_code=0)
            log(logging.INFO, f"Dry run: {len(selected)} case{'s' if len(selected) != 1 else ''} validated; "
                "nothing was sent to the device")
        elif all("skip" in test for test in selected):
            report["status"] = "FAILURE"
            report["error"] = {"type": "NoExecutedTests", "message": "All selected tests are skipped"}
            log(logging.DEBUG, "No tests executed", error=report["error"])
        else:
            try:
                session = DeviceSession(config, report["startup"])
                await session.start()
                suite_context = Context(session.config, session.firebolt, session.device,
                                        definition.get("variables", {}))
                await suite_context.steps(definition.get("setup", []), report["suite_steps"], "setup")
            except Exception:
                log(logging.DEBUG, "Suite setup finished", log_event="setup_end", status="FAILURE")
                raise
            log(logging.DEBUG, "Suite setup finished", log_event="setup_end", status="SUCCESS")
            completed = 0
            for index, test in enumerate(selected):
                if "skip" not in test:
                    await update_test_case_progress(
                        session.firebolt, test, index + 1, len(selected), completed, "RUNNING")
                report["tests"][index] = await execute_case(
                    test, session.config, session.firebolt, session.device, suite_context.variables)
                status = report["tests"][index]["status"]
                if status != "SKIPPED":
                    completed += 1
                await update_test_case_progress(
                    session.firebolt, test, index + 1, len(selected), completed, status)
            apply_outcome(report)
    except Exception as error:
        report["status"] = "FAILURE"
        report["exit_code"] = 1
        report["error"] = error_details(error)
        # Shown once, in the closing summary; the traceback stays in the debug file.
        log(logging.ERROR, "Run failed", console=False, error=report["error"], exc_info=True)
    except asyncio.CancelledError:
        report.update(status="FAILURE", exit_code=130,
                      error={"type": "CancelledError", "message": "Run interrupted"})
        log(logging.WARNING, "Run interrupted; cleaning up", error=report["error"])
        raise
    finally:
        if suite_context is not None:
            cleanup_errors = await suite_context.cleanup(definition.get("cleanup", []), report["suite_steps"])
            if cleanup_errors:
                report.update(status="FAILURE", exit_code=1, cleanup_errors=cleanup_errors)
        if session is not None:
            close_errors = await session.close()
            if close_errors:
                report.setdefault("cleanup_errors", []).extend(close_errors)
                report.update(status="FAILURE", exit_code=1)
        report["duration_ms"] = (time.monotonic() - started) * 1000
        log(logging.DEBUG, "Writing JSON report", directory=config["firebolt_report_directory"], status=report["status"])
        try:
            final_report = finish(report, config)
        except Exception as error:
            log(logging.ERROR, "Report write failed; debug log retained", error=error_details(error), exc_info=True)
            raise
        # The front end (TDK component, pytest) prints the summary, so it is not repeated on the console.
        log(logging.INFO if report["exit_code"] == 0 else logging.ERROR, "Run finished", console=False,
            status=report["status"], exit_code=report["exit_code"], summary=final_report["summary"],
            duration_ms=round(report["duration_ms"], 3), report_path=final_report["report_path"],
            log_path=final_report["log_path"])
    return final_report


def run(config: str | Path | dict, suite: str | Path, **options: Any) -> dict:
    """FunctionName: run
    Description: Runs a suite synchronously when no event loop is already running.
    Parameters: config and suite sources, plus run_async options.
    Returns: Final persisted report.
    Used by: fireboltcertificationlib and synchronous scripts; async callers use run_async."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run_async(config, suite, **options))
    raise RuntimeError("An event loop is running; use await run_async(...)")
