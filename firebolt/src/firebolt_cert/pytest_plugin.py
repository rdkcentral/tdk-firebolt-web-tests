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
FileName: pytest_plugin.py

Purpose: Integrates declarative JSON certification cases and provisioning with pytest.

Used by: conftest.py registers this plugin; pytest invokes its hooks.

Every JSON case becomes one pytest item (``suite.json::CASE_ID``), so pytest's selection,
markers, JUnit/HTML reporting and IDE integration apply while the cases stay plain JSON.

One isolated DeviceSession (shared-broker lease, app launch, firebolt_webapp readiness) is started lazily by
the first case that actually runs and is closed when the pytest session ends. Collection,
``--collect-only`` and all-skipped selections never touch the device. Each pytest process owns
its own clients, log and report; all processes on a host share one broker (kept apart by topic),
so several processes can target different devices at once. The async engine runs on a private
event loop thread; no pytest-asyncio setup is needed.

`--firebolt-cert-provision` (and its check/reinstall variants) add the one-time firebolt_webapp setup as a pytest
item named `provision` that runs before any case; see provision.py.
`--firebolt-cert-deprovision` runs a standalone `deprovision` item to close the app and stop
local broker/web listeners, without ownership or active-run checks.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path

import pytest

from .definitions import LOG_LEVELS, load_config, load_suite, read_json
from .diagnostics import log, provisioning_line, run_logging
from .host_services import WebError
from .provision import ProvisionError, run_setup, run_teardown
from .reporting import Redactor, attempt_failure, error_details, finish, format_error, run_summary
from .runner import Context, apply_outcome, execute_case, new_report, update_test_case_progress
from .session import DeviceSession

STATE = pytest.StashKey["FireboltCertState"]()


def text(error: dict) -> str:
    """
    FunctionName: text
    Description: Formats a structured error for a concise pytest failure message.
    Parameters:
        error: Error mapping containing type and message fields.
    Returns: Formatted error text.
    Used by: FireboltCertJsonFile.start_suite, FireboltCertJsonFile.teardown.
    """
    return f"{error['type']}: {error['message']}" if error["message"] else error["type"]


def pytest_addoption(parser: pytest.Parser) -> None:
    """
    FunctionName: pytest_addoption
    Description: Registers plugin command-line options and its configuration ini setting.
    Parameters:
        parser: Pytest's command-line and ini option parser.
    Returns: None.
    Used by: pytest's pytest_addoption hook.
    """
    group = parser.getgroup("firebolt_cert", "Firebolt certification (JSON cases)")
    group.addoption("--config", dest="firebolt_cert_config",
                    help="Firebolt Certification configuration JSON; enables collection of JSON cases/suites")
    group.addoption("--firebolt-cert-log-level", choices=LOG_LEVELS,
                    help="Optional Firebolt Certification diagnostics (default WARNING; debug file always has DEBUG)")
    group.addoption("--firebolt-cert-provision", action="store_true",
                    help="Run the one-time Firebolt Certification setup (install the bolt package if missing, build the web app) "
                         "as a test named 'provision' before any case; alone, it runs nothing else")
    group.addoption("--firebolt-cert-provision-check", action="store_true",
                    help="Like --firebolt-cert-provision but report only: the item fails if the Firebolt Certification package "
                         "is missing or its source is unusable, and nothing is changed")
    group.addoption("--firebolt-cert-reinstall", action="store_true",
                    help="Like --firebolt-cert-provision, but uninstall the Firebolt Certification package first and install the configured "
                         "bolt package again")
    group.addoption("--firebolt-cert-deprovision", action="store_true",
                    help="Close the certification app and stop all listeners on its local broker/web ports; "
                         "does not uninstall the app. Run without test paths.")
    parser.addini("firebolt_cert_config", help="Default firebolt_cert configuration JSON, relative to the rootdir")


