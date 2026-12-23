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
FileName: host_services.py

Purpose: Build and host the Firebolt Certification web app and run the broker.
    Coordinate service checks, shared leases, detached startup, and shutdown after the idle grace
    period. External services are reused but never stopped. POSIX file locks keep parallel runs
    from starting duplicate services and release leases automatically when a run crashes.

    Managed subprocesses run as
    `python -m firebolt_cert.host_services <broker|web> --host H --port P [--dir DIR]`.
    This entry point is internal, not a user-facing CLI.

Used by: session.DeviceSession, provision.run_setup, pytest_plugin, transport, and hosting tests.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import http.server
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from .diagnostics import log, section_title

# The JS server uses the ws library, whose default message limit is 100 MiB.
MAX_MESSAGE_BYTES = 100 * 1024 * 1024


class PortInUseError(RuntimeError):
    """The requested hosting port is occupied by an incompatible service."""


def check_port_available(host: str, port: int) -> None:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise PortInUseError(f"{host}:{port} is already in use") from error
            raise

OPERATION_ERROR = '"operation" key must be set to "pub", "sub", or "unsub"'
TOPIC_ERROR = '"topic" key must be set to topic to pub/sub/unsub to'
BROKER_LOG = logging.getLogger("firebolt_cert.broker")


def reject_constant(name: str) -> None:
    """FunctionName: reject_constant
    Description: Rejects non-standard numeric constants while decoding broker JSON.
    Parameters: name: invalid numeric constant from the JSON parser.
    Returns: None; raises ValueError.
    Used by: Broker.dispatch as a JSON parser callback."""
    raise ValueError(f"non-JSON numeric constant {name}")


