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
FileName: session.py

Purpose: Owns one device session's broker/web leases, clients, app launch, and readiness.

Used by: runner.run and pytest_plugin.FireboltCertState.device create and close DeviceSession.

Every session owns its clients and its evidence and shares no module-level state. Without a
configured `broker_url` all sessions on this host share one broker (see host_services), so
several sessions for different devices can run at once, in separate processes or in separate
threads/tasks of one process. Topics keep their traffic apart.
"""

from __future__ import annotations

import asyncio
import logging

from . import host_services, provision
from .diagnostics import log
from .reporting import error_details
from .transport import Device, FireboltClient, ready


class DeviceSession:
    """
    ClassName: DeviceSession
    Description: Owns one device's setup, clients, service leases, launch, and cleanup lifecycle.
    Used by: runner.run and pytest_plugin.FireboltCertState.device.
    """

    def __init__(self, config: dict, evidence: list | None = None):
        """
        FunctionName: __init__
        Description: Initializes session configuration, evidence, and empty resource handles.
        Parameters:
            config: Device and certification configuration mapping.
            evidence: Optional list in which startup evidence is recorded.
        Returns: None.
        Used by: runner.run, pytest_plugin.FireboltCertState.device.
        """
        self.config = dict(config)
        self.evidence = [] if evidence is None else evidence
        self.lease: host_services.Lease | None = None
        self.web_lease: host_services.Lease | None = None
        self.entry_url: str | None = None
        self.dist = None
        self.firebolt: FireboltClient | None = None
        self.device: Device | None = None

    async def start(self) -> None:
        """
        FunctionName: start
        Description: Prepares services, launches the app, and requires firebolt_webapp readiness.
        Parameters: none.
        Returns: None.
        Used by: runner.run and pytest_plugin.FireboltCertState.device.
        A firebolt_web_app setup installs the package, builds the app if needed, acquires the broker
        and web server, then launches; callers must still await close() after a failure.
        """
        self.device = Device(self.config)
        await self.stage("checking the Firebolt Certification installation and web app", self.prepare())
        await self.stage("getting the broker", self.open_broker())
        await self.stage("starting the Firebolt Certification web server", self.open_web())
        self.firebolt = FireboltClient(self.config)
        try:
            await self.stage("launching the app and waiting for it to answer",
                             ready(self.config, self.device, self.firebolt, self.evidence))
        except TimeoutError as error:
            if self.entry_url:
                hint = (f"The Firebolt Certification package installed on the device must load {self.entry_url}; if it was created "
                        "with a different URL, create it again and run pytest with --firebolt-cert-reinstall.")
                error.hint = f"{error.hint}\n{hint}" if getattr(error, "hint", None) else hint
            raise

    @staticmethod
    async def stage(label: str, work) -> None:
        """
        FunctionName: stage
        Description: Runs one startup awaitable and labels any exception with its stage.
        Parameters:
            label: Human-readable stage name attached to unlabelled errors.
            work: Awaitable work for that startup stage.
        Returns: None.
        Used by: DeviceSession.start.
        """
        try:
            await work
        except Exception as error:
            if not getattr(error, "phase", None):
                error.phase = label
            raise

    async def prepare(self) -> None:
        """
        FunctionName: prepare
        Description: Provisions the configured app/topic and builds a configured web app.
        Parameters: none.
        Returns: None.
        Used by: DeviceSession.start through DeviceSession.stage.
        """
        if "firebolt_web_app_port" in self.config:
            self.entry_url = (await provision.provision(self.config, self.device, self.evidence))["entry_url"]
        else:
            await provision.ensure_topic(self.config, self.device)
        if self.config.get("firebolt_web_app_source"):
            self.dist, status = await host_services.ensure_built(self.config["firebolt_web_app_source"])
            log(logging.INFO, f"Firebolt Certification web app: {status}", dist=str(self.dist))

    async def open_web(self) -> None:
        """
        FunctionName: open_web
        Description: Acquires the hosted firebolt_webapp web server when the config has a source.
        Parameters: none.
        Returns: None.
        Used by: DeviceSession.start through DeviceSession.stage.
        """
        if self.config.get("firebolt_web_app_source"):
            self.web_lease = await host_services.acquire_web(self.config, self.dist)
            provision.record_host_services(self.config, [self.web_lease])
            previous_entry = self.entry_url
            self.entry_url = provision.entry_url(self.config, None)
            if previous_entry and previous_entry != self.entry_url:
                log(logging.WARNING, f"Hosting ports changed. The installed bolt package must load {self.entry_url}; "
                    "recreate it if its entry URL differs.")
            log(logging.INFO, f"Serving the Firebolt Certification web app at {self.web_lease.url}", entry_url=self.entry_url)

    async def open_broker(self) -> None:
        """
        FunctionName: open_broker
        Description: Acquires a shared broker lease unless an external broker URL is configured.
        Parameters: none.
        Returns: None.
        Used by: DeviceSession.start through DeviceSession.stage.
        """
        if "broker_url" in self.config:
            return
        self.lease = await host_services.acquire_broker(self.config)
        self.config["broker_url"] = self.lease.url
        provision.record_host_services(self.config, [self.lease])

    async def close(self) -> list[dict]:
        """
        FunctionName: close
        Description: Releases the app, clients, and service leases while collecting cleanup errors.
        Parameters: none.
        Returns: List of structured cleanup errors; cleanup failures are not raised.
        Used by: runner.run, pytest_plugin.FireboltCertState.device, and
            pytest_plugin.FireboltCertState.finish.
        """
        errors: list[dict] = []

        async def attempt(label: str, action) -> None:
            """
            FunctionName: attempt
            Description: Performs one cleanup action and records/logs any failure.
            Parameters:
                label: Resource name used in cleanup diagnostics.
                action: Async cleanup callable to invoke.
            Returns: None.
            Used by: DeviceSession.close.
            """
            try:
                await action()
            except Exception as error:
                errors.append(error_details(error))
                log(logging.ERROR, "Resource close failed", resource=label,
                    error=error_details(error), exc_info=True)

        async def close_app() -> None:
            """
            FunctionName: close_app
            Description: Closes the launched app through AppManager within the request timeout.
            Parameters: none.
            Returns: None.
            Used by: DeviceSession.close through attempt.
            """
            async with asyncio.timeout(self.config["request_timeout_seconds"]):
                await self.device.call("org.rdk.AppManager.closeApp", {
                    "appId": self.config["firebolt_cert_app_id"], **self.config.get("close_params", {})})

        launched = any(item.get("phase") == "launch" and item.get("status") == "SUCCESS"
                       for item in self.evidence)
        if self.device is not None and launched:
            await attempt("app", close_app)
        for label, resource in (("firebolt", self.firebolt), ("device", self.device)):
            if resource is not None:
                await attempt(label, resource.close)
        if self.web_lease is not None:
            web, self.web_lease = self.web_lease, None

            async def release_web() -> None:
                """
                FunctionName: release_web
                Description: Releases the captured firebolt_webapp web service lease.
                Parameters: none.
                Returns: None.
                Used by: DeviceSession.close through attempt.
                """
                web.release()

            await attempt("firebolt_webapp web lease", release_web)
            log(logging.DEBUG, "firebolt_webapp web server released; it stops once no run uses it", url=web.url)
        if self.lease is not None:
            lease, self.lease = self.lease, None

            async def release() -> None:
                """
                FunctionName: release
                Description: Releases the captured shared broker lease.
                Parameters: none.
                Returns: None.
                Used by: DeviceSession.close through attempt.
                """
                lease.release()

            await attempt("broker lease", release)
            log(logging.DEBUG, "Shared broker released; it stops once no run uses it", url=lease.url)
        self.firebolt = self.device = None
        return errors