def config_path(config: pytest.Config) -> Path | None:
    """
    FunctionName: config_path
    Description: Resolves the configured certification JSON path, if one was supplied.
    Parameters:
        config: Pytest configuration containing the option and ini value.
    Returns: Absolute or root-relative config path, or None when unset.
    Used by: pytest_configure, pytest_report_header, pytest_collect_file, FireboltCertState.load,
        FireboltCertJsonFile.collect, pytest_collection_modifyitems.
    """
    option, ini = config.getoption("firebolt_cert_config"), config.getini("firebolt_cert_config")
    value = option or ini
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else (config.invocation_params.dir if option else config.rootpath) / path


def provision_mode(config: pytest.Config) -> str | None:
    """
    FunctionName: provision_mode
    Description: Selects the requested provisioning mode, if provisioning was enabled.
    Parameters:
        config: Pytest configuration with provisioning options.
    Returns: 'check', 'reinstall', 'run', 'deprovision', or None.
    Used by: pytest_configure, pytest_collect_file, FireboltCertProvision.__init__,
        FireboltCertProvision.runtest, pytest_collection_modifyitems, pytest_collection_finish.
    """
    if config.getoption("firebolt_cert_deprovision"):
        return "deprovision"
    if config.getoption("firebolt_cert_provision_check"):
        return "check"
    if config.getoption("firebolt_cert_reinstall"):
        return "reinstall"
    return "run" if config.getoption("firebolt_cert_provision") else None


def get_state(config: pytest.Config) -> FireboltCertState:
    """
    FunctionName: get_state
    Description: Gets or creates the state shared by this pytest configuration.
    Parameters:
        config: Pytest configuration whose stash owns the state.
    Returns: The configuration's FireboltCertState.
    Used by: pytest_collection_finish, FireboltCertJsonFile.teardown, FireboltCertCase.runtest,
        FireboltCertProvision.runtest.
    """
    if STATE not in config.stash:
        config.stash[STATE] = FireboltCertState(config)
    return config.stash[STATE]


def pytest_configure(config: pytest.Config) -> None:
    """
    FunctionName: pytest_configure
    Description: Validates plugin options, registers markers, and configures provision-only runs.
    Parameters:
        config: Pytest configuration being initialized.
    Returns: None.
    Used by: pytest's pytest_configure hook.
    """
    if config.getoption("firebolt_cert_deprovision") and (
        any(config.getoption(option) for option in (
            "firebolt_cert_provision", "firebolt_cert_provision_check", "firebolt_cert_reinstall"))
        or config.option.file_or_dir
    ):
        raise pytest.UsageError("--firebolt-cert-deprovision cannot be combined with provisioning flags or test paths")
    if config.getoption("firebolt_cert_provision_check") and config.getoption("firebolt_cert_reinstall"):
        raise pytest.UsageError("--firebolt-cert-provision-check changes nothing and --firebolt-cert-reinstall replaces the package; "
                                "use one of them")
    config.addinivalue_line("markers", "provision: the one-time Firebolt Certification setup item added by --firebolt-cert-provision")
    config.addinivalue_line("markers", "deprovision: close the app and stop broker/web server listeners")
    if provision_mode(config):
        path = config_path(config)
        if path is None:
            raise pytest.UsageError("Provision/deprovision needs --config (or the firebolt_cert_config ini option)")
        if not config.option.file_or_dir:
            # Setup or teardown only: do not collect other tests in the directory.
            config.args = [str(path)]
    if config_path(config) and (os.environ.get("PYTEST_XDIST_WORKER") or getattr(config.option, "numprocesses", None)):
        raise pytest.UsageError(
            "pytest-xdist would launch several sessions against one device. Run one pytest "
            "process per device (separate terminals or TDK executions) instead.")


def pytest_report_header(config: pytest.Config) -> str | None:
    """
    FunctionName: pytest_report_header
    Description: Adds the active certification config path to pytest's report header.
    Parameters:
        config: Pytest configuration for the current run.
    Returns: Header text when a config is set, otherwise None.
    Used by: pytest's pytest_report_header hook.
    """
    path = config_path(config)
    return f"firebolt_cert: config={path}" if path else None


