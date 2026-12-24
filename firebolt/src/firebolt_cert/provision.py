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
FileName: provision.py

Purpose: Install the Firebolt Certification app package on a device when needed, and check its setup.
    It queries installed packages, copies and installs a configured bolt package when absent, and
    records the entry URL used so host or port changes can be reported.

Used by: session.Session.open_web, pytest_plugin provisioning hooks via run_setup, and references.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from .diagnostics import log, section_title
from . import host_services
from .host_services import WebError, bring_up, broker_address, ensure_built, http_url, web_address, ws_url
from .reporting import Redactor, timestamp
from .transport import Device, ProtocolError

LIST_METHOD = "org.rdk.AppPackageManager.listPackages"
FALLBACK_LIST_METHOD = "org.rdk.AppManager.getInstalledApps"
INSTALL_METHOD = "org.rdk.AppPackageManager.install"
INSTALL_VERSION = "0.1.0"
UNINSTALL_METHOD = "org.rdk.AppPackageManager.uninstall"
ADDRESSES_METHOD = "DeviceInfo.1.addresses"
STATE_ENV = "FIREBOLT_CERT_STATE_DIR"


class ProvisionError(RuntimeError):
    """
    FunctionName: ProvisionError
    Description: Signals that provisioning cannot continue and carries actionable guidance.
    Parameters:
        none
        Returns: ProvisionError exception.
        Used by: provision, run_setup, and provisioning helpers.
    """


def notice(message: str, **details) -> None:
    """
    FunctionName: notice
    Description: Logs a user-visible provisioning notice with structured details.
    Parameters:
        message: notice text
        details: additional structured log fields
        Returns: None.
        Used by: ensure_topic, copy_to_device, and provision.
    """
    log(logging.INFO, message, notice=True, **details)


def device_host(config: dict) -> str:
    """
    FunctionName: device_host
    Description: Returns the hostname from the configured device URL.
    Parameters:
        config: loaded configuration
        Returns: str, device hostname.
        Used by: discover_mac, state_file, manual_steps, bolt_problem, copy_to_device, and provision;
                 references.
    """
    return urlsplit(config["device_url"]).hostname


def unreachable(config: dict, error: Exception) -> ProvisionError:
    """
    FunctionName: unreachable
    Description: Builds an actionable provisioning error for a device communication failure.
    Parameters:
        config: loaded configuration
        error: underlying request or protocol error
        Returns: ProvisionError.
        Used by: discover_mac, list_packages, and call_device.
    """
    return ProvisionError(f"Cannot reach the device at {config['device_url']}: "
                          f"{type(error).__name__}: {str(error) or 'no response'}. Check device_ip and "
                          "thunder_port (or legacy device_url), and that the device is on the network.")


async def discover_mac(config: dict, device: Device) -> str:
    """Read and normalize the eth0 MAC, matching the web app's DeviceIdentity rules."""
    try:
        body = await device.call(ADDRESSES_METHOD, {})
    except (httpx.HTTPError, ProtocolError) as error:
        raise unreachable(config, error) from error
    entries = body.get("result")
    if not isinstance(entries, list):
        raise ProvisionError(f"{ADDRESSES_METHOD} returned an unexpected response")
    candidates = [entry for entry in entries if isinstance(entry, dict)
                  and isinstance(entry.get("name"), str)
                  and entry["name"].strip().lower() == "eth0"]
    if not candidates:
        raise ProvisionError(f'Interface "eth0" not found in {ADDRESSES_METHOD}')
    macs = set()
    for entry in candidates:
        value = entry.get("mac")
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{2}([:-][0-9a-f]{2}){5}", value.strip(), re.I):
            continue
        hex_mac = re.sub("[:-]", "", value.strip()).upper()
        if hex_mac not in ("0" * 12, "F" * 12):
            macs.add(":".join(hex_mac[index:index + 2] for index in range(0, 12, 2)))
    if not macs:
        raise ProvisionError('Interface "eth0" has no usable MAC address')
    if len(macs) > 1:
        raise ProvisionError('Interface "eth0" has ambiguous MAC addresses')
    return next(iter(macs))