def compact(value: Any) -> str:
    """FunctionName: compact
    Description: Serializes a value as compact, strict JSON for broker frames.
    Parameters: value: JSON-serializable object.
    Returns: Compact JSON string.
    Used by: Broker.reply, dispatch, and publish."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


class Broker:
    """FunctionName: Broker
    Description: Python broker implementing the service's frame and delivery rules.
    Parameters: host: listen address; port: TCP listen port.
    Returns: Broker instance.
    Used by: serve_broker, test fixtures, and broker tests.
    Frames are JSON objects with operation, topic and (for publication) payload. Publishing delivers to
    all subscribers, including the publisher if subscribed, and never acknowledges the publisher.
    Subscribing sends nothing; unsubscribing acknowledges. Malformed frames receive an error reply.
    Deliberate differences from the JS server are listed in tests/test_broker_parity.py. This broker is
    small and unauthenticated, for isolated labs only."""

    def __init__(self, host: str, port: int):
        """FunctionName: __init__
        Description: Initializes a broker with no active server or topic subscribers.
        Parameters: host: listen address; port: TCP listen port.
        Returns: None.
        Used by: serve_until_idle, serve_broker, and tests."""
        self.host, self.port = host, port
        # Topics are never forgotten (as in the JS server), so unsubscribing twice still succeeds.
        self.listeners: dict[str, list] = {}
        self.server = None

    async def __aenter__(self) -> Broker:
        """FunctionName: __aenter__
        Description: Starts the WebSocket server and updates the port to its bound port.
        Parameters: none.
        Returns: This running Broker instance.
        Used by: async with statements in host_services and tests."""
        self.server = await serve(self.handle, self.host, self.port, max_size=MAX_MESSAGE_BYTES)
        self.port = self.server.sockets[0].getsockname()[1]
        BROKER_LOG.info("Server is listening on %s:%s", self.host, self.port)
        return self

    async def __aexit__(self, *args) -> None:
        """FunctionName: __aexit__
        Description: Closes the WebSocket server and waits for it to stop.
        Parameters: args: asynchronous context manager exception details, if any.
        Returns: None.
        Used by: async with statements for Broker."""
        self.server.close()
        await self.server.wait_closed()

    async def handle(self, socket) -> None:
        """FunctionName: handle
        Description: Processes frames from one client until its connection closes.
        Parameters: socket: connected WebSocket client.
        Returns: None.
        Used by: the WebSocket server callback registered in __aenter__."""
        peer = f"{socket.remote_address[0]}:{socket.remote_address[1]}" if socket.remote_address else "unknown"
        BROKER_LOG.info("Connection established: %s", peer)
        try:
            async for raw in socket:
                await self.dispatch(socket, peer, raw)
        except ConnectionClosed as error:
            BROKER_LOG.info("Connection lost: %s (%s)", peer, type(error).__name__)
        finally:
            self.drop(socket)
            BROKER_LOG.info("Connection closed: %s", peer)

    async def reply(self, socket, body: dict) -> None:
        """FunctionName: reply
        Description: Sends a compact JSON response to a client, ignoring closed connections.
        Parameters: socket: destination WebSocket; body: response frame.
        Returns: None.
        Used by: dispatch and publish."""
        try:
            await socket.send(compact(body))
        except ConnectionClosed:
            pass

    async def dispatch(self, socket, peer: str, raw: str | bytes) -> None:
        """FunctionName: dispatch
        Description: Parses and routes a client's publish, subscribe, or unsubscribe frame.
        Parameters: socket: source client; peer: peer label; raw: received frame bytes or text.
        Returns: None.
        Used by: handle."""
        try:
            data = json.loads(raw, parse_constant=reject_constant)
        except (ValueError, RecursionError):
            BROKER_LOG.warning("Invalid JSON from %s", peer)
            await self.reply(socket, {"error": "Invalid JSON Payload"})
            return
        BROKER_LOG.debug("Incoming from %s: %s", peer, compact(data))
        fields = data if isinstance(data, dict) else {}
        operation, topic = fields.get("operation"), fields.get("topic")
        if operation is None:
            BROKER_LOG.warning("Rejected frame from %s: no operation", peer)
            await self.reply(socket, {"error": OPERATION_ERROR})
            return
        if not isinstance(topic, str):
            BROKER_LOG.warning("Rejected frame from %s: no usable topic", peer)
            await self.reply(socket, {"error": TOPIC_ERROR})
            return
        if operation == "pub":
            await self.publish(socket, peer, topic, fields.get("payload"))
        elif operation == "sub":
            subscribers = self.listeners.setdefault(topic, [])
            if socket not in subscribers:
                subscribers.append(socket)
            BROKER_LOG.info("%s subscribed to %s (%d subscribers)", peer, topic, len(subscribers))
        elif operation == "unsub":
            if topic in self.listeners:
                self.listeners[topic] = [item for item in self.listeners[topic] if item is not socket]
                BROKER_LOG.info("%s unsubscribed from %s", peer, topic)
                await self.reply(socket, {"response": f'Unsubscribed from topic "{topic}" successfully',
                                          "topic": topic})
            else:
                BROKER_LOG.warning("%s tried to unsubscribe from unknown topic %s", peer, topic)
                await self.reply(socket, {"error": "An error occurred while unsubscribing: "
                                                   "no subscription exists for this topic", "topic": topic})
        else:
            BROKER_LOG.warning("Rejected frame from %s: unknown operation", peer)
            await self.reply(socket, {"error": OPERATION_ERROR})

    async def publish(self, socket, peer: str, topic: str, payload: Any) -> None:
        """FunctionName: publish
        Description: Delivers a publication to connected subscribers of its topic.
        Parameters: socket: publishing client; peer: peer label; topic; payload to broadcast.
        Returns: None.
        Used by: dispatch."""
        if payload is None:
            BROKER_LOG.warning("Dropped publication from %s to %s: no payload", peer, topic)
            return
        subscribers = tuple(self.listeners.get(topic, ()))
        if not subscribers:
            BROKER_LOG.info("%s published to %s: no subscribers", peer, topic)
            return
        try:
            frame = compact({"payload": payload, "topic": topic, "operation": "pub"})
        except ValueError:
            await self.reply(socket, {"error": "Invalid JSON Payload"})
            return
        results = await asyncio.gather(*(item.send(frame) for item in subscribers), return_exceptions=True)
        delivered = 0
        for subscriber, result in zip(subscribers, results):
            if isinstance(result, ConnectionClosed):
                self.drop(subscriber)
            elif isinstance(result, BaseException):
                BROKER_LOG.error("Delivery to a subscriber of %s failed: %s", topic, type(result).__name__)
            else:
                delivered += 1
        BROKER_LOG.info("%s published %d bytes to %s: delivered to %d of %d", peer, len(frame), topic,
                        delivered, len(subscribers))

    def drop(self, socket) -> None:
        """FunctionName: drop
        Description: Removes a disconnected socket from every topic subscriber list.
        Parameters: socket: client to remove.
        Returns: None.
        Used by: handle and publish."""
        for topic, subscribers in self.listeners.items():
            self.listeners[topic] = [item for item in subscribers if item is not socket]


try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

GRACE_ENV = "FIREBOLT_CERT_BROKER_IDLE_SECONDS"
RUNTIME_ENV = "FIREBOLT_CERT_RUNTIME_DIR"


def ws_url(host: str, port: int) -> str:
    """
    FunctionName: ws_url
    Description: Builds a broker websocket URL, bracketing IPv6 hosts.
    Parameters:
        host: broker host or IP
        port: broker TCP port
    Returns: str, websocket URL.
    Used by: provision.entry_url and host_services.
    """
    return f"ws://[{host}]:{port}" if ":" in host else f"ws://{host}:{port}"


def local_address_for(host: str) -> str:
    """
    FunctionName: local_address_for
    Description: Finds this machine's address on the route towards another host without sending a
                 packet.
    Parameters:
        host: remote host, normally the device
    Returns: str, local IP address; raises RuntimeError if no route is found.
    Used by: broker_address and web_address.
    """
    try:
        family, _, _, _, address = socket.getaddrinfo(host, 9, type=socket.SOCK_DGRAM)[0]
        with socket.socket(family, socket.SOCK_DGRAM) as route:
            route.connect(address)
            return route.getsockname()[0]
    except OSError as error:
        raise RuntimeError(f"Cannot determine this host's address on the route to {host}; "
                           "set firebolt_broker_host") from error


def broker_address(config: dict) -> tuple[str, int]:
    """
    FunctionName: broker_address
    Description: Chooses the shared broker host and port from configuration.
    Parameters:
        config: loaded configuration with firebolt_broker_host/port and device_url
    Returns: Tuple of host and port.
    Used by: Session.open_broker, host_services, and provision.entry_url.
    """
    return (config.get("firebolt_broker_host") or local_address_for(urlsplit(config["device_url"]).hostname),
            8082 if config.get("firebolt_tm_url") else config["firebolt_broker_port"])


def runtime_dir(host: str, port: int, kind: str = "broker") -> Path:
    """
    FunctionName: runtime_dir
    Description: Returns and creates the shared runtime directory for one host service.
    Parameters:
        host: service host
        port: service port
        kind: service kind, broker by default
    Returns: Path to the service runtime directory.
    Used by: acquire, serve_until_idle, and running_service.
    """
    base = Path(os.environ.get(RUNTIME_ENV) or tempfile.gettempdir())
    directory = base / f"firebolt_cert-{kind}-{host.replace(':', '_')}-{port}"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o1777)  # shared by every user that runs on this host
    except PermissionError:
        pass
    return directory


async def probe(url: str, timeout: float = 2.0) -> str:
    """
    FunctionName: probe
    Description: Classifies a broker endpoint by a private subscribe/unsubscribe round trip.
    Parameters:
        url: websocket URL to test
        timeout: seconds to wait for an answer
    Returns: str: "broker", "closed", or "other".
    Used by: BROKER.probe; acquire and start_detached via Service.probe; host_services.
    """
    topic = f"firebolt-cert-probe-{uuid.uuid4()}"
    try:
        async with asyncio.timeout(timeout):
            async with connect(url, proxy=None, open_timeout=timeout, close_timeout=0.5) as socket:
                await socket.send(json.dumps({"operation": "sub", "topic": topic}))
                await socket.send(json.dumps({"operation": "unsub", "topic": topic}))
                frame = json.loads(await socket.recv())
                acknowledged = (isinstance(frame, dict) and frame.get("topic") == topic
                                and str(frame.get("response", "")).startswith("Unsubscribed"))
                return "broker" if acknowledged else "other"
    except ConnectionRefusedError:
        return "closed"
    except (OSError, TimeoutError, WebSocketException, EOFError, ValueError):
        return "other"


async def lock(handle, exclusive: bool, timeout: float | None) -> None:
    """
    FunctionName: lock
    Description: Waits asynchronously for a POSIX file lock.
    Parameters:
        handle: open lock file
        exclusive: whether to take an exclusive lock
        timeout: seconds to wait, or None for no limit
    Returns: None; raises TimeoutError if the lock is not acquired in time.
    Used by: acquire.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for another run to finish starting the shared broker")
            await asyncio.sleep(0.05)