def is_definition(path: Path) -> bool:
    """
    FunctionName: is_definition
    Description: Checks whether a JSON file has the shape of a certification case or suite.
    Parameters:
        path: Candidate JSON file path.
    Returns: True for a certification definition or malformed JSON; otherwise False.
    Used by: pytest_collect_file.
    """
    try:
        data = read_json(path)
    except (ValueError, OSError):
        return True  # fail closed: a malformed JSON file in a test path is reported, not ignored
    return isinstance(data, dict) and "id" in data and ("steps" in data or "tests" in data)


def pytest_collect_file(file_path: Path, parent: pytest.Collector):
    """
    FunctionName: pytest_collect_file
    Description: Collects certification JSON definitions and provision config files.
    Parameters:
        file_path: File pytest is considering for collection.
        parent: Parent pytest collector.
    Returns: A certification collector for matching files, otherwise None.
    Used by: pytest's pytest_collect_file hook.
    """
    if provision_mode(parent.config) and file_path.resolve() == (config_path(parent.config) or Path()).resolve():
        return FireboltCertConfigFile.from_parent(parent, path=file_path)
    if file_path.suffix == ".json" and is_definition(file_path):
        return FireboltCertJsonFile.from_parent(parent, path=file_path)
    return None


class LoopThread:
    """
    ClassName: LoopThread
    Description: Owns a private asyncio event loop running on a dedicated thread.
    Used by: FireboltCertState.begin to run the async certification engine.
    """

    def __init__(self):
        """
        FunctionName: __init__
        Description: Creates and starts the private event loop thread.
        Parameters: none.
        Returns: None.
        Used by: FireboltCertState.begin.
        """
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.run, name="firebolt_cert-loop", daemon=True)
        self.thread.start()

    def run(self) -> None:
        """
        FunctionName: run
        Description: Installs this loop for the thread and runs it until stopped.
        Parameters: none.
        Returns: None.
        Used by: LoopThread.__init__ as the thread target.
        """
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def call(self, coroutine):
        """
        FunctionName: call
        Description: Runs a coroutine on the private loop and returns or re-raises its outcome.
        Parameters:
            coroutine: Coroutine to execute on the loop.
        Returns: The coroutine result.
        Used by: FireboltCertState.device, FireboltCertState.finish, FireboltCertState.release,
            FireboltCertJsonFile.start_suite, FireboltCertJsonFile.teardown,
            FireboltCertCase.runtest, FireboltCertProvision.runtest.
        """
        async def capture():
            """
            FunctionName: capture
            Description: Captures coroutine exceptions as values to preserve their attributes.
            Parameters: none.
            Returns: A success flag and either the result or the raised exception.
            Used by: LoopThread.call, through run_coroutine_threadsafe.
            """
            # asyncio rebuilds a plain TimeoutError when it crosses threads, dropping the phase and hint
            # attributes the error carries, so the exception travels as a value instead.
            try:
                return True, await coroutine
            except Exception as error:
                return False, error

        future = asyncio.run_coroutine_threadsafe(capture(), self.loop)
        try:
            succeeded, outcome = future.result()
        except BaseException:
            future.cancel()
            raise
        if not succeeded:
            raise outcome
        return outcome

    def stop(self) -> None:
        """
        FunctionName: stop
        Description: Shuts down asynchronous generators and closes the loop and its thread.
        Parameters: none.
        Returns: None.
        Used by: FireboltCertState.release, FireboltCertState.finish.
        """
        try:
            self.call(self.loop.shutdown_asyncgens())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=10)
            self.loop.close()


