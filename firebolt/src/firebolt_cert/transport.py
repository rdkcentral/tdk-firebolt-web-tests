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

"""FileName: transport.py

Purpose: Provides Firebolt broker messaging, direct device JSON-RPC, and readiness checks.
The host communicates with Firebolt apps through a broker rather than directly calling the app.

Used by:
    session: FireboltClient, Device, and ready.
    runner: Device and FireboltClient operations.
    provision: Device and ProtocolError.
    tests: transport tests."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import shlex
import time
import uuid
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .diagnostics import log
from .host_services import MAX_MESSAGE_BYTES
from .reporting import describe_error, error_details
from .validation import api_result, shown, unwrap


class ProtocolError(RuntimeError):
    """FunctionName: ProtocolError
    Description: Signals that a transport peer returned a malformed or invalid protocol message.
    Parameters: message: description of the protocol violation.
    Returns: ProtocolError exception instance.
    Used by: FireboltClient, Device, provision, and transport tests."""
    pass


class FireboltClient:
    """FunctionName: FireboltClient
    Description: Sends correlated Firebolt requests over the configured broker.
    Parameters: config: validated device and broker settings.
    Returns: FireboltClient instance.
    Used by: session, runner, and transport tests."""
    def __init__(self, config: dict):
        """FunctionName: __init__
        Description: Initializes application-specific topics and the serialized request lock.
        Parameters: config: validated connection and application settings.
        Returns: None.
        Used by: DeviceSession."""
        self.config = config
        self.app_id = config["firebolt_cert_app_id"]
        base = f"{config['topic_id']}_{self.app_id}"
        self.request_topic, self.response_topic = base + "_firebolt_framework", base + "_firebolt_web"
        self.socket = None
        self.lock = asyncio.Lock()

    async def use_app_id(self, app_id: str) -> None:
        """FunctionName: use_app_id
        Description: Switches request and response topics to another app, closing the old socket.
        Parameters: app_id: application identifier for the new topics.
        Returns: None.
        Used by: Context.execute and Context.restore_firebolt_app."""
        if app_id == self.app_id:
            return
        try:
            await self.close()
        finally:
            self.app_id = app_id
            base = f"{self.config['topic_id']}_{app_id}"
            self.request_topic, self.response_topic = base + "_firebolt_framework", base + "_firebolt_web"

    async def connect(self) -> None:
        """FunctionName: connect
        Description: Opens the broker WebSocket and subscribes to this client's response topic.
        Parameters: none.
        Returns: None.
        Used by: request."""
        if self.socket is None:
            log(logging.INFO, f"Connecting to the broker at {self.config['broker_url']}",
                timeout_seconds=self.config["request_timeout_seconds"])
            try:
                self.socket = await connect(
                    self.config["broker_url"], proxy=None,
                    additional_headers=self.config["broker_headers"],
                    open_timeout=self.config["request_timeout_seconds"], close_timeout=1,
                    max_size=MAX_MESSAGE_BYTES,
                )
            except OSError as error:
                raise ConnectionError(f"Cannot connect to the broker at {self.config['broker_url']}: "
                                      f"{error.strerror or error}") from error
            await self.socket.send(json.dumps({"operation": "sub", "topic": self.response_topic}))
            log(logging.INFO, f"Connected to the broker; listening on topic {self.response_topic}")

    async def close(self) -> None:
        """FunctionName: close
        Description: Closes and clears the active broker WebSocket, if present.
        Parameters: none.
        Returns: None.
        Used by: use_app_id, request, DeviceSession, and Context."""
        if self.socket is not None:
            socket, self.socket = self.socket, None
            await socket.close()
            log(logging.DEBUG, "Broker connection closed")

    async def request(self, task: str, params: dict | list | None = None,
                      timeout: float | None = None) -> dict:
        """FunctionName: request
        Description: Publishes one Firebolt task and waits for its correlated response.
        Parameters: task name, optional task parameters, and optional timeout in seconds.
        Returns: Response body, correlation ID, and elapsed duration.
        Used by: Context.execute, Context.wait_event, and ready."""
        timeout = timeout if timeout is not None else self.config["request_timeout_seconds"]
        async with self.lock:
            correlation = str(uuid.uuid4())
            query = {
                "task": task, "params": {} if params is None else params,
                "context": {"communicationMode": self.config["mode"]},
                "standalone": False, "responseTimeout": int(timeout * 1000),
            }
            intent = {"action": "search", "data": {"query": json.dumps(query)},
                      "context": {"source": "device"}}
            frame = {"operation": "pub", "topic": self.request_topic, "payload": {
                "message": json.dumps(intent), "headers": {"id": correlation},
            }}
            method = params.get("method", "") if isinstance(params, dict) else ""
            log(logging.DEBUG, "Firebolt request", correlation_id=correlation, topic=self.request_topic,
                task=task, method=method, params=params, mode=self.config["mode"],
                timeout_seconds=timeout)
            started = time.monotonic()
            try:
                async with asyncio.timeout(timeout):
                    await self.connect()
                    await self.socket.send(json.dumps(frame))
                    while True:
                        try:
                            reply = json.loads(await self.socket.recv())
                        except (ValueError, TypeError) as error:
                            raise ProtocolError("Broker returned invalid JSON") from error
                        if not isinstance(reply, dict):
                            raise ProtocolError("Broker frame must be an object")
                        if "error" in reply:
                            raise ProtocolError("Broker rejected the request")
                        if reply.get("topic") != self.response_topic:
                            log(logging.WARNING, "Ignoring unexpected broker topic",
                                correlation_id=correlation, expected_topic=self.response_topic,
                                received_topic=reply.get("topic"))
                            continue
                        payload = reply.get("payload")
                        if not isinstance(payload, dict):
                            raise ProtocolError("Firebolt payload must be an object")
                        headers = payload.get("headers")
                        if not isinstance(headers, dict) or headers.get("id") != correlation:
                            log(logging.WARNING, "Ignoring uncorrelated Firebolt response",
                                correlation_id=correlation,
                                received_id=headers.get("id") if isinstance(headers, dict) else None)
                            continue
                        if "message" not in payload:
                            raise ProtocolError("Firebolt response has no message")
                        body = payload["message"]
                        if isinstance(body, str):
                            try:
                                body = json.loads(body)
                            except ValueError as error:
                                raise ProtocolError("Firebolt message must contain JSON") from error
                        response = {"body": body, "correlation_id": correlation,
                                    "duration_ms": (time.monotonic() - started) * 1000}
                        log(logging.DEBUG, "Firebolt response", task=task, method=method, response=response,
                            correlation_id=correlation, duration_ms=round(response["duration_ms"], 3))
                        return response
            except ConnectionClosed as error:
                log(logging.DEBUG, "Firebolt broker connection lost", task=task, method=method,
                    correlation_id=correlation, error=error_details(error), exc_info=True)
                await self.close()
                raise ConnectionError("Firebolt broker connection closed") from error
            except Exception as error:
                log(logging.DEBUG, "Firebolt request failed", task=task, method=method,
                    correlation_id=correlation, timeout_seconds=timeout,
                    duration_ms=round((time.monotonic() - started) * 1000, 3),
                    error=error_details(error), exc_info=True)
                raise
            except asyncio.CancelledError:
                log(logging.DEBUG, "Firebolt request cancelled by enclosing deadline or interruption",
                    task=task, method=method, correlation_id=correlation)
                raise


class Device:
    """FunctionName: Device
    Description: Performs direct JSON-RPC calls to the device's RDKService endpoint.
    Parameters: config: validated device connection settings.
    Returns: Device instance.
    Used by: DeviceSession, runner, provision, and transport tests."""
    def __init__(self, config: dict):
        """FunctionName: __init__
        Description: Creates the asynchronous HTTP client and request ID sequence.
        Parameters: config: validated device connection settings.
        Returns: None.
        Used by: DeviceSession."""
        self.config = config
        self.ids = itertools.count(1)
        self.http = httpx.AsyncClient(timeout=config["request_timeout_seconds"],
                                     headers=config["headers"], trust_env=False)

    async def close(self) -> None:
        """FunctionName: close
        Description: Closes the underlying asynchronous HTTP client.
        Parameters: none.
        Returns: None.
        Used by: DeviceSession."""
        await self.http.aclose()
        log(logging.DEBUG, "Device HTTP client closed")

    def curl(self, payload: dict) -> str:
        """FunctionName: curl
        Description: Formats the request as curl, redacting configured header values.
        Parameters: payload: JSON-RPC request body.
        Returns: A shell-quoted curl command string.
        Used by: call and ready."""
        headers = {"Content-Type": "application/json", **{name: "[REDACTED]" for name in self.config["headers"]}}
        return "curl -X POST " + " ".join(f"-H {shlex.quote(f'{name}: {value}')}" for name, value in headers.items()) \
            + f" -d {shlex.quote(json.dumps(payload))} {shlex.quote(self.config['device_url'])}"

    async def call(self, method: str, params: dict | list | None = None, level: int = logging.DEBUG,
                   timeout: float | None = None) -> dict:
        """FunctionName: call
        Description: Sends a JSON-RPC request and validates the response and reported result.
        Parameters: method, optional params, log level, and optional HTTP timeout in seconds.
        Returns: Validated JSON-RPC response object.
        Used by: Context.execute and launch."""
        correlation = str(uuid.uuid4())
        # The JSON-RPC id must be an integer; some AppManager builds never answer a string id.
        ident = next(self.ids)
        url = self.config["device_url"]
        payload = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            payload["params"] = params
        # Configured header values are never shown, only their names.
        headers = {"Content-Type": "application/json", **{name: "[REDACTED]" for name in self.config["headers"]}}
        curl = self.curl(payload)
        sent = shown(params) if params is not None else ""
        log(level, f"Calling {method} at {url}" + (f" with {sent}" if sent else ""), method=method,
            correlation_id=correlation, request={"http_method": "POST", "url": url, "headers": headers,
                                                 "body": payload},
            curl=curl, timeout_seconds=timeout or self.config["request_timeout_seconds"])
        started = time.monotonic()
        try:
            response = await self.http.post(url, json=payload, **({"timeout": timeout} if timeout else {}))
        except asyncio.CancelledError:
            log(logging.DEBUG, "RDKService request cancelled by its deadline; no HTTP response was received",
                method=method, correlation_id=correlation, url=url,
                elapsed_ms=round((time.monotonic() - started) * 1000, 3))
            raise
        except Exception as error:
            log(logging.DEBUG, "RDKService HTTP request failed; no HTTP response was received", method=method,
                correlation_id=correlation, url=url, elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                error=error_details(error), exc_info=True)
            raise
        elapsed = round((time.monotonic() - started) * 1000, 3)
        log(level, f"{method}: HTTP {response.status_code} in {elapsed:g} ms", method=method,
            correlation_id=correlation, status_code=response.status_code, duration_ms=elapsed,
            headers=dict(response.headers), body=response.text[:20000])
        response.raise_for_status()
        body = response.json()
        log(logging.DEBUG, "RDKService JSON-RPC response", method=method, correlation_id=correlation, response=body)
        if not isinstance(body, dict) or body.get("id") != ident or body.get("jsonrpc") != "2.0":
            raise ProtocolError("RDKService returned an invalid JSON-RPC envelope or ID")
        if isinstance(body.get("error"), dict):
            raise AssertionError(f"RDKService {method} returned error {body['error'].get('code')}: "
                                 f"{body['error'].get('message')}")
        result = api_result(body)
        if result is False or isinstance(result, dict) and result.get("success") is False:
            raise AssertionError("RDKService reported failure")
        return body

    def launch_payload(self, app_id: str | None = None) -> dict:
        """FunctionName: launch_payload
        Description: Builds the JSON-RPC payload for launching an application.
        Parameters: app_id: optional application ID; defaults to the configured app.
        Returns: JSON-RPC launch request dictionary.
        Used by: launch and ready."""
        app_id = self.config["firebolt_cert_app_id"] if app_id is None else app_id
        return {"jsonrpc": "2.0", "id": 1, "method": self.config["launch_method"],
                "params": {"appId": app_id, "intent": "", "launchArgs": ""}}

    async def launch(self, app_id: str | None = None) -> dict:
        # Some AppManager builds stall unless intent and launchArgs are present, and a
        # successful launchApp acknowledges with a null result (call() still rejects errors).
        """FunctionName: launch
        Description: Sends the configured AppManager launch request for an application.
        Parameters: app_id: optional application ID; defaults to the configured app.
        Returns: JSON-RPC response from AppManager.
        Used by: ready."""
        return await self.call(self.config["launch_method"], self.launch_payload(app_id)["params"],
                               level=logging.INFO)


async def ready(config: dict, device: Device, firebolt: FireboltClient, evidence: list,
                app_id: str | None = None) -> None:
    """FunctionName: ready
    Description: Launches an app and polls broker health and probe methods until ready or timed out.
    Parameters: config, device, firebolt_webapp client, evidence list, and optional app ID.
    Returns: None; raises when launch or readiness checks fail.
    Used by: DeviceSession.start, Context.execute, and transport tests."""
    app_id = config["firebolt_cert_app_id"] if app_id is None else app_id
    launch = {"phase": "launch", "method": config["launch_method"], "status": "FAILURE"}
    evidence.append(launch)
    log(logging.INFO, f"Launching {app_id}")
    try:
        async with asyncio.timeout(config["request_timeout_seconds"]):
            launch["response"] = await device.launch(app_id)
    except Exception as error:
        if isinstance(error, (TimeoutError, httpx.TimeoutException)):
            error = TimeoutError(
                f"AppManager did not answer {config['launch_method']} for app '{app_id}' within "
                f"{config['request_timeout_seconds']}s. Check that the app is installed on the device "
                "(AppManager can stall on an unknown app ID), and review launch_method "
                "and request_timeout_seconds")
        error.hint = "To repeat the launch by hand:\n  " + device.curl(device.launch_payload(app_id))
        raise error
    launch["status"] = "SUCCESS"
    log(logging.INFO, f"Launch accepted; waiting up to {config['startup_timeout_seconds']:g}s for {app_id} to "
        f"answer (health check, then {config['firebolt_probe_method']} through the broker)")
    await await_ready(config, firebolt, evidence, app_id)


async def await_ready(config: dict, firebolt: FireboltClient, evidence: list, app_id: str) -> None:
    """FunctionName: await_ready
    Description: Polls broker health and probe methods until the app answers or the startup timeout passes,
        reconnecting to the broker after each failed attempt. It does not launch the app.
    Parameters: config, firebolt_webapp client, evidence list, and app ID.
    Returns: None; raises TimeoutError when the app never answers.
    Used by: ready and Context.await_return."""
    deadline = time.monotonic() + config["startup_timeout_seconds"]
    attempt, last = 0, "no answer yet"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"{app_id} did not become ready within {config['startup_timeout_seconds']:g}s. "
                               f"Last problem: {last}")
        attempt += 1
        log(logging.INFO, f"Waiting for {app_id} (attempt {attempt}, {remaining:.0f}s left)")
        check = {"phase": "readiness", "attempt": attempt}
        evidence.append(check)
        try:
            async with asyncio.timeout(remaining):
                health = await firebolt.request("healthCheck", timeout=min(
                    remaining, config["request_timeout_seconds"]))
                check["health"] = health
                body = unwrap(health["body"])
                if not isinstance(body, dict) or body.get("status") != "OK" or body.get("state") != "READY":
                    raise AssertionError("Firebolt health check is not READY")
                if body.get("appId") != app_id:
                    raise AssertionError(f"The health check came from app '{body.get('appId')}', not '{app_id}' "
                                         "(check firebolt_cert_app_id and the appId in the package's entry URL)")
                probe = {"method": config["firebolt_probe_method"]}
                check["probe"] = probe
                reply = await firebolt.request("callMethod", {"method": config["firebolt_probe_method"],
                                                        "methodParams": config["probe_params"]})
                probe["response"] = reply
                api_result(unwrap(reply["body"]))
                check["status"] = "SUCCESS"
                log(logging.INFO, f"{app_id} is ready: health check OK and {config['firebolt_probe_method']} answered "
                    f"in {reply['duration_ms']:.0f} ms", tone="good", attempt=attempt)
                return
        except (TimeoutError, ConnectionError, OSError, AssertionError) as error:
            last = describe_error(error)
            if isinstance(error, TimeoutError) and not str(error):
                last = ("no reply through the broker (is the app connected to it, and listening on topic "
                        f"{firebolt.request_topic}?)")
            check["status"] = "FAILURE"
            check["error"] = {"type": type(error).__name__, "message": last}
            log(logging.WARNING, f"{app_id} not ready yet (attempt {attempt}): {last}; retrying", exc_info=True)
            await firebolt.close()
            await asyncio.sleep(min(config["poll_interval_seconds"],
                                    max(0, deadline - time.monotonic())))
