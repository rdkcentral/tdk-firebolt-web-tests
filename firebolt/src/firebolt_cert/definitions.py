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

"""FileName: definitions.py

Purpose: Defines strict JSON contracts for file loading and dry-run validation, and resolves suites.

"""

from __future__ import annotations

import copy
import ipaddress
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .validation import (
    PROFILE, REFERENCE_SETS, TEXT, apply_profile, object_schema, range_bounds, read_json, read_profile, validate,
)

POSITIVE = {"type": "number", "exclusiveMinimum": 0}
COUNT = {"type": "integer", "minimum": 1, "maximum": 100000}
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


ASSERTION = object_schema({
    "path": {"type": "string"},
    "op": {"enum": ["eq", "ne", "exists", "not_exists", "contains", "matches",
                     "lt", "le", "gt", "ge", "range", "approx", "type", "in", "each",
                     "display_size", "network_statistics", "in_set"]},
    "value": {},
    "tolerance": {"type": "number", "minimum": 0},
}, ("path", "op"))

STEP = object_schema({
    "op": {"enum": ["call", "command", "rdkservice", "register_event",
                     "wait_event", "clear_event", "sleep", "assert", "launch_app", "ssh"]},
    "name": TEXT, "method": TEXT, "task": TEXT, "event": TEXT, "listener": TEXT,
    "params": {"type": ["object", "array"]},
    "firebolt_cert_app_id": TEXT,
    "timeout_seconds": POSITIVE, "seconds": {"type": "number", "minimum": 0},
    "expect_error": object_schema({"code": {"type":  ["integer", "string"]}, "message": TEXT}, ("code",)),
    "closes_app": {"type": "boolean"},
    "app_returns_in": {"type": "array", "items": TEXT, "minItems": 1, "uniqueItems": True},
    "assertions": {"type": "array", "items": ASSERTION},
    "save": {"type": "object", "additionalProperties": {"type": "string"}},
    "value": {}, "absent": {"type": "boolean"}, "quiet_seconds": POSITIVE,
    "command": {"type": "array", "items": TEXT, "minItems": 1},
    "output": {"enum": ["text", "json", "number"]},
}, ("op",))

STEPS = {"type": "array", "items": STEP}
CASE = object_schema({
    "id": TEXT, "name": TEXT,
    "type": {"enum": ["functional", "unit", "performance", "stability"]},
    "tags": {"type": "array", "items": TEXT, "uniqueItems": True},
    "requirements": {"type": "array", "items": TEXT},
    "variables": {"type": "object"},
    "setup": STEPS, "steps": {**STEPS, "minItems": 1}, "cleanup": STEPS,
    "skip": TEXT, "configuration_error": TEXT,
    "iterations": COUNT, "duration_seconds": POSITIVE,
    "timeout_seconds": POSITIVE,
    "retries": {"type": "integer", "minimum": 0, "maximum": 10},
    "warmup": {"type": "integer", "minimum": 0, "maximum": 10000},
    "limits": object_schema({"max_ms": POSITIVE, "mean_ms": POSITIVE, "p95_ms": POSITIVE}),
}, ("id", "steps"))

SUITE = object_schema({
    "id": TEXT, "name": TEXT, "variables": {"type": "object"},
    "setup": STEPS, "cleanup": STEPS,
    "tests": {"type": "array", "items": {"oneOf": [
        CASE, object_schema({"include": TEXT}, ("include",))
    ]}},
}, ("id", "tests"))

PORT = {"type": "integer", "minimum": 1, "maximum": 65535}

FIREBOLT_WEB_APP_DEFAULTS = {
    "firebolt_web_app_port": 8081, "firebolt_web_app_ssh_user": "root",
    "firebolt_web_app_ssh_port": 22, "firebolt_web_app_remote_dir": "/opt",
    "firebolt_web_app_install_timeout_seconds": 300,
}

FIREBOLT_WEB_APP = {
    "firebolt_web_app_bolt": TEXT,
    "firebolt_web_app_source": TEXT, "firebolt_web_app_host": {"type": "string"}, "firebolt_web_app_port": PORT,
    "firebolt_web_app_ssh_user": TEXT, "firebolt_web_app_ssh_port": PORT,
    "firebolt_web_app_remote_dir": TEXT, "firebolt_web_app_install_timeout_seconds": POSITIVE,
}