class LiveStream:
    """
    ClassName: LiveStream
    Description: Writes live log lines through pytest's terminal reporter when available.
    Used by: FireboltCertState.begin and FireboltCertProvision.runtest.
    Going through the reporter keeps lines out of capture and starts them on a fresh line.
    """

    def __init__(self, config: pytest.Config):
        """
        FunctionName: __init__
        Description: Stores the pytest configuration used to locate terminal plugins.
        Parameters:
            config: Pytest configuration for the active run.
        Returns: None.
        Used by: FireboltCertState.begin, FireboltCertProvision.runtest.
        """
        self.config = config

    def reporter(self):
        """
        FunctionName: reporter
        Description: Retrieves pytest's terminal reporter plugin when installed.
        Parameters: none.
        Returns: The terminal reporter plugin, or None if unavailable.
        Used by: LiveStream.write, LiveStream.isatty, LiveStream.width.
        """
        return self.config.pluginmanager.getplugin("terminalreporter")

    def write(self, text: str) -> None:
        """
        FunctionName: write
        Description: Writes text outside pytest capture using its terminal reporter or stderr.
        Parameters:
            text: Text to display.
        Returns: None.
        Used by: logging stream handlers and FireboltCertProvision.runtest.emit.
        """
        reporter = self.reporter()
        if reporter is None:
            sys.__stderr__.write(text)
            return
        manager = self.config.pluginmanager.getplugin("capturemanager")
        with manager.global_and_fixture_disabled() if manager else nullcontext():
            reporter.ensure_newline()
            reporter.write(text, flush=True)

    def flush(self) -> None:
        """
        FunctionName: flush
        Description: Provides the no-op flush method expected of a text stream.
        Parameters: none.
        Returns: None.
        Used by: logging stream handlers.
        """
        pass

    def isatty(self) -> bool:
        """
        FunctionName: isatty
        Description: Reports whether pytest's terminal reporter supports markup.
        Parameters: none.
        Returns: True when the terminal reporter is available and has markup enabled.
        Used by: logging formatters through this stream interface.
        """
        reporter = self.reporter()
        return bool(reporter and reporter.hasmarkup)

    @property
    def width(self) -> int | None:
        """
        FunctionName: width
        Description: Provides pytest terminal's full display width when available.
        Parameters: none.
        Returns: Terminal width, or None when no terminal reporter is available.
        Used by: logging formatters through this stream interface.
        """
        reporter = self.reporter()
        return reporter._tw.fullwidth if reporter else None


