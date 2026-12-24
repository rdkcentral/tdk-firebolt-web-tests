# Firebolt Certification Framework

The Firebolt Certification Framework runs repeatable Firebolt API checks against an RDK device. 

Use the framework either:

- **Through TDK** to run a suite as part of a TDK device test.
- **Standalone** to run the suite directly with pytest from a terminal without TDK.

## What is in this folder?

| Path | Purpose |
| --- | --- |
| `testSuites/firebolt_api_validation.json` | Shipped Firebolt API certification suite. |
| `configs/` | Device profile examples. Values in a profile must match the DUT. |
| `src/firebolt_cert/` | Pytest plugin, suite runner, device communication, provisioning and reporting. |
| `conftest.py` | Registers the Firebolt pytest plugin. |
| `firebolt_webapp/` | Browser app used to communicate with Firebolt APIs on the device. See its [README](firebolt_webapp/README.md) for app UI and build details. |
| `requirements.txt` | Python test-runner dependencies. |
| `setup_venv.sh` | Creates/activates the terminal virtual environment and installs Python dependencies. |

## Before running a suite

Have the following ready:

1. An RDK device with Firebolt services enabled and reachable from the test host. The default Thunder JSON-RPC port is `9998`.
2. The Firebolt Certification app installed on the device, or its `.bolt` package available to the test host/TDK for installation.
3. A device profile containing the expected values for the selected tests. Tests that require a profile value will be marked as a configuration error if it is missing. Update the example profile for the actual DUT.
4. Network access between the DUT and the host for the configured web app and broker ports. The device must be able to reach the advertised host address; `localhost` on the DUT is not the test host.

The default test suite is `testSuites/firebolt_api_validation.json`. Its unit tests check API response types and values. Profiles can set expected API values or skip unsupported APIs with a reason.

## Run through TDK

TDK handles test execution and device selection. The TDK integration starts the web app and broker, launches the certification app, runs the requested JSON suite, then stores the report and log with the TDK execution artifacts.

1. **Install the framework in the TDK file store.** Ensure the TDK host has this `firebolt/` folder and the Firebolt TDK test component/library installed. The host needs Node.js 24 and npm 11 or later when TDK builds the web app from source.
2. **Configure the certification app package.** In the TDK host's `AppManagerConfig.py`, set `firebolt_cert_bundle` and `firebolt_cert_app_id` to the package and app ID available in your environment. Ensure `app_download_url` points to the host location serving that package.
3. **Create the DUT profile.** Add a YAML file at `fileStore/tdkvFireboltConfig/<device-name>.yaml`. TDK looks for the device-name file first, then the device-type file. Include a `configuration` section with:

   ```yaml
   configuration:
     mode: Transport
     firebolt_probe_method: device.uid
     firebolt_test_filter: ""
   ```

   `mode` can be `Transport` or `SDK`. The probe method is called to check readiness before cases run. Leave `firebolt_test_filter` empty to run all selected cases, or set comma-separated, case-insensitive matches for case IDs, names, or tags. Add the expected DUT values in the profile's module sections (for example `device`, `display`, and `network`) and update them for the target device.
4. **Run the suite from TDK.** Select the Firebolt TDK test that invokes the `firebolt_run_suite` step and run it against the configured DUT. Pass `firebolt_api_validation.json` as the `suitename` parameter; TDK resolves it under `fileStore/firebolt/testSuites/`. The app package must be installed before this step; use the TDK Firebolt app-install step if it is not already installed.


## Run from a terminal

These steps run pytest directly on a Linux host. They do not require TDK.

1. **Install prerequisites.** Use Python 3.11 or later with `venv` support. If the framework needs to build and host the web app, install Node.js 24 and npm 11 or later as well.
2. **Create and activate the virtual environment** from this folder:

   ```bash
   cd /path/to/fileStore/firebolt
   source setup_venv.sh
   ```

   The setup script installs `requirements.txt`; it does not run tests.
3. **Create a device-specific config** by copying `configs/examples/sample.config` to a new file, for example `configs/examples/my-device.config`.
4. **Edit the new config** before running it:
   - Set `device_ip` to the DUT's IP address.
   - Set `firebolt_cert_app_id` to the certification app ID installed on the DUT.
   - Set `device_profile` to the correct profile path, for example `../rpi-profile.yaml` when the config is in `configs/examples/`. Edit the profile to match the DUT.
   - Set `firebolt_web_app_source` to `../../firebolt_webapp` when the config is in `configs/examples/`, so the runner can build and host the app.
   - If the app is not installed, set `firebolt_web_app_bolt` to the local path of its `.bolt` package. If it is already installed, confirm it is configured to load the web app URL used by this run.
   - Check the broker/web app ports in the config and allow them through the host firewall. The sample config uses broker port `8082` and web app port `5173`.
5. **Provision/check the app and host setup.** From the `firebolt/` directory, run:

   ```bash
   pytest --config configs/examples/my-device.config --firebolt-cert-provision
   ```

   This adds a `provision` step to pytest. Resolve any reported connectivity, package, or build errors before continuing.
6. **Run the shipped suite:**

   ```bash
   pytest --config configs/examples/my-device.config testSuites/firebolt_api_validation.json
   ```

   Pytest prints each case result and the paths to the run report and debug log. Reports are written to `firebolt_report_directory`; the sample config sets this to `../reports`, relative to the config file.
7. **Optionally deprovision** when finished:

   ```bash
   pytest --config configs/examples/my-device.config --firebolt-cert-deprovision
   ```

   Deprovisioning closes the certification app when it is running and stops listeners on the configured local broker/web ports. It does not uninstall the app or delete reports. Do not run it if doing so would interrupt another run using those listeners.

### Terminal options

- To run a different suite, pass its JSON path instead of `testSuites/firebolt_api_validation.json`.
- To limit the selected cases, use pytest's `-k` expression, for example:

  ```bash
  pytest --config configs/examples/my-device.config \
    testSuites/firebolt_api_validation.json -k "device"
  ```

- Add `--firebolt-cert-log-level INFO` (or `DEBUG`) for more diagnostic output.

## Results and troubleshooting

Reports are written to `firebolt_report_directory`, including JSON, HTML, and a debug log. If omitted, `reports/` is resolved relative to the config file; the sample config sets `../reports`, which resolves to `configs/reports/`. A `FAILURE` result means at least one test or a required setup/cleanup action failed; check the first failed case and the debug log for details.

| Symptom | Check |
| --- | --- |
| Cannot connect to the DUT | Verify `device_ip`, Thunder port, device network reachability, and that Thunder is running. |
| App or web app does not become ready | Confirm the app ID/package, `.bolt` path if needed, host address, and web app/broker port accessibility. |
| Configuration error for an API | Add its expected value to the DUT profile or add a documented skip for that API. |
| Web app build fails | Confirm Node.js/npm versions and that npm dependencies can be installed from the host. |
| Tests fail although the API responds | Review the assertion failure in the report and confirm the DUT profile matches the device's actual capability/value. |

For app UI navigation, launch parameters, and report publishing, see the [web app documentation](firebolt_webapp/README.md).