CONFIG = object_schema({
    "device_ip": TEXT, "thunder_port": PORT,
    "device_url": TEXT, "firebolt_tm_url": {"type": "string"}, "broker_url": {"type": "string"},
    "firebolt_broker_host": TEXT, "firebolt_broker_port": PORT,
    **FIREBOLT_WEB_APP,
    "firebolt_cert_app_id": TEXT,
    "close_params": {"type": "object"},
    "mode": {"enum": ["SDK", "Transport"]},
    "launch_method": TEXT,
    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
    "broker_headers": {"type": "object", "additionalProperties": {"type": "string"}},
    "request_timeout_seconds": POSITIVE, "startup_timeout_seconds": POSITIVE,
    "poll_interval_seconds": POSITIVE,
    "firebolt_probe_method": TEXT, "probe_params": {"type": ["object", "array"]},
    "firebolt_report_directory": TEXT,
    "log_level": {"enum": list(LOG_LEVELS)},
    "html_report": {"type": "boolean"},
    "redact_keys": {"type": "array", "items": TEXT},
    "redact_methods": {"type": "array", "items": TEXT},
    "metadata": {"type": "object"},
    "device_profile": {"oneOf": [TEXT, {"type": "object"}]},
}, ("firebolt_cert_app_id",))


def substitute(value: Any, variables: dict) -> Any:
    """FunctionName: substitute
    Description: Recursively expands captured variables and supported expressions in suite values.
    Parameters: value to expand and variables mapping.
    Returns: A substituted copy of the input value.
    """
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    if not isinstance(value, str):
        return value

    def lookup(name: str) -> Any:
        """FunctionName: lookup
                Description: Looks up a variable and returns a deep copy, rejecting undefined names.
                Parameters: name: variable key to resolve.
                Returns: A deep copy of the captured variable value.
        """
        if name not in variables:
            raise ValueError(f"Undefined variable: {name}")
        return copy.deepcopy(variables[name])

    alternate = re.fullmatch(r"\$\{alternate:([^{}:]+):(-?\d+):(-?\d+)\}", value)
    if alternate:
        found = lookup(alternate[1])
        if isinstance(found, bool) or not isinstance(found, int):
            raise ValueError(f"{value} requires an integer variable")
        preferred, fallback = int(alternate[2]), int(alternate[3])
        if preferred == fallback:
            raise ValueError(f"{value} requires two different integer alternatives")
        return fallback if found == preferred else preferred
    negated = re.fullmatch(r"\$\{not:([^{}]+)\}", value)
    if negated:
        found = lookup(negated[1])
        if not isinstance(found, bool):
            raise ValueError(f"${{not:{negated[1]}}} requires a boolean variable")
        return not found
    whole = re.fullmatch(r"\$\{([^{}]+)\}", value)
    if whole:
        return lookup(whole[1])
    return re.sub(r"\$\{([^{}]+)\}", lambda match: str(lookup(match[1])), value)