async def ensure_topic(config: dict, device: Device) -> str:
    """Derive the internal broker topic ID from Thunder; never use a configured override."""
    mac = await discover_mac(config, device)
    config["topic_id"] = mac.replace(":", "")
    notice(f"Discovered eth0 device MAC {mac}; using broker topic ID {config['topic_id']}")
    return mac


def entry_url(config: dict, mac: str | None) -> str:
    """
    FunctionName: entry_url
    Description: Builds the entry URL required by the installed Firebolt Certification package.
    Parameters:
        config: loaded configuration
        mac: device MAC address, if known
        Returns: str, app entry URL with broker and device identifiers.
        Used by: compute_entry_url and provision.
    """
    host, port = web_address(config)
    # firebolt_tm_url is the nginx address the device uses; the web app is served under
    # /firebolt and the broker under /firebolt-broker (ws:// or wss:// to match). The host/port above are only
    # where the services listen on this machine.
    tm_url = config.get("firebolt_tm_url", "").rstrip("/")
    if config.get("firebolt_web_app_host"):
        base = http_url(host, port)
    elif tm_url:
        base = f"{tm_url}/firebolt"
    else:
        base = http_url(host, port)
    # The device uses the TM proxy, even after the framework acquires an internal broker URL.
    broker = f"{'ws' + tm_url[4:]}/firebolt-broker" if tm_url else (
        config["broker_url"] if "broker_url" in config else ws_url(*broker_address(config)))
    parameters = [("broker_url", broker), ("appId", config["firebolt_cert_app_id"]), ("x", "0.1")]
    # Colons and slashes are legal in a query and keep the URL readable; anything that could end or
    # split a value (& # ? = space %) is still escaped.
    query = "&".join(f"{name}={quote(value, safe=':/')}" for name, value in parameters)
    return f"{base}/?{query}"


async def compute_entry_url(config: dict) -> str:
    """
    FunctionName: compute_entry_url
    Description: Computes an app entry URL, querying the device for its MAC if needed.
    Parameters:
        config: loaded configuration
        Returns: str, app entry URL.
        Used by: tests/test_provision.py.
    """
    device = Device(config)
    try:
        return entry_url(config, await ensure_topic(config, device))
    finally:
        await device.close()


def state_dir() -> Path:
    """
    FunctionName: state_dir
    Description: Returns the framework provisioning state directory, honoring its environment
                 override.
    Parameters:
        none
        Returns: Path to the state directory.
        Used by: state_file, copy_to_device, and references.
    """
    return Path(os.environ.get(STATE_ENV) or Path.home() / ".firebolt_cert")


def state_file(config: dict) -> Path:
    """
    FunctionName: state_file
    Description: Builds the per-device and per-app provisioning record path.
    Parameters:
        config: loaded configuration
        Returns: Path to the JSON state file.
        Used by: read_state, write_state, references, and tests/test_provision.py.
    """
    base = state_dir()

    def safe(text: str) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", text)

    return base / "provisioned" / f"{safe(device_host(config))}__{safe(config['firebolt_cert_app_id'])}.json"


def read_state(config: dict) -> dict:
    """
    FunctionName: read_state
    Description: Reads the local provisioning record, returning an empty mapping if unavailable or
                 invalid.
    Parameters:
        config: loaded configuration
        Returns: dict, saved state or an empty mapping.
        Used by: provision.
    """
    try:
        return json.loads(state_file(config).read_text())
    except (OSError, ValueError):
        return {}


def write_state(config: dict, record: dict) -> None:
    """
    FunctionName: write_state
    Description: Persists the local provisioning record; logs rather than raising on filesystem
                 errors.
    Parameters:
        config: loaded configuration
        record: state mapping to save
        Returns: None.
        Used by: provision.
    """
    path = state_file(config)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2))
    except OSError as error:
        log(logging.WARNING, f"Could not record the Firebolt Certification installation at {path}: {error}")