class FireboltCertState:
    """
    ClassName: FireboltCertState
    Description: Holds per-process pytest configuration, device session, and report state.
    Used by: get_state; pytest collection and session hooks coordinate through this state.
    """

    def __init__(self, pytest_config: pytest.Config):
        """
        FunctionName: __init__
        Description: Initializes the shared state for one pytest configuration.
        Parameters:
            pytest_config: Pytest configuration associated with this run.
        Returns: None.
        Used by: get_state.
        """
        self.pytest_config = pytest_config
        self.config: dict | None = None
        self.report: dict | None = None
        self.redactor: Redactor | None = None
        self.loop: LoopThread | None = None
        self.session: DeviceSession | None = None
        self.startup_error: dict | None = None
        self.cleanup_errors: list[dict] = []
        self.stack = ExitStack()
        self.started = 0.0
        self.final: dict | None = None
        self.provision_lines: list[str] = []
        self.provision_failed = False
        self.case_items: list[FireboltCertCase] = []
        self.completed_cases: set[str] = set()

    def load(self, items: list[FireboltCertCase]) -> None:
        """
        FunctionName: load
        Description: Loads and validates config and stores selected cases for progress reporting.
        Parameters:
            items: Collected certification case items.
        Returns: None.
        Used by: pytest_collection_finish.
        """
        path = config_path(self.pytest_config)
        if path is None:
            raise ValueError("--config (or the firebolt_cert_config ini option) is required")
        self.config = load_config(path)
        self.config["log_level"] = self.pytest_config.getoption("firebolt_cert_log_level") or "WARNING"
        self.case_items = items

    def begin(self) -> None:
        """
        FunctionName: begin
        Description: Lazily initializes run reporting, logging, redaction, and the async loop.
        Parameters: none.
        Returns: None.
        Used by: FireboltCertState.device, FireboltCertState.finish,
            FireboltCertProvision.runtest.
        """
        if self.report is not None:
            return
        self.started = time.monotonic()
        self.report = new_report(self.config)
        self.report["runner"] = "pytest"
        self.redactor = Redactor(self.config)
        self.report["log_path"] = str(self.stack.enter_context(run_logging(
            self.config, self.report["run_id"],
            stream=LiveStream(self.pytest_config), show_notices=False)))
        self.loop = LoopThread()
        log(logging.DEBUG, "Run started", runner="pytest")

    def device(self) -> DeviceSession:
        """
        FunctionName: device
        Description: Starts the device session on first use and reports startup failures once.
        Parameters: none.
        Returns: The active DeviceSession.
        Used by: FireboltCertCase.runtest.
        """
        if self.startup_error:  # the first case already showed the full reason
            pytest.fail("Not run: the device session could not be started (see the first failure)", pytrace=False)
        if self.session is None:
            self.begin()
            self.session = DeviceSession(self.config, self.report["startup"])
            failure = None
            try:
                self.loop.call(self.session.start())
            except Exception as error:
                failure = error
            if failure is not None:  # failed outside the except block, so pytest shows no exception chain
                self.startup_error = error_details(failure)
                log(logging.ERROR, "Device session failed to start", console=False, error=self.startup_error,
                    exc_info=failure)
                self.cleanup_errors.extend(self.loop.call(self.session.close()))
                pytest.fail(format_error(self.startup_error), pytrace=False)
        return self.session

    def update_progress(self, item: FireboltCertCase, status: str) -> None:
        """Publish selected-case progress using the same UI protocol as the direct runner."""
        if self.session is None or self.startup_error or self.session.firebolt is None:
            return
        if status in ("SUCCESS", "FAILURE"):
            self.completed_cases.add(item.nodeid)
        self.loop.call(update_test_case_progress(
            self.session.firebolt, item.case, self.case_items.index(item) + 1,
            len(self.case_items), len(self.completed_cases), status))

    def release(self) -> None:
        """
        FunctionName: release
        Description: Stops the event loop and closes run-scoped logging resources.
        Parameters: none.
        Returns: None.
        Used by: FireboltCertState.finish when no cases were collected.
        """
        if self.loop is not None:
            self.loop.stop()
            self.loop = None
            self.stack.close()

    def finish(self, session: pytest.Session) -> None:
        """
        FunctionName: finish
        Description: Closes resources, assembles evidence, writes the report, and sets exit status.
        Parameters:
            session: Pytest session whose collected cases and exit status are finalized.
        Returns: None.
        Used by: pytest_sessionfinish.
        """
        items = [item for item in session.items if isinstance(item, FireboltCertCase)]
        if not items:
            self.release()  # setup/teardown-only runs have nothing to certify and write no JSON report
            return
        if self.config is None or (self.report is None and session.exitstatus not in (0, 1)):
            return
        self.begin()
        self.report["tests"] = [item.entry() for item in items]
        interrupted = session.exitstatus == pytest.ExitCode.INTERRUPTED
        if self.startup_error:
            self.report.update(status="FAILURE", exit_code=1, error=self.startup_error)
        elif interrupted:
            self.report.update(status="FAILURE", exit_code=130,
                               error={"type": "Interrupted", "message": "Run interrupted"})
        else:
            apply_outcome(self.report)
            if self.session is None and all(test["status"] == "SKIPPED" for test in self.report["tests"]):
                self.report["error"] = {"type": "NoExecutedTests", "message": "All selected tests are skipped"}
        if self.session is not None:
            self.cleanup_errors.extend(self.loop.call(self.session.close()))
        if self.cleanup_errors:
            self.report.update(status="FAILURE", exit_code=1, cleanup_errors=self.cleanup_errors)
        self.report["duration_ms"] = (time.monotonic() - self.started) * 1000
        try:
            self.final = finish(self.report, self.config)
            log(logging.INFO, "Run finished", status=self.final["status"], exit_code=self.final["exit_code"],
                summary=self.final["summary"], report_path=self.final["report_path"])
        finally:
            self.loop.stop()
            self.stack.close()
        if self.final["exit_code"] and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session: pytest.Session, config: pytest.Config, items: list) -> None:
    """
    FunctionName: pytest_collection_modifyitems
    Description: Places the requested provisioning item before other collected items.
    Parameters:
        session: Pytest session whose items are being modified.
        config: Pytest configuration controlling provisioning.
        items: Mutable list of collected pytest items.
    Returns: None.
    Used by: pytest's pytest_collection_modifyitems hook.
    """
    if provision_mode(config):
        item = next((entry for entry in items if isinstance(entry, FireboltCertProvision)), None) or FireboltCertProvision.from_parent(
            FireboltCertConfigFile.from_parent(session, path=config_path(config)),
            name="deprovision" if provision_mode(config) == "deprovision" else "provision")
        items[:] = [item, *(entry for entry in items if entry is not item)]


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """
    FunctionName: pytest_collection_finish
    Description: Loads configuration and validates all selected certification cases.
    Parameters:
        session: Pytest session whose collection has completed.
    Returns: None.
    Used by: pytest's pytest_collection_finish hook.
    """
    items = [item for item in session.items if isinstance(item, FireboltCertCase)]
    if not items and not provision_mode(session.config):
        return
    try:
        get_state(session.config).load(items)
    except (ValueError, OSError, RuntimeError) as error:
        raise pytest.UsageError(f"Firebolt Certification configuration: {error}") from error


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call):
    report = yield
    if isinstance(item, FireboltCertCase) and (
        report.when == "call" or report.when == "setup" and (report.skipped or report.failed)
    ):
        state = get_state(item.config)
        status = "SKIPPED" if report.skipped else "FAILURE" if report.failed else "SUCCESS"
        state.update_progress(item, status)
    return report


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus) -> None:
    """
    FunctionName: pytest_sessionfinish
    Description: Finalizes certification reporting after pytest execution.
    Parameters:
        session: Pytest session that has finished.
        exitstatus: Pytest exit status supplied by the hook.
    Returns: None.
    Used by: pytest's pytest_sessionfinish hook.
    """
    state = session.config.stash.get(STATE, None)
    if state is not None and not session.config.option.collectonly:
        state.finish(session)