def held_leases(directory: Path) -> int:
    """
    FunctionName: held_leases
    Description: Counts lease files whose owning runs still hold their locks.
    Parameters:
        directory: service runtime directory
    Returns: int, number of active leases.
    Used by: serve_until_idle.
    """
    count = 0
    for path in directory.glob("lease-*"):
        try:
            with open(path, "rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    count += 1
        except FileNotFoundError:
            pass
    return count


def drop_stale_leases(directory: Path) -> None:
    """
    FunctionName: drop_stale_leases
    Description: Deletes unlocked lease files left by completed or crashed runs.
    Parameters:
        directory: service runtime directory
    Returns: None.
    Used by: acquire.
    """
    for path in directory.glob("lease-*"):
        try:
            with open(path, "rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


class Lease:
    """
    FunctionName: Lease
    Description: Represents one run's lease on a shared host service.
    Parameters:
        url: service URL
        started: whether this run started the service
        path: lease file path, if leasing is available
        handle: open locked lease file
    Returns: Lease instance.
    Used by: acquire; Session.open_broker, host_services, and acquire_web.
    """

    def __init__(self, url: str, started: bool, path: Path | None, handle):
        """
        FunctionName: __init__
        Description: Stores the address and lease state for one run.
        Parameters:
            url: service URL
            started: whether this run started the service
            path: lease file path, if leasing is available
            handle: open locked lease file
        Returns: None.
        Used by: acquire.
        """
        self.url, self.started, self.path, self.handle = url, started, path, handle

    def release(self) -> None:
        """
        FunctionName: release
        Description: Releases the lease and closes its file handle; safe to call more than once.
        Parameters:
            none
        Returns: None.
        Used by: Session.close and host-service teardown.
        """
        if self.handle is None:
            return
        handle, self.handle = self.handle, None
        try:
            if self.path is not None:
                self.path.unlink(missing_ok=True)
        finally:
            handle.close()


def listening_pids(port: int) -> set[int]:
    """Find Linux TCP listener processes for a local port without extra host packages."""
    proc = Path("/proc")
    if not (proc / "net/tcp").is_file():
        raise RuntimeError("Terminal server shutdown currently requires Linux /proc")
    inodes = set()
    for table in (proc / "net/tcp", proc / "net/tcp6"):
        if not table.is_file():
            continue
        for line in table.read_text().splitlines()[1:]:
            fields = line.split()
            if fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(fields[9])
    pids = set()
    if not inodes:
        return pids
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            for descriptor in (process / "fd").iterdir():
                try:
                    target = os.readlink(descriptor)
                except FileNotFoundError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    pids.add(int(process.name))
                    break
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            log(logging.DEBUG, "Cannot inspect process sockets", pid=process.name)
    return pids


async def stop_service(host: str, port: int, service: Service, timeout: float) -> str:
    """Stop all local TCP listeners on the selected port, regardless of ownership or active leases."""
    url = service.url(host, port)
    if await service.probe(url) == "closed":
        return f"Server at {url} is already stopped"
    family, _, _, _, address = socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)[0]
    with socket.socket(family, socket.SOCK_STREAM) as local:
        try:
            local.bind(address)
        except OSError as error:
            raise RuntimeError(f"Cannot stop remote server {url}; run deprovision on its host") from error
    pids = listening_pids(port)
    if not pids:
        raise RuntimeError(f"No accessible local listener found for {url}; check permissions and run on the server host")
    for pid in pids:
        log(logging.INFO, "Stopping server listener", url=url, pid=pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while await service.probe(url) != "closed":
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Server at {url} did not stop in {timeout}s")
        await asyncio.sleep(0.1)
    return f"Stopped server at {url}"


@dataclass(frozen=True)
class Service:
    """
    FunctionName: Service
    Description: Describes a shared service that can be probed, started on demand, and stopped when
                 idle.
    Parameters:
        kind: service kind
        label: human-readable service label
        url: function building service URL
        probe: async endpoint classifier
        command: function building the detached process command
        busy: message for a conflicting service on the port
    Returns: Service definition.
    Used by: BROKER and web_service; acquire and serve_until_idle.
    """

    kind: str
    label: str
    url: Callable[[str, int], str]
    probe: Callable[[str], Awaitable[str]]
    command: Callable[[str, int], list[str]]
    busy: str


BROKER = Service(
    kind="broker", label="Shared broker", url=ws_url, probe=probe,
    command=lambda host, port: [
        sys.executable, "-m", "firebolt_cert.host_services", "broker", "--host", host, "--port", str(port)],
    busy="is in use but does not behave like a broker. Free the port, choose another "
         "firebolt_broker_port, or set broker_url to an external broker")


async def acquire(host: str, port: int, timeout: float, service: Service = BROKER) -> Lease:
    """
    FunctionName: acquire
    Description: Registers a lease and reuses or starts the service at the shared address.
    Parameters:
        host: service host
        port: service port
        timeout: seconds allowed for startup
        service: service definition, BROKER by default
    Returns: Lease; raises RuntimeError for a conflict or TimeoutError on startup failure.
    Used by: Session.open_broker, acquire_web, and host_services.
    """
    url = service.url(host, port)
    if fcntl is None:
        if await service.probe(url) not in ("broker", "service"):
            raise RuntimeError(
                f"No {service.label.lower()} answers at {url} and this platform cannot start one automatically")
        return Lease(url, False, None, None)
    directory = runtime_dir(host, port, service.kind)
    deadline = time.monotonic() + timeout
    with open(directory / "gate.lock", "a+") as gate:
        await lock(gate, True, timeout)
        drop_stale_leases(directory)
        path = directory / f"lease-{os.getpid()}-{uuid.uuid4().hex}"
        handle = open(path, "w")
        fcntl.flock(handle, fcntl.LOCK_EX)
        lease = Lease(url, False, path, handle)
        try:
            state = await service.probe(url)
            if state == "other":
                raise PortInUseError(f"{url} {service.busy}")
            if state == "closed":
                check_port_available(host, port)
                await start_detached(service, host, port, directory, url, deadline)
                lease.started = True
        except BaseException:
            lease.release()
            raise
    log(logging.INFO, f"{service.label} ready at {url} ({'started now' if lease.started else 'already running'})",
        url=url, started_by_this_run=lease.started)
    return lease


async def start_detached(service: Service, host: str, port: int, directory: Path, url: str,
                         deadline: float) -> None:
    """
    FunctionName: start_detached
    Description: Starts the service in a detached process and waits for its endpoint to answer.
    Parameters:
        service: service definition
        host: service host
        port: service port
        directory: runtime directory for logs and pid
        url: service URL to probe
        deadline: monotonic startup deadline
    Returns: None; raises RuntimeError for early exit or TimeoutError if startup expires.
    Used by: acquire.
    """
    log_path = directory / f"{service.kind}.log"
    source_root = str(Path(__file__).resolve().parent.parent)
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in (source_root, existing_pythonpath) if path
    )
    with open(log_path, "ab") as output:
        process = subprocess.Popen(
            service.command(host, port),
            stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True, close_fds=True, env=env)
    (directory / f"{service.kind}.pid").write_text(json.dumps({"pid": process.pid}))
    log(logging.DEBUG, f"Started {service.label.lower()} process", pid=process.pid, host=host, port=port)
    while time.monotonic() < deadline:
        if await service.probe(url) in ("broker", "service"):
            return
        if process.poll() is not None:
            if await service.probe(url) == "other":
                raise PortInUseError(f"{url} {service.busy}")
            tail = log_path.read_text(errors="replace").strip().splitlines()[-3:]
            raise RuntimeError(f"The {service.label.lower()} process exited with code {process.returncode} "
                               f"before {url} answered: {' | '.join(tail)}")
        await asyncio.sleep(0.1)
    raise TimeoutError(f"The {service.label.lower()} did not answer at {url} in time; see {log_path}")


async def serve_until_idle(host: str, port: int, service: Service = BROKER, serving=None) -> None:
    """
    FunctionName: serve_until_idle
    Description: Runs the service until no active lease remains throughout the idle grace period.
    Parameters:
        host: listen host
        port: listen port
        service: service definition, BROKER by default
        serving: optional async server context manager
    Returns: None, after the service has stopped.
    Used by: serve_broker and serve_web_app.
    """
    directory = runtime_dir(host, port, service.kind)
    grace = float(os.environ.get(GRACE_ENV, "120"))
    poll = min(0.5, max(grace / 4, 0.05))
    gate = open(directory / "gate.lock", "a+")
    try:
        async with (serving or Broker(host, port)):
            print(f"Firebolt certification framework {service.label.lower()} listening on {host}:{port}", flush=True)
            idle_since = None
            while True:
                await asyncio.sleep(poll)
                if held_leases(directory):
                    idle_since = None
                    continue
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since < grace:
                    continue
                try:
                    fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue  # a run is registering right now
                if not held_leases(directory):
                    break
                fcntl.flock(gate, fcntl.LOCK_UN)
                idle_since = None
        # The port is closed by now and the gate is still held, so a registering run sees a
        # closed port (and starts a new service) instead of one that is about to vanish.
    finally:
        gate.close()
    print(f"Firebolt certification framework {service.label.lower()} stopped: no active runs", flush=True)


def process_command(pid: int) -> str:
    """
    FunctionName: process_command
    Description: Reads a process command line through /proc or the ps utility.
    Parameters:
        pid: process ID
    Returns: str command line, or empty string if the process is gone or unreadable.
    Used by: running_service and tests/conftest.py.
    """
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        pass
    try:  # no /proc (macOS, BSD)
        return subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def running_service(service: Service, host: str, port: int) -> dict | None:
    """
    FunctionName: running_service
    Description: Finds a recorded framework service process and verifies its command line.
    Parameters:
        service: service definition
        host: service host
        port: service port
    Returns: dict pid record, or None if no matching live process is found.
    Used by: host_services and tests/conftest.py.
    """
    try:
        record = json.loads((runtime_dir(host, port, service.kind) / f"{service.kind}.pid").read_text())
        command = process_command(int(record["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return record if "firebolt_cert" in command and str(port) in command else None


MARKER = ".firebolt_cert-build.json"
BUILD_LOG = ".firebolt_cert-build.log"
TITLE = "<title>Firebolt Certification</title>"
SOURCE_FILES = ("package.json", "package-lock.json", "index.html", "vite.config.ts", "tsconfig.json")
SOURCE_TREES = ("src", "public")
WEB_LOG = logging.getLogger("firebolt_cert.firebolt_web_app")


class WebError(RuntimeError):
    """
    FunctionName: WebError
    Description: Reports a web-app build or hosting failure with user-actionable context.
    Parameters:
        none
        Returns: WebError exception.
        Used by: run, ensure_built, and provision.run_setup.
    """


def http_url(host: str, port: int) -> str:
    """
    FunctionName: http_url
    Description: Builds an HTTP URL and brackets IPv6 host literals.
    Parameters:
        host: web server host or IP
        port: TCP port
        Returns: str, HTTP base URL.
        Used by: host_services and provision.entry_url.
    """
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def fingerprint(source: Path) -> str:
    """
    FunctionName: fingerprint
    Description: Hashes the configured web-app source files and trees to detect stale builds.
    Parameters:
        source: web-app source directory
        Returns: str, SHA-256 fingerprint.
        Used by: ensure_built.
    """
    digest = hashlib.sha256()
    files = [source / name for name in SOURCE_FILES]
    for tree in SOURCE_TREES:
        files.extend(sorted(path for path in (source / tree).rglob("*") if path.is_file()))
    for path in files:
        if path.is_file():
            digest.update(str(path.relative_to(source)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


async def run(command: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    """
    FunctionName: run
    Description: Runs a subprocess asynchronously, collecting merged output and enforcing a timeout.
    Parameters:
        command: argument vector to execute
        cwd: working directory
        timeout: maximum runtime in seconds
        Returns: Tuple of exit code and decoded output; raises WebError on timeout.
        Used by: ensure_built.
    """
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise WebError(f"`{' '.join(command)}` did not finish within {int(timeout)}s in {cwd}") from None
    return process.returncode, output.decode(errors="replace")


async def ensure_built(source: str | Path, *, check_only: bool = False) -> tuple[Path, str]:
    """
    FunctionName: ensure_built
    Description: Returns the web app dist directory and status, building it when missing or stale.
    Parameters:
        source: web-app source directory
        check_only: whether to report stale builds without building
        Returns: Tuple of dist Path and status text; raises WebError when unusable.
        Used by: session.Session.open_web and provision.run_setup.
    """
    source = Path(source)
    dist = source / "dist"
    built = (dist / "index.html").is_file()
    if not (source / "package.json").is_file():
        if built:
            return dist, "prebuilt dist (no package.json to build from)"
        raise WebError(f"The Firebolt Certification source {source} has neither package.json nor a built "
                       "dist/index.html. "
                       'Point "firebolt_web_app_source" at the Firebolt Certification app directory.')
    current = fingerprint(source)
    marker = dist / MARKER
    recorded = json.loads(marker.read_text()).get("fingerprint") if marker.is_file() else None
    if built and recorded == current:
        return dist, "up to date"
    npm = shutil.which("npm")
    if check_only:
        if npm is None and not built:
            raise WebError(f"Firebolt Certification has to be built once from {source}, but npm was not found. "
                           "Install Node.js 18 or "
                           "newer, or build the app elsewhere and copy its dist/ directory into that folder.")
        pending = "needs a build" if not built else (
            "needs a rebuild (no matching build record: first build through pytest, or the sources changed)")
        return dist, pending + ("; the next pytest run (or `pytest --firebolt-cert-provision`) does it" if npm else
                                "; npm was not found, so the existing dist would be served unchecked")
    if npm is None:
        if built:
            log(logging.WARNING, "npm was not found; serving the existing Firebolt Certification dist "
                "without checking it against "
                "the sources", notice=True, dist=str(dist))
            return dist, "existing dist (npm not found, freshness not verified)"
        raise WebError(f"Firebolt Certification has to be built once from {source}, but npm was not found. "
                       "Install Node.js 18 or "
                       "newer, or build the app elsewhere and copy its dist/ directory into that folder.")
    log(logging.INFO, "Building the Firebolt Certification web app (one time, and again whenever its sources "
        "change); this can take a few minutes", notice=True, source=str(source))
    steps = []
    if not (source / "node_modules").is_dir():
        steps.append([npm, "ci"] if (source / "package-lock.json").is_file() else [npm, "install"])
    steps.append([npm, "run", "build"])
    transcript = []
    for command in steps:
        code, output = await run(command, source, 900)
        transcript.append(f"$ {' '.join(command)}\n{output}")
        (source / BUILD_LOG).write_text("\n".join(transcript))
        if code != 0:
            tail = "\n".join(output.strip().splitlines()[-12:])
            raise WebError(f"`{' '.join(command)}` failed in {source} (exit code {code}); full output in "
                           f"{source / BUILD_LOG}:\n{tail}")
    if not (dist / "index.html").is_file():
        raise WebError(f"The Firebolt Certification build finished but produced no {dist / 'index.html'}; "
                       f"see {source / BUILD_LOG}")
    marker.write_text(json.dumps({"fingerprint": current}))
    log(logging.INFO, "Firebolt Certification web app built", notice=True, dist=str(dist))
    return dist, "built"


class WebHandler(http.server.SimpleHTTPRequestHandler):
    """
    FunctionName: WebHandler
    Description: Adds no-store caching headers and routes request logs to the web-app logger.
    Parameters:
        none
        Returns: HTTP request handler class.
        Used by: WebServer request handling.
    """
    def end_headers(self) -> None:
        """
        FunctionName: end_headers
        Description: Adds a no-store cache policy to every HTTP response.
        Parameters:
            none
            Returns: None.
            Used by: HTTP server request handling through WebHandler.
        """
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, format: str, *args) -> None:
        """
        FunctionName: log_message
        Description: Writes an HTTP request log message to the web-app logger.
        Parameters:
            format: logging format string
            args: format arguments
            Returns: None.
            Used by: HTTP server request handling through WebHandler.
        """
        WEB_LOG.info("%s %s", self.address_string(), format % args)


class WebServer:
    """
    FunctionName: WebServer
    Description: Provides an async context manager for a threaded static-file HTTP server.
    Parameters:
        host: listen host
        port: listen port
        directory: directory to serve
        Returns: WebServer context manager.
        Used by: serve_web_app and tests/test_firebolt_webapp.py.
    """

    def __init__(self, host: str, port: int, directory: str | Path):
        """
        FunctionName: __init__
        Description: Stores the address and directory for the static-file server.
        Parameters:
            host: listen host
            port: listen port
            directory: directory to serve
            Returns: None.
            Used by: WebServer construction in host_services and tests/test_firebolt_webapp.py.
        """
        self.host, self.port, self.directory = host, port, str(directory)
        self.server = None
        self.thread = None

    async def __aenter__(self) -> WebServer:
        """
        FunctionName: __aenter__
        Description: Starts the threaded HTTP server and returns this context manager.
        Parameters:
            none
            Returns: WebServer instance.
            Used by: async with use in serve_web_app and tests/test_firebolt_webapp.py.
        """
        directory = self.directory

        class Handler(WebHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=directory, **kwargs)

        class Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
            daemon_threads = True

        self.server = Server((self.host, self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, name="firebolt-web-app", daemon=True)
        self.thread.start()
        WEB_LOG.info("Serving %s on %s:%s", self.directory, self.host, self.port)
        return self

    async def __aexit__(self, *args) -> None:
        """
        FunctionName: __aexit__
        Description: Stops the HTTP server and joins its worker thread.
        Parameters:
            args: async context exit exception details, if any
            Returns: None.
            Used by: async with cleanup in serve_web_app and tests/test_firebolt_webapp.py.
        """
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


async def probe_web(url: str, timeout: float = 2.0) -> str:
    """
    FunctionName: probe_web
    Description: Classifies the HTTP endpoint as the app service, closed, or another service.
    Parameters:
        url: URL to request
        timeout: request timeout in seconds
        Returns: str: "service", "closed", or "other".
        Used by: host_services and tests/test_firebolt_webapp.py, tests/test_provision.py, and
                 tests/test_pytest_plugin.py.
    """
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            response = await client.get(url)
    except httpx.ConnectError:
        return "closed"
    except httpx.HTTPError:
        return "other"
    return "service" if response.status_code == 200 and TITLE in response.text else "other"


def web_service(directory: Path) -> Service:
    """
    FunctionName: web_service
    Description: Creates the shared-service definition for serving a built web app.
    Parameters:
        directory: built dist directory
        Returns: Service definition for the web app server.
        Used by: serve_web_app and host_services.
    """
    return Service(
        kind="firebolt_web_app", label="Firebolt Certification web server", url=http_url, probe=probe_web,
        command=lambda host, port: [
            sys.executable, "-m", "firebolt_cert.host_services", "web", "--dir", str(directory), "--host", host,
            "--port", str(port)],
        busy="is in use by something that is not the Firebolt Certification App. Free the port or set "
             '"firebolt_web_app_port" (the bolt package URL must use the same port)')


def web_address(config: dict) -> tuple[str, int]:
    """
    FunctionName: web_address
    Description: Chooses the web server host and port from firebolt_web_app configuration.
    Parameters:
        config: loaded configuration
        Returns: Tuple of host string and port integer.
        Used by: host_services and provision.entry_url.
    """
    web_app = config
    return (web_app.get("firebolt_web_app_host") or local_address_for(urlsplit(config["device_url"]).hostname),
            5173 if config.get("firebolt_tm_url") else web_app["firebolt_web_app_port"])


async def acquire_hosted(config: dict, key: str, acquire_port: Callable[[int], Awaitable[Lease]]) -> Lease:
    """Retry only occupied ports for direct hosting; TM proxy targets remain fixed."""
    port = config[key]
    while port <= 65535:
        try:
            lease = await acquire_port(port)
        except PortInUseError:
            if config.get("firebolt_tm_url") or port == 65535:
                raise
            log(logging.WARNING, f"{key} {port} is occupied; trying {port + 1}")
            port += 1
        else:
            config[key] = port
            return lease
    raise RuntimeError(f"No available port for {key}")


async def acquire_broker(config: dict) -> Lease:
    """Acquire a broker and retain its actual port in the run configuration."""
    host, port = broker_address(config)
    config["firebolt_broker_port"] = port
    return await acquire_hosted(config, "firebolt_broker_port",
                                lambda candidate: acquire(host, candidate, config["request_timeout_seconds"] + 10))


async def acquire_web(config: dict, dist: Path) -> Lease:
    """Acquire the web server and retain its actual port in the run configuration."""
    config["firebolt_web_app_port"] = web_address(config)[1]

    async def acquire_port(port: int) -> Lease:
        candidate = {**config, "firebolt_web_app_port": port}
        return await acquire_web_at_port(candidate, dist)

    return await acquire_hosted(config, "firebolt_web_app_port", acquire_port)


async def acquire_web_at_port(config: dict, dist: Path) -> Lease:
    """
    FunctionName: acquire_web
    Description: Reuses the web app server if it already answers at its configured address, otherwise
                 starts it with `npm run preview -- --port <port>` from the source directory.
    Parameters:
        config: loaded configuration
        dist: built web-app dist directory
        Returns: Lease for the shared web server.
        Used by: session.Session.open_web and host_services.
    """
    host, port = web_address(config)
    url = http_url(host, port)
    timeout = config["request_timeout_seconds"] + 10
    npm = shutil.which("npm")
    source = Path(config["firebolt_web_app_source"])
    if not (source / "package.json").is_file() or npm is None:
        # Nothing to run `npm run preview` from: fall back to serving the prebuilt dist.
        return await acquire(host, port, timeout, web_service(dist))
    directory = runtime_dir(host, port, "firebolt_web_app") if fcntl else None
    gate = open(directory / "gate.lock", "a+") if directory else None
    try:
        if gate:
            await lock(gate, True, timeout)
        state = await probe_web(url)
        if state == "service":
            log(logging.INFO, f"Firebolt Certification web server already running at {url}", url=url)
            return Lease(url, False, None, None)
        if state == "other":
            raise PortInUseError(f"{url} {web_service(dist).busy}")
        check_port_available("0.0.0.0", port)
        # Same as: npm run preview -- --port <port> (vite preview serves the dist built by ensure_built
        # and, through the package script, listens on all interfaces so the host IP works).
        log_path = (directory or source) / ("firebolt_web_app.log" if directory else BUILD_LOG)
        with open(log_path, "ab") as output:
            process = subprocess.Popen(
                [npm, "run", "preview", "--", "--port", str(port), "--strictPort"], cwd=source, stdin=subprocess.DEVNULL,
                stdout=output, stderr=output, start_new_session=True, close_fds=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await probe_web(url) == "service":
                log(logging.INFO, f"Firebolt Certification web server started at {url}", url=url, pid=process.pid)
                return Lease(url, True, None, None)
            if process.poll() is not None:
                if await probe_web(url) == "other":
                    raise PortInUseError(f"{url} {web_service(dist).busy}")
                tail = log_path.read_text(errors="replace").strip().splitlines()[-3:]
                raise RuntimeError(f"`npm run preview` exited with code {process.returncode} before {url} "
                                   f"answered: {' | '.join(tail)}")
            await asyncio.sleep(0.5)
        raise TimeoutError(f"The Firebolt Certification web server did not answer at {url} in time; "
                           f"see {log_path}")
    finally:
        if gate:
            gate.close()


@dataclass
class HostServices:
    """
    ClassName: HostServices
    Description: Collects host-service status lines, problems, and acquired leases.
    Used by: bring_up returns this result to provision.run_setup.
    """

    lines: list[str] = field(default_factory=list)
    problems: int = 0
    leases: list[Lease] = field(default_factory=list)

    def release(self) -> None:
        """
        FunctionName: release
        Description: Releases all service leases held by this result.
        Parameters: none.
        Returns: None.
        Used by: bring_up when service checks or startup raise an exception; provision.run_setup.
        """
        while self.leases:
            self.leases.pop().release()


def how_it_runs(lease: Lease, record: dict | None) -> str:
    """
    FunctionName: how_it_runs
    Description: Describes whether an available service was started by this run or another.
    Parameters:
        lease: Lease describing the service acquired by this run.
        record: Existing managed-service record, if one is present.
    Returns: Human-readable service ownership status.
    Used by: broker_part, web_part.
    """
    if lease.started:
        return "started"
    if record is None:
        return "already running (not started by this run)"
    return "already running (started by another pytest run)"


async def broker_part(config: dict, start: bool, result: HostServices) -> None:
    """
    FunctionName: broker_part
    Description: Checks an external broker or checks/acquires the configured managed broker.
    Parameters:
        config: Certification config containing broker address and timeouts.
        start: Whether to acquire and start the managed service if it is absent.
        result: Status accumulator updated with messages, issues, and leases.
    Returns: None.
    Used by: bring_up.
    """
    if "broker_url" in config:
        url = config["broker_url"]
        state = await probe(url)
        if state == "broker":
            result.lines.append(f"Status: SUCCESS - Broker: the external broker at {url} answers")
            return
        what = "nothing answers" if state == "closed" else "something that is not a broker answers"
        result.problems += 1
        result.lines.append(
            f"Status: ERROR - Broker: {what} at {url}. It is an external broker (broker_url), "
            "so it is not started here. Start it before running pytest, or remove broker_url to let "
            "pytest start a broker.")
        return
    host, port = broker_address(config)
    url = ws_url(host, port)
    if not start:
        state = await probe(url)
        if state == "other":
            result.problems += 1
            result.lines.append(f"Status: ERROR - Broker: {url} is in use by something that is not "
                                "a broker")
        else:
            result.lines.append(f"Status: {'SUCCESS' if state == 'broker' else 'INFO'} - "
                                f"Broker: {'running' if state == 'broker' else 'not running now'} at {url}"
                                + ("" if state == "broker" else "; a run starts it on demand"))
        return
    try:
        lease = await acquire_broker(config)
    except (RuntimeError, TimeoutError) as error:
        result.problems += 1
        result.lines.append(f"Status: ERROR - Broker: {error} (URL: {url})")
        return
    result.leases.append(lease)
    port = config["firebolt_broker_port"]
    url = lease.url
    status = how_it_runs(lease, running_service(BROKER, host, port))
    result.lines.append(f"Status: SUCCESS - Broker: {status} at {url} and answers")


async def web_part(config: dict, dist: Path | None, entry: str, start: bool, result: HostServices) -> None:
    """
    FunctionName: web_part
    Description: Checks or starts the hosted firebolt_webapp web app and validates its entry page.
    Parameters:
        config: Certification config containing web-app host and source settings.
        dist: Built web-app distribution directory, if available.
        entry: Entry URL the device is expected to load.
        start: Whether to acquire and start the managed service if needed.
        result: Status accumulator updated with messages, issues, and leases.
    Returns: None.
    Used by: bring_up.
    """
    web_app = config
    if not web_app.get("firebolt_web_app_source"):
        result.lines.append(f'Status: WARNING - Firebolt Certification web server: not hosted by this tool '
                            f'(no "firebolt_web_app_source"); the device '
                            f"must find Firebolt Certification at {entry.split('?')[0]}")
        return
    host, port = web_address(config)
    url = http_url(host, port)
    if not start:
        state = await probe_web(url)
        if state == "other":
            result.problems += 1
            result.lines.append(f"Status: ERROR - Firebolt Certification web server: {url} is in use by "
                                "something that is not the Firebolt Certification App")
        else:
            result.lines.append(f"Status: {'SUCCESS' if state == 'service' else 'INFO'} - "
                                "Firebolt Certification web server: "
                                f"{'serving' if state == 'service' else 'not running now'} at {url}"
                                + ("" if state == "service" else "; a run starts it on demand"))
        return
    if dist is None:
        result.problems += 1
        result.lines.append(f"Status: ERROR - Firebolt Certification web server: not started at {url} "
                            "because the web app is not built")
        return
    try:
        lease = await acquire_web(config, dist)
    except (RuntimeError, TimeoutError) as error:
        result.problems += 1
        result.lines.append(f"Status: ERROR - Firebolt Certification web server: {error} (URL: {url})")
        return
    result.leases.append(lease)
    url = lease.url
    status = how_it_runs(lease, None)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            response = await client.get(f"{url}/")
        served = response.status_code == 200 and TITLE in response.text
        detail = f"GET of the web server returns {response.status_code}" + (
            "" if served else ", not the Firebolt Certification page")
    except httpx.HTTPError as error:
        served, detail = False, f"GET of the web server failed: {type(error).__name__}: {error}"
    if not served:
        result.problems += 1
    result.lines.append(f"Status: {'SUCCESS' if served else 'FAILURE'} - "
                        f"Firebolt Certification web server: {status} at {url}; {detail}"
                        + (" (the Firebolt Certification page)" if served else ""))


async def bring_up(config: dict, dist: Path | None, entry: str, *, start: bool,
                   out: Callable[[str], None] | None = None) -> HostServices:
    """
    FunctionName: bring_up
    Description: Starts or checks the broker and firebolt_webapp web server and optionally emits status lines.
    Parameters:
        config: Certification config for both host services.
        dist: Built web-app distribution directory, if available.
        entry: firebolt_webapp web-app entry URL.
        start: Whether to acquire and start services that are not already running.
        out: Optional callback receiving status lines as they are generated.
    Returns: HostServices with status, problems, and acquired leases.
    Used by: provision.run_setup.
    Services started here stop by themselves once no run uses them.
    """
    result = HostServices()
    try:
        await web_part(config, dist, entry, start, result)
        if out:
            for line in result.lines:
                out(line)
            out(section_title("Hosting Broker"))
        previous = len(result.lines)
        await broker_part(config, start, result)
        if out:
            for line in result.lines[previous:]:
                out(line)
    except BaseException:
        result.release()
        raise
    return result


async def serve_broker(host: str, port: int) -> None:
    """
    FunctionName: serve_broker
    Description: Starts the shared pub/sub broker and keeps it running until no run holds a lease
        for the grace period, then shuts it down.
    Parameters:
        host: address the broker listens on.
        port: TCP port the broker listens on.
    Returns: None (coroutine completes when the broker has gone idle and stopped).
    Used by: main() for the `broker` subcommand.
    """
    await serve_until_idle(host, port, BROKER, Broker(host, port))


async def serve_web_app(directory: str, host: str, port: int) -> None:
    """
    FunctionName: serve_web_app
    Description: Serves the built Firebolt web app directory over HTTP and keeps it running until
        no run holds a lease for the grace period, then shuts it down.
    Parameters:
        directory: folder with the built web app (the `dist/` of firebolt_web_app_source).
        host: address the web server listens on.
        port: TCP port the web server listens on.
    Returns: None (coroutine completes when the server has gone idle and stopped).
    Used by: main() for the `web` subcommand.
    """
    service = web_service(Path(directory))
    await serve_until_idle(host, port, service, WebServer(host, port, directory))


def main() -> None:
    """
    FunctionName: main
    Description: Parses the command line and runs the selected service in a new event loop.
    Parameters: none; reads sys.argv: `broker --host H --port P` or `web --dir DIR --host H --port P`.
    Returns: None (blocks until the service exits).
    Used by: the `python -m firebolt_cert.host_services` command that
        BROKER and web_service build and spawn.
    """
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="service", required=True)
    broker = subparsers.add_parser("broker")
    broker.add_argument("--host", required=True)
    broker.add_argument("--port", required=True, type=int)
    web = subparsers.add_parser("web")
    web.add_argument("--dir", required=True)
    web.add_argument("--host", required=True)
    web.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
    if args.service == "broker":
        asyncio.run(serve_broker(args.host, args.port))
    else:
        asyncio.run(serve_web_app(args.dir, args.host, args.port))


if __name__ == "__main__":
    main()