async def list_packages(config: dict, device: Device) -> dict[str, dict]:
    """
    FunctionName: list_packages
    Description: Lists installed device packages, falling back to AppManager when necessary.
    Parameters:
        config: loaded configuration
        device: open device client
        Returns: dict mapping package IDs to package records.
        Used by: provision and wait_for_package.
    """
    try:
        body = await device.call(LIST_METHOD)
        entries = body.get("result")
        if not isinstance(entries, list):
            raise AssertionError(f"{LIST_METHOD} did not return a list")
        return {item["packageId"]: item for item in entries if isinstance(item, dict) and "packageId" in item}
    except (httpx.HTTPError, ProtocolError) as error:
        raise unreachable(config, error) from error
    except AssertionError as refusal:
        reason = refusal
    try:
        body = await device.call(FALLBACK_LIST_METHOD)
        entries = body.get("result")
        return {item["appId"]: {"packageId": item["appId"], "version": item.get("versionString"),
                                "state": "INSTALLED"}
                for item in entries if isinstance(item, dict) and "appId" in item}
    except (AssertionError, TypeError) as error:
        raise ProvisionError(f"The device cannot list its installed packages ({reason}; {FALLBACK_LIST_METHOD}: "
                             f"{error}).") from error
    except (httpx.HTTPError, ProtocolError) as error:
        raise unreachable(config, error) from error


def installed_package(packages: dict[str, dict], app_id: str) -> dict | None:
    """
    FunctionName: installed_package
    Description: Returns an app package only when its state is INSTALLED.
    Parameters:
        packages: package records keyed by package ID
        app_id: package identifier to find
        Returns: Package record, or None if absent or not installed.
        Used by: provision and wait_for_package.
    """
    package = packages.get(app_id)
    return package if package and package.get("state", "INSTALLED") == "INSTALLED" else None


def install_params(config: dict, remote: str) -> dict:
    """
    FunctionName: install_params
    Description: Builds install parameters using the fixed Firebolt package version 0.3.2.
    Parameters:
        config: loaded configuration
        remote: package path on the device
        Returns: dict of install request parameters.
        Used by: manual_steps and provision.
    """
    return {"packageId": config["firebolt_cert_app_id"], "version": INSTALL_VERSION,
            "additionalMetadata": [{"name": "type", "value": "native/dac-app"}], "fileLocator": remote}


def remote_path(config: dict, bolt: str | Path) -> str:
    """
    FunctionName: remote_path
    Description: Builds the remote device path for a package file.
    Parameters:
        config: loaded configuration
        bolt: local package path
        Returns: str, remote file path.
        Used by: manual_steps and copy_to_device.
    """
    return f"{config['firebolt_web_app_remote_dir'].rstrip('/')}/{Path(bolt).name}"


def manual_steps(config: dict, bolt: str | Path) -> str:
    """
    FunctionName: manual_steps
    Description: Builds shell commands for manually copying and installing the configured package.
    Parameters:
        config: loaded configuration
        bolt: local package path
        Returns: str, manual scp and HTTP request commands.
        Used by: copy_to_device.
    """
    web_app, host = config, device_host(config)
    target = f"[{host}]" if ":" in host else host
    request = {"jsonrpc": "2.0", "id": 1, "method": INSTALL_METHOD,
               "params": install_params(config, remote_path(config, bolt))}
    return (f"  scp -O {bolt} {web_app['firebolt_web_app_ssh_user']}@{target}:{web_app['firebolt_web_app_remote_dir'].rstrip('/')}/\n"
            f"  curl -d '{json.dumps(request)}' {config['device_url']}")