def load_config(source: str | Path | dict, *, overrides: dict | None = None) -> dict:
    """FunctionName: load_config
    Description: Loads, validates, normalizes, and completes a framework configuration.
    Parameters: source: path or mapping; overrides: optional values replacing source settings.
    Returns: Normalized configuration dictionary.
    """
    base = Path(source).resolve().parent if not isinstance(source, dict) else Path.cwd()
    raw = read_json(Path(source)) if not isinstance(source, dict) else copy.deepcopy(source)
    if overrides:
        if not isinstance(raw, dict):
            raise ValueError("configuration: expected an object")
        raw.update(copy.deepcopy(overrides))
        if "device_ip" in overrides:
            raw.pop("device_url", None)
    # Profile placeholders refer to captured test values, not process environment variables.
    device_profile = (raw.pop("device_profile") if isinstance(raw, dict)
                    and isinstance(raw.get("device_profile"), dict) else None)
    config = substitute(raw, dict(os.environ))
    if device_profile is not None:
        config["device_profile"] = device_profile
    validate(config, CONFIG, "configuration")
    for key in ("firebolt_tm_url", "broker_url", "firebolt_web_app_host"):
        if config.get(key) == "":
            config.pop(key)
    if "device_profile" in config:
        profile = config["device_profile"]
        if isinstance(profile, str):
            profile = read_profile((base / profile).resolve())
        validate(profile, PROFILE, "DUT unit profile")
        config["device_profile"] = profile
    if "device_ip" in config:
        if "device_url" in config:
            raise ValueError("Use device_ip and optional thunder_port, not device_url as well")
        try:
            address = ipaddress.ip_address(config.pop("device_ip"))
        except ValueError as error:
            raise ValueError("device_ip: expected an IPv4 or IPv6 address without a scheme, port or path") from error
        host = f"[{address}]" if address.version == 6 else str(address)
        port = config.pop("thunder_port", 9998)
        config["device_url"] = f"http://{host}:{port}/jsonrpc"
    elif "thunder_port" in config:
        raise ValueError("thunder_port requires device_ip")
    elif "device_url" not in config:
        raise ValueError("configuration: device_ip is required")
    if "broker_url" in config and any(key in config for key in ("firebolt_broker_host", "firebolt_broker_port")):
        raise ValueError("Use either broker_url (external broker) or firebolt_broker_host/port, not both")
    config = {
        "mode": "SDK",
        "launch_method": "org.rdk.AppManager.launchApp",
        "request_timeout_seconds": 15, "startup_timeout_seconds": 60,
        "poll_interval_seconds": 0.5, "firebolt_probe_method": "device.id", "probe_params": {},
        "firebolt_report_directory": "reports", "html_report": True, "log_level": "INFO",
        "headers": {}, "broker_headers": {},
        "metadata": {}, "redact_keys": [],
        "redact_methods": ["authentication.token", "authentication.session"],
        **config,
    }
    if "broker_url" not in config:
        config.setdefault("firebolt_broker_port", 8080)
    for key, schemes in (("device_url", ("http", "https")), ("broker_url", ("ws", "wss"))):
        if key not in config:
            continue
        parsed = urlsplit(config[key])
        if parsed.scheme not in schemes or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"{key}: expected {schemes}; use headers, not URL credentials")
    if not config["firebolt_cert_app_id"].strip():
        raise ValueError("firebolt_cert_app_id cannot be blank")
    if any(key in config for key in FIREBOLT_WEB_APP):
        config = {**FIREBOLT_WEB_APP_DEFAULTS, **config}
        for key in ("firebolt_web_app_bolt", "firebolt_web_app_source"):
            if key in config:
                config[key] = str((base / config[key]).resolve())
    config["firebolt_report_directory"] = str((base / config["firebolt_report_directory"]).resolve())
    return config