def pytest_terminal_summary(terminalreporter) -> None:
    """
    FunctionName: pytest_terminal_summary
    Description: Adds provision logs and final certification evidence to pytest's summary.
    Parameters:
        terminalreporter: Pytest terminal reporter for the current run.
    Returns: None.
    Used by: pytest's pytest_terminal_summary hook.
    """
    state = terminalreporter.config.stash.get(STATE, None)
    if state is not None and state.provision_lines:
        if state.report and (state.provision_failed or state.config["log_level"] in ("INFO", "DEBUG")):
            terminalreporter.write_line(f"Log:    {state.report['log_path']}")
    if state is not None and state.final is not None:
        summary = dict(state.final)
        if state.startup_error:  # shown in full by the failing case; do not print it a third time
            summary.pop("error", None)
        terminalreporter.write_sep("=", "Firebolt Certification evidence")
        for line in run_summary(summary):
            terminalreporter.write_line(line)


class FireboltCertJsonFile(pytest.File):
    """
    ClassName: FireboltCertJsonFile
    Description: Collects a JSON case or suite, running suite setup and cleanup around its cases.
    Used by: pytest_collect_file.
    """

    def collect(self):
        """
        FunctionName: collect
        Description: Loads the JSON suite and yields its certification case items.
        Parameters: none.
        Returns: Iterator of FireboltCertCase items.
        Used by: pytest's collection protocol.
        """
        if config_path(self.config) is None:
            raise self.CollectError("--config (or the firebolt_cert_config ini option) is required for JSON cases")
        try:
            self.suite = load_suite(self.path, load_config(config_path(self.config)))
        except (ValueError, OSError) as error:
            raise self.CollectError(f"{self.path.name}: {error}") from error
        self.context = None
        self.setup_error = None
        for case in self.suite["tests"]:
            yield FireboltCertCase.from_parent(self, name=case["id"], case=case)

    def start_suite(self, state: FireboltCertState, session: DeviceSession) -> Context:
        """
        FunctionName: start_suite
        Description: Creates suite context and runs suite setup once before its first case.
        Parameters:
            state: Shared pytest run state.
            session: Started device session used by suite steps.
        Returns: Suite Context containing variables and execution clients.
        Used by: FireboltCertCase.runtest.
        """
        if self.setup_error:
            pytest.fail(f"Suite setup failed: {text(self.setup_error)}",
                        pytrace=False)
        if self.context is None:
            self.context = Context(session.config, session.firebolt, session.device, self.suite.get("variables", {}))
            try:
                state.loop.call(self.context.steps(self.suite.get("setup", []),
                                                   state.report["suite_steps"], "setup"))
            except Exception as error:
                self.setup_error = error_details(error)
                pytest.fail(f"Suite setup failed: {text(self.setup_error)}",
                            pytrace=False)
        return self.context

    def teardown(self) -> None:
        """
        FunctionName: teardown
        Description: Runs suite cleanup once the suite's cases have completed.
        Parameters: none.
        Returns: None.
        Used by: pytest's item teardown protocol.
        """
        if getattr(self, "context", None) is None:
            return
        state = get_state(self.config)
        errors = state.loop.call(self.context.cleanup(self.suite.get("cleanup", []),
                                                      state.report["suite_steps"]))
        if errors:
            state.cleanup_errors.extend(errors)
            raise RuntimeError(f"Suite cleanup failed: {text(errors[0])}")