def bolt_problem(config: dict, url: str) -> str | None:
    """
    FunctionName: bolt_problem
    Description: Explains why the package cannot be installed and how to fix the configuration.
    Parameters:
        config: loaded configuration
        url: required app entry URL
        Returns: str problem description, or None when the package is ready to install.
        Used by: provision.
    """
    web_app, app_id = config, config["firebolt_cert_app_id"]
    creation = (f"Create the Firebolt Certification bolt package with this entry URL:\n  {url}\n"
                'then copy it to this machine and configure it:\n  "firebolt_web_app_bolt": "/path/to/app.bolt"')
    if not web_app.get("firebolt_web_app_bolt"):
        return (f"The Firebolt Certification package '{app_id}' is not installed on {device_host(config)} "
                "and no bolt package is "
                f"configured.\n{creation}\nIt is then copied to the device and installed once.")
    if not Path(web_app["firebolt_web_app_bolt"]).is_file():
        return (f"The Firebolt Certification package '{app_id}' is not installed on {device_host(config)} "
                "and the configured bolt "
                f"package {web_app['firebolt_web_app_bolt']} does not exist.\n{creation}")
    return None


async def copy_to_device(config: dict, bolt: Path) -> str:
    """
    FunctionName: copy_to_device
    Description: Copies the bolt package to the device over SSH and returns its remote path.
    Parameters:
        config: loaded configuration
        bolt: local package path
        Returns: str, remote package path; raises ProvisionError on copy failure.
        Used by: provision.
    """
    web_app, host = config, device_host(config)
    target = f"[{host}]" if ":" in host else host
    destination = f"{web_app['firebolt_web_app_ssh_user']}@{target}:{web_app['firebolt_web_app_remote_dir'].rstrip('/')}/"
    # The device's SSH host key goes into this tool's own file, never into the user's ~/.ssh/known_hosts.
    known_hosts = state_dir() / "known_hosts"
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    # Embedded devices may provide SCP but no SFTP subsystem.
    command = ["scp", "-O", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=no",
               "-o", f"UserKnownHostsFile={os.devnull}", "-o", "LogLevel=ERROR", "-P", str(web_app["firebolt_web_app_ssh_port"]), str(bolt), destination]
    notice(f"Copying {bolt} to {destination}")
    log(logging.INFO, "Running scp", command=" ".join(command))
    fallback = f"Copy and install it by hand:\n{manual_steps(config, bolt)}"
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        output, _ = await asyncio.wait_for(process.communicate(), web_app["firebolt_web_app_install_timeout_seconds"])
    except FileNotFoundError as error:
        raise ProvisionError(f"scp was not found on this machine. {fallback}") from error
    except TimeoutError as error:
        process.kill()
        await process.wait()
        raise ProvisionError(f"Copying the bolt package timed out after {web_app['firebolt_web_app_install_timeout_seconds']}s. "
                             f"{fallback}") from error
    if process.returncode != 0:
        text = output.decode(errors="replace")
        tail = "\n".join(text.strip().splitlines()[-6:])
        changed = (f"\nThe device's SSH host key changed (for example after a reflash). Remove the old key with: "
                   f"ssh-keygen -f {known_hosts} -R {host}\nand run again." if "HOST IDENTIFICATION HAS CHANGED" in text
                   else "")
        raise ProvisionError(f"scp failed (exit code {process.returncode}):\n{tail}{changed}\nIt needs SSH access "
                             f"to {destination.split(':')[0]} without a password prompt (an SSH key, or an empty "
                             f"root password). {fallback}")
    return remote_path(config, bolt)


