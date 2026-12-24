#!/usr/bin/env bash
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
# Requires Python 3.11+ with venv support. Source this file from Bash.
# Creates/reuses .venv, installs requirements.txt, and activates the environment.
# Runs no tests or provisioning; TDK execution is unchanged.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    printf 'Run this script with: source setup_venv.sh\n' >&2
    exit 1
fi

_firebolt_setup_venv() {
    local directory
    directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)" || return 1
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        printf 'Setup requires Python 3.11 or newer on PATH.\n' >&2
        return 1
    fi
    if [[ ! -e "$directory/.venv" ]]; then
        printf 'Creating terminal virtual environment: %s/.venv\n' "$directory"
        if ! python3 -m venv "$directory/.venv"; then
            printf 'Virtual environment creation failed. Check Python venv support.\n' >&2
            return 1
        fi
    fi
    if [[ ! -x "$directory/.venv/bin/python" || ! -f "$directory/.venv/pyvenv.cfg" ||
          ! -f "$directory/.venv/bin/activate" ]]; then
        printf 'Invalid virtual environment: %s/.venv. Repair it before retrying.\n' "$directory" >&2
        return 1
    fi
    printf 'Checking terminal dependencies in %s/.venv\n' "$directory"
    if ! "$directory/.venv/bin/python" -m pip install -r "$directory/requirements.txt"; then
        printf 'Dependency installation failed; environment was not activated.\n' >&2
        return 1
    fi
    source "$directory/.venv/bin/activate" || return 1
    printf 'Firebolt virtual environment activated. Use normal pytest commands.\n'
}

if _firebolt_setup_venv; then
    unset -f _firebolt_setup_venv
else
    unset -f _firebolt_setup_venv
    return 1
fi