class FireboltCertCase(pytest.Item):
    """
    ClassName: FireboltCertCase
    Description: Represents one declarative certification case as a pytest item.
    Used by: FireboltCertJsonFile.collect.
    """

    def __init__(self, *, case: dict, **kwargs):
        """
        FunctionName: __init__
        Description: Initializes case metadata, tags, markers, and user properties.
        Parameters:
            case: Parsed certification case definition.
            kwargs: Pytest item construction arguments.
        Returns: None.
        Used by: pytest's from_parent factory in FireboltCertJsonFile.collect.
        """
        super().__init__(**kwargs)
        self.case = case
        self.result: dict | None = None
        if "skip" in case:
            self.add_marker(pytest.mark.skip(reason=case["skip"]))
        for tag in (*case.get("tags", []), case.get("type", "functional")):
            self.keywords[tag] = True
            if tag.isidentifier():
                self.config.addinivalue_line("markers", f"{tag}: Firebolt certification framework tag or case type")
                self.add_marker(tag)
        self.user_properties.extend([
            ("firebolt_cert_id", case["id"]), ("firebolt_cert_type", case.get("type", "functional")),
            ("firebolt_cert_requirements", ",".join(case.get("requirements", []))),
            ("firebolt_cert_source", case["source"]),
        ])

    def reportinfo(self):
        """
        FunctionName: reportinfo
        Description: Supplies pytest with this case's source location and display name.
        Parameters: none.
        Returns: Path, line number, and item name for pytest reporting.
        Used by: pytest's reporting protocol.
        """
        return self.path, 0, self.name

    def entry(self) -> dict:
        """
        FunctionName: entry
        Description: Returns the case's report record, including blocked or skipped defaults.
        Parameters: none.
        Returns: Case evidence mapping for the final report.
        Used by: FireboltCertState.finish.
        """
        if self.result is not None:
            return self.result
        base = {key: self.case[key] for key in ("id", "name", "source", "tags", "requirements")
                if key in self.case}
        if "skip" in self.case:
            return {**base, "status": "SKIPPED", "skip_reason": self.case["skip"]}
        return {**base, "status": "BLOCKED"}

    def runtest(self) -> None:
        """
        FunctionName: runtest
        Description: Runs the case using the shared session and records its final attempt.
        Parameters: none.
        Returns: None.
        Used by: pytest's item execution protocol.
        """
        state = get_state(self.config)
        session = state.device()
        state.update_progress(self, "RUNNING")
        context = self.parent.start_suite(state, session)
        result = state.loop.call(execute_case(
            self.case, session.config, session.firebolt, session.device, context.variables))
        result = state.redactor.redact(result)
        self.result = result
        attempt = result["attempts"][-1]
        self.user_properties.extend([("firebolt_cert_attempts", str(len(result["attempts"]))),
                                     ("firebolt_cert_flaky", str(result["flaky"]).lower())])
        self.user_properties.extend((name, str(value)) for name, value in attempt.get("metrics", {}).items())
        if result["status"] != "SUCCESS":
            pytest.fail(self.describe(result, attempt), pytrace=False)

    def describe(self, result: dict, attempt: dict) -> str:
        """
        FunctionName: describe
        Description: Formats a failed case result and its latest attempt for pytest.
        Parameters:
            result: Complete case result with attempt history.
            attempt: Most recent attempt record.
        Returns: Human-readable failure description.
        Used by: FireboltCertCase.runtest.
        """
        tries = f" (attempt {attempt['number']} of {len(result['attempts'])})" if len(result["attempts"]) > 1 else ""
        return f"{result['status']}: {result['id']}{tries}\n{attempt_failure(attempt)}"