async def wait_for_package(config: dict, device: Device, present: bool) -> dict | None:
    """
    FunctionName: wait_for_package
    Description: Polls until the configured package is installed or removed as requested.
    Parameters:
        config: loaded configuration
        device: open device client
        present: whether the package should be installed
        Returns: Installed package record when present, otherwise None; raises ProvisionError on timeout.
        Used by: provision.
    """
    timeout = config["firebolt_web_app_install_timeout_seconds"]
    deadline = time.monotonic() + timeout
    last = "not listed"
    while True:
        packages = await list_packages(config, device)
        package = installed_package(packages, config["firebolt_cert_app_id"])
        last = packages[config["firebolt_cert_app_id"]].get("state", "listed") if config["firebolt_cert_app_id"] in packages else "not listed"
        if (package is not None) == present:
            return package
        if time.monotonic() >= deadline:
            wanted = "listed as INSTALLED" if present else "removed"
            raise ProvisionError(f"The package '{config['firebolt_cert_app_id']}' was not {wanted} on the device within "
                                 f"{timeout}s (last state: {last}). Check the device logs, or "
                                 f"raise firebolt_web_app_install_timeout_seconds.")
        await asyncio.sleep(config["poll_interval_seconds"])


async def call_device(config: dict, device: Device, method: str, params: dict, action: str) -> None:
    """
    FunctionName: call_device
    Description: Calls a device API method using the configured install timeout and translates errors.
    Parameters:
        config: loaded configuration
        device: open device client
        method: device API method
        params: request parameters
        action: action name for refusal errors
        Returns: None; raises ProvisionError when the call fails.
        Used by: provision.
    """
    try:
        await device.call(method, params, level=logging.INFO,
                          timeout=config["firebolt_web_app_install_timeout_seconds"])
    except AssertionError as error:
        raise ProvisionError(f"The device refused to {action}: {error}") from error
    except (httpx.HTTPError, ProtocolError) as error:
        raise unreachable(config, error) from error