def validate_steps(steps: list[dict]) -> None:
    """FunctionName: validate_steps
    Description: Checks step operations, allowed fields, and assertion-specific requirements.
    Parameters: steps: list of step dictionaries.
    Returns: None; raises ValueError for invalid steps.
    Used by: Context.step, load_suite, validation profile processing, and tests."""
    required = {
        "call": "method", "command": "task", "rdkservice": "method",
        "register_event": "event", "wait_event": "listener", "clear_event": "listener",
        "sleep": "seconds", "assert": "value", "launch_app": "op", "ssh": "command",
    }
    allowed = {
        "call": {"method", "params", "expect_error", "closes_app", "app_returns_in"},
        "command": {"task", "params"},
        "rdkservice": {"method", "params"},
        "register_event": {"event", "params"},
        "wait_event": {"listener", "absent", "quiet_seconds"},
        "clear_event": {"listener"},
        "sleep": {"seconds"},
        "assert": {"value"},
        "launch_app": {"firebolt_cert_app_id"},
        "ssh": {"command", "output"},
    }
    common = {"op", "name", "timeout_seconds", "assertions", "save"}
    for step in steps:
        operation = step["op"]
        if required[operation] not in step:
            raise ValueError(f"{operation} requires {required[operation]}")
        unexpected = set(step) - allowed[operation] - common
        if unexpected:
            raise ValueError(f"{operation}: unsupported fields {sorted(unexpected)}")
        if operation == "call" and step.get("app_returns_in") and not step.get("closes_app"):
            raise ValueError("app_returns_in requires closes_app")
        if operation == "wait_event" and step.get("absent") and "quiet_seconds" in step:
            raise ValueError("wait_event: quiet_seconds applies only when an event is expected")
        if operation == "assert" and not step.get("assertions"):
            raise ValueError("assert requires nonempty assertions")
        if operation == "command" and step["task"] == "dataFetch":
            raise ValueError("Firebolt dataFetch has no acknowledgement; use legacy integration for this task")
        if operation == "command" and step["task"] == "runTest" and not step.get("assertions"):
            raise ValueError("Firebolt runTest requires explicit assertions on its nested suite report")
        for assertion in step.get("assertions", []):
            if assertion["op"] not in ("exists", "not_exists", "network_statistics") and "value" not in assertion:
                raise ValueError(f"{assertion['op']} assertion requires value")
            if assertion["path"] and not assertion["path"].startswith("/"):
                raise ValueError("Assertion paths must be JSON pointers")
            if assertion["op"] == "approx" and "tolerance" not in assertion:
                raise ValueError("approx assertion requires an absolute tolerance")
            if assertion["op"] != "approx" and "tolerance" in assertion:
                raise ValueError("tolerance applies only to approx assertions")
            if assertion["op"] == "range":
                range_bounds(assertion["value"])
            if assertion["op"] == "display_size":
                context = assertion["value"]
                if not isinstance(context, dict) or set(context) != {"display_connected"}:
                    raise ValueError("display_size requires display_connected context")
                connected = context["display_connected"]
                if not (isinstance(connected, bool) or
                        isinstance(connected, str) and re.fullmatch(r"\$\{[^{}]+\}", connected)):
                    raise ValueError("display_size display_connected must be boolean or a captured value")
            if assertion["op"] == "type" and assertion["value"] not in (
                    "boolean", "integer", "number", "string", "object", "array", "null"):
                raise ValueError("type assertion requires a supported JSON type")
            if assertion["op"] == "in_set" and assertion["value"] not in REFERENCE_SETS:
                raise ValueError(f"in_set requires one of {sorted(REFERENCE_SETS)}")
            if assertion["op"] in ("in", "each"):
                values = assertion["value"]
                if not isinstance(values, list) or not values:
                    raise ValueError(f"{assertion['op']} assertion requires a nonempty list")
                if assertion["op"] == "each":
                    for rule in values:
                        validate(rule, ASSERTION, "Array item assertion")
                    validate_steps([{"op": "assert", "value": None, "assertions": values}])
        for pointer in step.get("save", {}).values():
            if pointer and not pointer.startswith("/"):
                raise ValueError("Save paths must be JSON pointers")


def load_suite(source: str | Path, config: dict | None = None) -> dict:
    """FunctionName: load_suite
    Description: Loads suite or case JSON, resolves includes, and validates their contents.
    Parameters: source: suite path; config: optional configuration for unit-profile resolution.
    Returns: Suite dictionary with resolved test sources.
    Used by: runner._execute_run, pytest_plugin, and tests."""
    path = Path(source).resolve()
    raw = read_json(path)
    if isinstance(raw, dict) and "steps" in raw:
        raw = {"id": raw["id"], "tests": [raw]}
    validate(raw, SUITE, str(path))
    if config is not None:
        raw = apply_profile(raw, config)
    tests = []
    for test in raw["tests"]:
        origin = path
        if "include" in test:
            origin = (path.parent / test["include"]).resolve()
            test = read_json(origin)
            validate(test, CASE, str(origin))
        test = copy.deepcopy(test)
        test["source"] = str(origin)
        tests.append(test)
    ids = [test["id"] for test in tests]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate test IDs in suite")
    for steps in (raw.get("setup", []), raw.get("cleanup", [])):
        validate_steps(steps)
    for test in tests:
        for phase in ("setup", "steps", "cleanup"):
            validate_steps(test.get(phase, []))
        kind = test.get("type", "functional")
        if kind in ("performance", "stability") and "iterations" not in test:
            raise ValueError(f"{test['id']}: {kind} requires an explicit iterations bound")
        if kind == "performance":
            if not test.get("limits"):
                raise ValueError(f"{test['id']}: performance requires limits")
            if len(test["steps"]) != 1 or test["steps"][0]["op"] != "call":
                raise ValueError("Performance measures exactly one call per iteration; use setup for preparation")
            if "duration_seconds" in test:
                raise ValueError("Performance requires all requested samples; use timeout_seconds, not duration_seconds")
        elif "limits" in test or "warmup" in test:
            raise ValueError("limits and warmup apply only to performance tests")
    return {**raw, "tests": tests, "source": str(path)}