class FireboltCertProvision(pytest.Item):
    """
    ClassName: FireboltCertProvision
    Description: Runs optional firebolt_webapp provisioning or deprovisioning as a pytest item.
    Used by: FireboltCertConfigFile.collect, pytest_collection_modifyitems.
    """

    def __init__(self, **kwargs):
        """
        FunctionName: __init__
        Description: Marks the item as provisioning and records the selected mode.
        Parameters:
            kwargs: Pytest item construction arguments.
        Returns: None.
        Used by: pytest's from_parent factory in FireboltCertConfigFile.collect and
            pytest_collection_modifyitems.
        """
        super().__init__(**kwargs)
        self.add_marker("deprovision" if provision_mode(self.config) == "deprovision" else "provision")
        self.user_properties.append(("firebolt_cert_provision_mode", provision_mode(self.config)))

    def reportinfo(self):
        """
        FunctionName: reportinfo
        Description: Supplies pytest with the provision item's source and display name.
        Parameters: none.
        Returns: Path, line number, and provision name for pytest reporting.
        Used by: pytest's reporting protocol.
        """
        return self.path, 0, self.name

    def runtest(self) -> None:
        """
        FunctionName: runtest
        Description: Runs setup/check/reinstall/deprovision and streams its status as a pytest item.
        Parameters: none.
        Returns: None.
        Used by: pytest's item execution protocol.
        """
        state = get_state(self.config)
        state.begin()
        mode = provision_mode(self.config)
        code, lines = 1, []
        stream = LiveStream(self.config)

        def emit(line: str) -> None:
            """
            FunctionName: emit
            Description: Redacts, records, and displays one provisioning status line.
            Parameters:
                line: Status text produced by the provision routine.
            Returns: None.
            Used by: FireboltCertProvision.runtest via run_setup/run_teardown's output callback.
            """
            line = state.redactor.redact({"message": line})["message"]
            lines.append(line)
            stream.write(provisioning_line(line, stream) + "\n")

        try:
            if mode == "deprovision":
                code, _ = state.loop.call(run_teardown(state.config, out=emit))
            else:
                code, _ = state.loop.call(run_setup(state.config, check_only=mode == "check",
                                                    reinstall=mode == "reinstall", out=emit))
        except (ProvisionError, WebError) as error:
            emit(f"Status: ERROR - {error}")
        state.provision_lines = lines
        state.provision_failed = code != 0
        if code != 0:  # raised outside the except block, so pytest shows no exception chain
            errors = [line for line in lines if line.startswith("Status: ERROR")]
            pytest.fail("\n".join(errors) or f"Firebolt Certification {mode} failed", pytrace=False)


class FireboltCertConfigFile(pytest.File):
    """
    ClassName: FireboltCertConfigFile
    Description: Provides a collection target for the provision/deprovision pytest item.
    Used by: pytest_collect_file, pytest_collection_modifyitems.
    """

    def collect(self):
        """
        FunctionName: collect
        Description: Yields the requested provision/deprovision item for this config target.
        Parameters: none.
        Returns: Iterator containing a FireboltCertProvision item.
        Used by: pytest's collection protocol.
        """
        yield FireboltCertProvision.from_parent(
            self, name="deprovision" if provision_mode(self.config) == "deprovision" else "provision")