def sha256(path: Path) -> str:
    """
    FunctionName: sha256
    Description: Calculates the SHA-256 digest of a file in chunks.
    Parameters:
        path: file to hash
        Returns: str, lowercase hexadecimal digest.
        Used by: provision.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def provision(config: dict, device: Device, evidence: list, *, check_only: bool = False,
                    reinstall: bool = False, out: Callable[[str], None] | None = None) -> dict:
    """
    FunctionName: provision
    Description: Checks the app installation and, when needed, copies and installs its package.
    Parameters:
        config: loaded configuration, may receive a discovered topic_id
        device: open device client
        evidence: list receiving provisioning evidence
        check_only: whether to report issues without changing the device
        reinstall: whether to uninstall and reinstall an existing package
        out: optional callback for user-facing output
        Returns: dict describing installation status, entry URL, and actions; may raise ProvisionError.
        Used by: session.Session.open_web and run_setup.
    """
    app_id, host = config["firebolt_cert_app_id"], device_host(config)
    if out:
        out(section_title(f'Checking if the app "{app_id}" is installed on the device'))
    step = {"phase": "provision", "step": "installed-check", "status": "FAILURE"}
    evidence.append(step)
    package = installed_package(await list_packages(config, device), app_id)
    step.update(status="SUCCESS", installed=package is not None)
    if package:
        step["version"] = package.get("version")
    url = entry_url(config, await ensure_topic(config, device))
    if out:
        out(f"The URL to be launched on the device: {url}")
    result = {"firebolt_cert_app_id": app_id, "device": host, "installed": package is not None, "entry_url": url, "actions": []}
    if package:
        result["version"] = package.get("version")
    if package and reinstall and not check_only:
        notice(f"Uninstalling '{app_id}' from {host} (reinstall requested)")
        await call_device(config, device, UNINSTALL_METHOD, {"packageId": app_id}, f"uninstall {app_id}")
        await wait_for_package(config, device, present=False)
        result["actions"].append("uninstalled")
        package = None
        result["installed"] = False
    if package:
        if out:
            out(f"Status: SUCCESS - App '{app_id}' is installed, version {package.get('version')} on {host}")
        recorded = read_state(config).get("entry_url")
        if recorded and recorded != url:
            message = (f"Note: The local provisioning record contains {recorded}, but the current configuration "
                       f"requires {url}. This does not verify the installed package's URL. If its URL differs, "
                       "recreate the bolt package and run pytest with --firebolt-cert-reinstall.")
            if out:
                out(message)
            else:
                log(logging.WARNING, message)
        log(logging.INFO, f"'{app_id}' is already installed on {host}; nothing to provision",
            version=package.get("version"))
        if out:
            out(f"Note: Ensure the app has the URL {url}. The installed package's URL has not been verified.")
        return result
    problem = bolt_problem(config, url)
    if check_only:
        result["problem"] = problem
        if out:
            out(f"Status: ERROR - App '{app_id}' is NOT installed on {host}")
            out(problem or "A bolt package is configured; run without --check to install it.")
        return result
    if problem:
        raise ProvisionError(problem)
    if out:
        out(f"Status: INFO - App '{app_id}' is not installed; copying and installing the configured bolt package.")
    bolt = Path(config["firebolt_web_app_bolt"])
    notice(f"'{app_id}' is not installed on {host}; installing it from {bolt} (one-time setup)")
    install = {"phase": "provision", "step": "install", "status": "FAILURE"}
    evidence.append(install)
    remote = await copy_to_device(config, bolt)
    notice(f"Installing '{app_id}' {INSTALL_VERSION} from {remote}")
    await call_device(config, device, INSTALL_METHOD, install_params(config, remote), f"install {app_id}")
    package = await wait_for_package(config, device, present=True)
    install.update(status="SUCCESS", version=package.get("version"))
    write_state(config, {"entry_url": url, "bolt": str(bolt), "bolt_sha256": sha256(bolt),
                         "version": INSTALL_VERSION, "installed_at": timestamp()})
    notice(f"'{app_id}' is installed on {host}")
    if out:
        actions = ", ".join([*result["actions"], "copied", "installed"])
        out(f"Status: SUCCESS - App '{app_id}' is installed, version {package.get('version')} ({actions}) on {host}")
        out(f"Note: Ensure the app has the URL {url}. The installed package's URL has not been verified.")
    result.update(installed=True, version=package.get("version"))
    result["actions"] += ["copied", "installed"]
    return result


async def run_setup(config: dict, *, check_only: bool = False, reinstall: bool = False,
                    out: Callable[[str], None] | None = None) -> tuple[int, list[str]]:
    """
    FunctionName: run_setup
    Description: Checks device provisioning, builds the web app, and verifies required host services.
    Parameters:
        config: loaded configuration
        check_only: whether to check without building or starting services
        reinstall: whether to replace an installed package
        out: optional callback for user-facing output
        Returns: tuple of exit code and emitted report lines.
        Used by: pytest_plugin provisioning and provisioning-check hooks.
    """
    lines: list[str] = []
    redactor = Redactor(config)

    def emit(line: str) -> None:
        line = redactor.redact({"message": line})["message"]
        lines.append(line)
        log(logging.DEBUG, line, console=False)
        if out:
            out(line)

    emit(section_title("Firebolt Certification Provisioning"))
    if check_only:
        emit("Note: Check only; no packages are installed and no services are started.")
    if "firebolt_web_app_port" not in config:
        raise ProvisionError('The configuration has no Firebolt web app settings. Add, for example: '
                             '"firebolt_web_app_bolt": "/path/to/app.bolt", '
                             '"firebolt_web_app_source": "/path/to/web-app"')
    problems = 0
    device = Device(config)
    try:
        outcome = await provision(config, device, [], check_only=check_only, reinstall=reinstall, out=emit)
    finally:
        await device.close()
    if not outcome["installed"]:
        problems += 1
    emit(section_title("Hosting Firebolt Certification Web App"))
    dist = None
    if config.get("firebolt_web_app_source"):
        try:
            dist, status = await ensure_built(config["firebolt_web_app_source"], check_only=check_only)
        except WebError as error:
            problems += 1
            emit(f"Status: ERROR - Firebolt Certification web app: {error}")
        else:
            log(logging.INFO, f"Firebolt Certification web app: {status}", dist=str(dist))
            if check_only:
                emit(f"Status: INFO - Firebolt Certification web app: {status}")
    # Check that the host services needed by a test run are usable; tests start them on demand.
    services = await bring_up(config, dist, outcome["entry_url"], start=not check_only,
                              out=emit)
    try:
        problems += services.problems
        if not check_only:
            record_host_services(config, services.leases)
        actual_entry = entry_url(config, None)
        if actual_entry != outcome["entry_url"]:
            emit(f"Status: WARNING - Hosting ports changed. The bolt package must load {actual_entry}; "
                 "recreate it if its entry URL differs.")
    finally:
        services.release()
    return (1 if problems else 0), lines


def record_host_services(config: dict, leases: list) -> None:
    """Remember actual endpoints, including ports selected after a collision."""
    record = read_state(config)
    endpoints = record.setdefault("host_services", {})
    for lease in leases:
        kind = "broker" if urlsplit(lease.url).scheme in ("ws", "wss") else "web"
        endpoints[kind] = lease.url
    write_state(config, record)


async def run_teardown(config: dict, *, out: Callable[[str], None] | None = None) -> tuple[int, list[str]]:
    """Close the app and stop local servers, retaining the installed package and reports."""
    if config.get("firebolt_tm_url"):
        raise ProvisionError("Deprovision is for standalone terminal hosting, not TDK/TM-managed services")
    lines = []
    redactor = Redactor(config)

    def emit(line: str) -> None:
        line = redactor.redact({"message": line})["message"]
        lines.append(line)
        log(logging.INFO, line)
        if out:
            out(line)

    emit(section_title("Firebolt Certification Deprovisioning"))
    emit("Warning: this closes the app if loaded and stops listeners on the selected ports, including active/shared servers.")
    problems = 0
    device = Device(config)
    try:
        body = await device.call("org.rdk.AppManager.getLoadedApps",
                                 timeout=config["request_timeout_seconds"])
        apps = body.get("result")
        if not isinstance(apps, list) or any(
            not isinstance(app, dict) or not isinstance(app.get("appId"), str)
            or not isinstance(app.get("lifecycleState"), str) for app in apps
        ):
            raise ProvisionError("org.rdk.AppManager.getLoadedApps returned an invalid app-state list")
        app_id = config["firebolt_cert_app_id"]
        if any(app["appId"] == app_id for app in apps):
            await call_device(config, device, "org.rdk.AppManager.closeApp", {
                **config.get("close_params", {}), "appId": app_id,
            }, "close certification app")
            emit(f"Status: SUCCESS - Closed app '{app_id}' (package retained)")
        else:
            emit(f"Status: INFO - App '{app_id}' is not loaded; skipping app closure")
    except (AssertionError, ProtocolError, OSError, RuntimeError, ValueError, TimeoutError, httpx.HTTPError) as error:
        problems += 1
        emit(f"Status: ERROR - Could not close app: {error}")
    finally:
        await device.close()
    endpoints = read_state(config).get("host_services", {})
    targets = []
    if config.get("broker_url"):
        address = urlsplit(config["broker_url"])
        targets.append(("broker", address.hostname, address.port or (443 if address.scheme == "wss" else 80),
                        host_services.BROKER))
    else:
        host, port = broker_address(config)
        targets.append(("broker", host, port, host_services.BROKER))
    if "firebolt_web_app_port" in config:
        host, port = web_address(config)
        targets.append(("web", host, port, host_services.web_service(
            Path(config.get("firebolt_web_app_source", ".")) / "dist")))
    for kind, host, port, service in targets:
        try:
            if kind in endpoints and not (kind == "broker" and config.get("broker_url")):
                address = urlsplit(endpoints[kind])
                if not address.hostname or not address.port:
                    raise ProvisionError(f"Invalid saved {kind} endpoint: {endpoints[kind]}")
                host, port = address.hostname, address.port
            status = await host_services.stop_service(
                host, port, service, config["request_timeout_seconds"])
            emit(f"Status: INFO - {status}")
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            problems += 1
            emit(f"Status: ERROR - Could not stop {kind}: {error}")
    return (1 if problems else 0), lines
