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
FileName: validation.py

Purpose: Provide response checks, unit-profile binding, named reference sets, and SSH reference execution.

Used by:
    runner.py validates execution responses and assertions.
    definitions.py loads and applies unit profiles and validates reference-set names.
    transport.py unwraps host and API responses and formats request data.
    tests exercise validation, profile, reference-set, and SSH helpers.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import os
import shlex
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

TEXT = {"type": "string", "minLength": 1}


def object_schema(properties: dict, required: tuple = ()) -> dict:
    """FunctionName: object_schema
    Description: Builds a JSON object schema with explicit properties and required keys.
    Parameters: properties: schema fields; required: keys that must be present.
    Returns: JSON Schema dictionary disallowing additional properties.
    Used by: definitions and validation profile declarations."""
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def validate(value: Any, schema: dict, label: str) -> None:
    """FunctionName: validate
    Description: Validates a value and raises a concise error for its first schema violation.
    Parameters: value to check, JSON schema, and error label.
    Returns: None; raises ValueError when the value is invalid.
    Used by: definitions and unit-profile validation."""
    errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda e: str(e.path))
    if errors:
        error = errors[0]
        raise ValueError(f"{label}: invalid {'.'.join(map(str, error.path)) or 'document'} "
                         f"({error.validator})")


def read_json(path: Path) -> Any:
    """FunctionName: read_json
    Description: Reads JSON while allowing full-line comments and rejecting duplicate keys/constants.
    Parameters: path: JSON document path.
    Returns: Parsed JSON value.
    Used by: definitions.load_config, definitions.load_suite, and read_profile."""
    def unique(pairs: list) -> dict:
        """FunctionName: unique
        Description: Builds an object from JSON pairs while rejecting duplicate keys.
        Parameters: pairs: parsed key/value pairs.
        Returns: Dictionary of unique keys.
        Used by: read_json as its object-pairs hook."""
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path.name}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        """FunctionName: invalid_constant
        Description: Rejects non-standard numeric constants encountered by the JSON parser.
        Parameters: value: invalid constant text.
        Returns: None; raises ValueError.
        Used by: read_json as its parse-constant callback."""
        raise ValueError(f"{path.name}: non-JSON numeric constant {value}")

    # Whole-line `//` comments are allowed so configs can carry usage notes.
    text = "\n".join("" if line.lstrip().startswith("//") else line
                     for line in path.read_text(encoding="utf-8").splitlines())
    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid_constant)


def range_bounds(value: Any) -> tuple[int | float, int | float]:
    """FunctionName: range_bounds
    Description: Validates and returns the two finite numeric bounds of a range assertion.
    Parameters: value: candidate two-element bounds list.
    Returns: Minimum and maximum numeric bounds.
    Used by: definitions.validate_steps and assertions."""
    if (not isinstance(value, list) or len(value) != 2 or
            any(isinstance(bound, bool) or not isinstance(bound, (int, float)) or
                isinstance(bound, float) and not math.isfinite(bound) for bound in value)):
        raise ValueError("range assertion requires two finite numeric bounds [minimum, maximum]")
    if value[0] > value[1]:
        raise ValueError("range assertion minimum must not exceed maximum")
    return value[0], value[1]

MISSING = object()

ISO639_2B = """
aar abk ace ach ada ady afa afh afr ain aka akk alb ale alg alt amh ang anp apa ara arc arg arm arn
arp art arw asm ast ath aus ava ave awa aym aze bad bai bak bal bam ban baq bas bat bej bel bem ben
ber bho bih bik bin bis bla bnt bos bra bre btk bua bug bul bur byn cad cai car cat cau ceb cel cha
chb che chg chi chk chm chn cho chp chr chu chv chy cmc cop cor cos cpe cpf cpp cre crh crp csb cus
cze dak dan dar day del den dgr din div doi dra dsb dua dum dut dyu dzo efi egy eka elx eng enm epo
est ewe ewo fan fao fat fij fil fin fiu fon fre frm fro frr frs fry ful fur gaa gay gba gem geo ger
gez gil gla gle glg glv gmh goh gon gor got grb grc gre grn gsw guj gwi hai hat hau haw heb her hil
him hin hit hmn hmo hrv hsb hun hup iba ibo ice ido iii ijo iku ile ilo ina inc ind ine inh ipk ira
iro ita jav jbo jpn jpr jrb kaa kab kac kal kam kan kar kas kau kaw kaz kbd kha khi khm kho kik kin
kir kmb kok kom kon kor kos kpe krc krl kro kru kua kum kur kut lad lah lam lao lat lav lez lim lin
lit lol loz ltz lua lub lug lui lun luo lus mac mad mag mah mai mak mal man mao map mar mas may mdf
mdr men mga mic min mis mkh mlg mlt mnc mni mno moh mon mos mul mun mus mwl mwr myn myv nah nai nap
nau nav nbl nde ndo nds nep new nia nic niu nno nob nog non nor nqo nso nub nwc nya nym nyn nyo nzi
oci oji ori orm osa oss ota oto paa pag pal pam pan pap pau peo per phi phn pli pol pon por pra pro
pus que raj rap rar roa roh rom rum run rup rus sad sag sah sai sal sam san sas sat scn sco
sel sem sga sgn shn sid sin sio sit sla slo slv sma sme smi smj smn smo sms sna snd snk sog som son
sot spa srd srn srp srr ssa ssw suk sun sus sux swa swe syc syr tah tai tam tat tel tem ter tet tgk
tgl tha tib tig tir tiv tkl tlh tli tmh tog ton tpi tsi tsn tso tuk tum tup tur tut tvl twi tyv udm
uga uig ukr umb und urd uzb vai ven vie vol vot wak wal war was wel wen wln wol xal xho yao yap yid
yor ypk zap zbl zen zgh zha znd zul zun zxx zza
""".split()

ISO3166_ALPHA2 = """
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT
BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH
ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT
HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS
LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI
NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG
SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG
UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split()

REFERENCE_SETS = {
    "iso639_2b": lambda value: isinstance(value, str) and (
        value in ISO639_2B or (len(value) == 3 and value[0] == "q" and "a" <= value[1] <= "t"
                               and "a" <= value[2] <= "z")),
    "iso3166_alpha2_or_empty": lambda value: isinstance(value, str) and (value == "" or value in ISO3166_ALPHA2),
}

API_PROFILE = object_schema({"expected": {}, "skip": TEXT})
PROFILE = object_schema({
    "description": TEXT, "specification": TEXT, "variables": {"type": "object"},
    "apis": {"type": "object", "additionalProperties": API_PROFILE},
    "skip": {"type": "object", "additionalProperties": TEXT},
})
PLACEHOLDER = re.compile(r"\$\{(profile\??|config):([^{}]+)\}")


def pointer(value: Any, path: str) -> Any:
    """
    FunctionName: pointer
    Description: Resolve a JSON Pointer against a value, returning MISSING for absent paths.
    Parameters:
        value: JSON-like object to inspect.
        path: JSON Pointer path, or an empty string for the original value.
    Returns: The referenced value or MISSING.
    Used by: assertions() and runner.py for saved response values; tests/test_definitions.py.
    """
    if not path:
        return value
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError(f"Invalid JSON pointer: {path}")
    current = value
    for part in path[1:].split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            current = current.get(key, MISSING)
        elif isinstance(current, list) and re.fullmatch(r"0|[1-9]\d*", key):
            current = current[int(key)] if int(key) < len(current) else MISSING
        else:
            return MISSING
    return current


def equal(left: Any, right: Any) -> bool:
    """
    FunctionName: equal
    Description: Compare JSON-like values while keeping booleans distinct from numbers.
    Parameters:
        left: First value to compare.
        right: Second value to compare.
    Returns: True when the values are equal under JSON type semantics.
    Used by: assertions(), api_result(), and tests/test_definitions.py.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(equal(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
    return left == right


def shown(value: Any, limit: int = 120) -> str:
    """
    FunctionName: shown
    Description: Serialize a value as compact JSON and truncate it for diagnostic messages.
    Parameters:
        value: Value to serialize.
        limit: Maximum output length before truncation.
    Returns: Compact JSON text, truncated with an ellipsis when needed.
    Used by: assertions() and transport.py for request diagnostics.
    """
    text = json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit - 1] + "..."


SYMBOLS = {"lt": "<", "le": "<=", "gt": ">", "ge": ">="}

NETWORK_COUNTERS = {
    "interfaceStats": (
        "txPackets", "txError", "txDropped", "txFifoErrors", "txCarrierErrors",
        "rxPackets", "rxError", "rxDropped", "rxFifoErrors", "rxFrameErrors",
        "linkTxBitRate", "linkRxBitRate",
    ),
    "wirelessStats": (
        "wirelessFrequency", "wirelessQuality", "wirelessSignal", "wirelessTxBitrate",
        "wirelessRxBitrate", "wirelessInactiveTime", "wirelessRxBytes", "wirelessRxPackets",
        "wirelessRxDropped", "wirelessTxBytes", "wirelessTxPackets", "wirelessTxRetries",
        "wirelessTxFailed", "wirelessExpectedThroughput",
    ),
}


def network_statistics(value: Any, path: str) -> None:
    """
    FunctionName: network_statistics
    Description: Validate known network counters and wireless measurements in a response object.
    Parameters:
        value: Network statistics object to validate.
        path: Response path used to identify failures.
    Returns: None.
    Used by: assertions() when processing the network_statistics operation.
    """
    if not isinstance(value, dict):
        raise AssertionError(f"expected {path} to contain network statistics")
    for group, fields in NETWORK_COUNTERS.items():
        if group not in value:
            continue
        counters = value[group]
        if not isinstance(counters, dict):
            raise AssertionError(f"expected {path}/{group} to contain statistics measurements")
        for field in fields:
            if field not in counters or counters[field] is None:
                continue
            actual = counters[field]
            lower, upper = (-96, 0) if field == "wirelessSignal" else (
                (0, 96) if field == "wirelessQuality" else (0, math.inf))
            integer = not isinstance(actual, bool) and (
                isinstance(actual, int) or
                isinstance(actual, float) and math.isfinite(actual) and actual.is_integer())
            if not integer:
                raise AssertionError(f"expected {path}/{group}/{field} to be an integer or null")
            if not lower <= actual <= upper:
                raise AssertionError(f"expected {path}/{group}/{field} between {lower} and {upper}")


def assertions(value: Any, rules: list[dict], show_values: bool = False, hidden_keys: frozenset = frozenset()) -> None:
    """
    FunctionName: assertions
    Description: Check response values against rules while redacting sensitive values from failures.
    Parameters:
        value: Response or nested JSON-like value being checked.
        rules: Assertion rules to apply, including recursively nested each rules.
        show_values: Whether nonsensitive actual values may appear in errors.
        hidden_keys: Lowercase final path keys whose values must remain hidden.
    Returns: None.
    Used by: runner.py and tests/test_definitions.py; recursively handles each-item assertions.
    """
    for rule in rules:
        actual, operation, path = pointer(value, rule["path"]), rule["op"], rule["path"] or "/"
        visible = show_values and rule["path"].rsplit("/", 1)[-1].lower() not in hidden_keys
        if operation == "exists":
            passed, problem = actual is not MISSING, f"expected {path} to exist"
        elif operation == "not_exists":
            passed, problem = actual is MISSING, f"expected {path} to be absent"
        elif operation == "network_statistics":
            network_statistics(actual, rule["path"])
            continue
        else:
            if actual is MISSING:
                raise AssertionError(f"Missing response path: {rule['path']}")
            expected = rule["value"]
            if operation == "each":
                if not isinstance(actual, list):
                    raise AssertionError(f"expected {path} to be an array")
                for index, item in enumerate(actual):
                    try:
                        assertions(item, expected, visible, hidden_keys)
                    except AssertionError as error:
                        raise AssertionError(f"Array item {path}/{index}: {error}") from error
                continue
            found = f" but got {shown(actual)}" if visible else " (values hidden: sensitive)"
            if operation == "type":
                passed = {
                    "boolean": isinstance(actual, bool),
                    "integer": (not isinstance(actual, bool) and
                                (isinstance(actual, int) or
                                 isinstance(actual, float) and math.isfinite(actual) and actual.is_integer())),
                    "number": (not isinstance(actual, bool) and
                               (isinstance(actual, int) or
                                isinstance(actual, float) and math.isfinite(actual))),
                    "string": isinstance(actual, str),
                    "object": isinstance(actual, dict),
                    "array": isinstance(actual, list),
                    "null": actual is None,
                }[expected]
                problem = f"expected {path} to have type {expected}{found}"
            elif operation == "in":
                passed = any(equal(actual, item) for item in expected)
                problem = f"expected {path} to be one of {shown(expected)}{found}"
            elif operation == "in_set":
                passed = REFERENCE_SETS[expected](actual)
                problem = f"expected {path} to be a valid {expected} value{found}"
            elif operation == "range":
                lower, upper = range_bounds(expected)
                passed = (not isinstance(actual, bool) and isinstance(actual, (int, float))
                          and lower <= actual <= upper)
                problem = f"expected {path} between {shown(lower)} and {shown(upper)} inclusive{found}"
            elif operation == "display_size":
                width = actual.get("width") if isinstance(actual, dict) else None
                height = actual.get("height") if isinstance(actual, dict) else None
                context_valid = isinstance(expected["display_connected"], bool)
                dimensions_valid = all(not isinstance(dimension, bool) and isinstance(dimension, int)
                                       and dimension > 0 for dimension in (width, height))
                if not context_valid:
                    raise ValueError("display_size requires a boolean connection state")
                if not expected["display_connected"]:
                    raise AssertionError(
                        "No TV is connected to the DUT (Display.connected is false). "
                        "Connect a TV and rerun this test."
                    )
                passed = dimensions_valid
                problem = f"expected {path} to have positive integer dimensions when a TV is connected{found}"
            elif operation in ("eq", "ne"):
                passed = equal(actual, expected) == (operation == "eq")
                problem = (f"expected {path} == {shown(expected)}{found}" if operation == "eq" else
                           f"expected {path} to differ from {shown(expected)}{' but it is equal' if visible else found}")
            elif operation == "contains":
                if isinstance(actual, list):
                    passed = any(equal(item, expected) for item in actual)
                elif isinstance(actual, str) and isinstance(expected, str):
                    passed = expected in actual
                elif isinstance(actual, dict) and isinstance(expected, str):
                    passed = expected in actual
                else:
                    passed = False
                problem = f"expected {path} to contain {shown(expected)}{found}"
            elif operation == "matches":
                passed = isinstance(actual, str) and isinstance(expected, str) and re.search(expected, actual) is not None
                problem = f"expected {path} to match {shown(expected)}{found}"
            else:
                if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in (actual, expected)):
                    raise AssertionError(f"{operation} requires numeric operands")
                if operation == "approx":
                    tolerance = rule["tolerance"]
                    if (isinstance(tolerance, bool) or not isinstance(tolerance, (int, float))
                            or tolerance < 0 or not math.isfinite(tolerance)):
                        raise ValueError("approx tolerance must be a finite nonnegative number")
                    passed = abs(actual - expected) <= tolerance
                    problem = f"expected {path} within {shown(tolerance)} of {shown(expected)}{found}"
                else:
                    passed = {"lt": actual < expected, "le": actual <= expected,
                              "gt": actual > expected, "ge": actual >= expected}[operation]
                    problem = f"expected {path} {SYMBOLS[operation]} {shown(expected)}{found}"
        if not passed:
            raise AssertionError(problem)


def unwrap(value: Any) -> Any:
    """
    FunctionName: unwrap
    Description: Unwrap nested Firebolt report envelopes and reject failed or skipped firebolt_webapp validation.
    Parameters:
        value: Firebolt response, report, or API response object.
    Returns: The innermost API response or unwrapped non-dictionary value.
    Used by: runner.py, transport.py, and tests/test_definitions.py.
    """
    for _ in range(8):
        if not isinstance(value, dict):
            return value
        if value.get("code") == "FireboltError":
            raise AssertionError("Firebolt command failed")
        if value.get("responseCode", 0) != 0:
            raise AssertionError("Firebolt reported a failed response")
        if value.get("error") is not None or "result" in value:
            return value
        if "report" in value:
            value = value["report"]
        elif "apiResponse" in value:
            value = value["apiResponse"]
        else:
            return value
    raise AssertionError("Excessively nested Firebolt response")


def api_result(value: Any, expected_error: dict | None = None) -> Any:
    """
    FunctionName: api_result
    Description: Extract a successful Firebolt result or validate and return an expected error.
    Parameters:
        value: Firebolt result/error envelope.
        expected_error: Optional mapping of error fields that must match.
    Returns: The result value or validated error object.
    Used by: runner.py, transport.py, and tests/test_definitions.py.
    """
    if not isinstance(value, dict):
        raise AssertionError("Expected Firebolt result/error object")
    if expected_error is not None:
        error = value.get("error")
        if (not isinstance(error, dict) or isinstance(error.get("code"), bool)
                or not isinstance(error.get("code"), (int, str)) or not isinstance(error.get("message"), str)):
            raise AssertionError("Expected Firebolt error with integer or string code and string message")
        if "result" in value and value["result"] is not None:
            raise AssertionError("Firebolt response contains both a result and an error")
        for key, expected in expected_error.items():
            if not equal(error.get(key), expected):
                raise AssertionError(f"Unexpected Firebolt error {key}")
        return error
    if "result" not in value or value.get("error") is not None:
        raise AssertionError("Expected a successful Firebolt result")
    result = value["result"]
    if isinstance(result, dict) and result.get("error") is not None:
        raise AssertionError("Firebolt result contains an error")
    return result


class _Omit(Exception):
    """
    FunctionName: _Omit
    Description: Signals that an optional placeholder has no value, so its assertion is dropped.
    Parameters: none.
    Returns: An exception class.
    Used by: _resolve() and _resolve_description().
    """


class _Missing(Exception):
    """
    FunctionName: _Missing
    Description: Signals that a required placeholder has no value in the profile or configuration.
    Parameters: the configuration error message.
    Returns: An exception class.
    Used by: _resolve() and apply_profile().
    """


def read_yaml(path: Path) -> dict:
    """Read a YAML mapping, rejecting duplicate and non-string keys."""
    class ProfileLoader(yaml.SafeLoader):
        """
        FunctionName: ProfileLoader
        Description: YAML loader that rejects duplicate or non-string mapping keys.
        Parameters: none.
        Returns: A YAML loader class.
        Used by: read_profile() to parse YAML unit profiles.
        """

        def construct_mapping(self, node, deep=False):
            """
            FunctionName: construct_mapping
            Description: Construct a YAML mapping after validating its keys are unique strings.
            Parameters:
                node: YAML mapping node to construct.
                deep: Whether nested values should be constructed deeply.
            Returns: The constructed mapping.
            Used by: PyYAML's loader dispatch while read_profile() parses a YAML profile.
            """
            keys = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key in keys:
                    raise ValueError(f"{path.name}: profile keys must be unique strings")
                keys.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        profile = yaml.load(path.read_text(encoding="utf-8"), Loader=ProfileLoader)
    except yaml.YAMLError as error:
        raise ValueError(f"{path.name}: invalid YAML unit profile") from error
    if not isinstance(profile, dict):
        raise ValueError(f"{path.name}: unit profile must be an object")
    return profile


def normalize_mapping_entries(value: Any, label: str) -> Any:
    """Convert a list of single-entry mappings to a mapping, preserving mapping inputs."""
    if not isinstance(value, list):
        return value
    normalized = {}
    for entry in value:
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ValueError(f"{label}: each list entry must contain exactly one key")
        key, item = next(iter(entry.items()))
        if key in normalized:
            raise ValueError(f"{label}: duplicate key {key}")
        normalized[key] = item
    return normalized


def read_profile(path: Path) -> dict:
    """Load API expectations from JSON or module-based YAML, excluding runner configuration."""
    if path.suffix.lower() not in (".yaml", ".yml"):
        profile = read_json(path)
        validate(profile, PROFILE, "DUT unit profile")
        return profile
    profile = read_yaml(path)
    normalized = {key: value for key, value in profile.items() if key in PROFILE["properties"]}
    if "skip" in normalized:
        normalized["skip"] = normalize_mapping_entries(normalized["skip"], f"{path.name}: skip")
    apis = normalized.setdefault("apis", {})
    if not isinstance(apis, dict) or not all(isinstance(name, str) for name in apis):
        raise ValueError(f"{path.name}: apis must be an object with string keys")
    names = {name.lower() for name in apis}
    for module, entries in profile.items():
        if module in PROFILE["properties"] or module == "configuration":
            continue
        if isinstance(entries, dict):
            entries = [{name: value} for name, value in entries.items()]
        if not isinstance(entries, list):
            raise ValueError(f"{path.name}: {module} must contain API expected values")
        for entry in entries:
            if not isinstance(entry, dict) or len(entry) != 1:
                raise ValueError(f"{path.name}: each {module} entry must contain one API expected value")
            member, value = next(iter(entry.items()))
            name = f"{module}.{member}"
            if name.lower() in names:
                raise ValueError(f"{path.name}: duplicate API expectation for {name}")
            names.add(name.lower())
            apis[name] = (value if isinstance(value, dict) and set(value) == {"skip"}
                          else {"expected": value})
    for name, settings in apis.items():
        if name.lower() in ("display.maxresolution", "display.size") and isinstance(
                settings.get("expected"), str):
            dimensions = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", settings["expected"])
            if dimensions is None:
                raise ValueError(f"{path.name}: {name} must use positive WIDTHxHEIGHT dimensions, such as 1920x1080")
            settings["expected"] = {"width": int(dimensions[1]), "height": int(dimensions[2])}
    validate(normalized, PROFILE, "DUT unit profile")
    return normalized


def _lookup(kind: str, name: str, profile: dict, config: dict) -> Any:
    """
    FunctionName: _lookup
    Description: Find the value behind one `${profile:...}` or `${config:...}` placeholder.
    Parameters:
        kind: `profile`, `profile?` (optional) or `config`.
        name: API name such as Device.modelId, or the configuration key.
        profile: Normalized unit profile.
        config: DUT configuration.
    Returns: A copy of the value; raises _Omit for a missing optional value and _Missing for a required one.
    Used by: _resolve() and _resolve_description().
    """
    if kind == "config":
        if config.get(name) in (None, ""):
            raise _Missing(f"Set {name} in the DUT configuration to run this case.")
        return copy.deepcopy(config[name])
    entry = next((value for key, value in profile.get("apis", {}).items() if key.lower() == name.lower()), {})
    if "expected" not in entry:
        if kind == "profile?":
            raise _Omit()
        raise _Missing(f"{name}: missing DUT expectation; set it in the unit profile.")
    return copy.deepcopy(entry["expected"])


def _resolve(node: Any, profile: dict, config: dict) -> Any:
    """
    FunctionName: _resolve
    Description: Replace profile and configuration placeholders in a test definition, dropping list items
        whose optional placeholder has no value.
    Parameters:
        node: JSON value to resolve.
        profile: Normalized unit profile.
        config: DUT configuration.
    Returns: A resolved copy of the value.
    Used by: apply_profile().
    """
    if isinstance(node, list):
        items = []
        for item in node:
            try:
                items.append(_resolve(item, profile, config))
            except _Omit:
                continue
        return items
    if isinstance(node, dict):
        return {key: _resolve(value, profile, config) for key, value in node.items()}
    if isinstance(node, str):
        match = PLACEHOLDER.fullmatch(node)
        if match:
            return _lookup(match[1], match[2], profile, config)
    return node


def _resolve_description(description: str, profile: dict, config: dict) -> str:
    """
    FunctionName: _resolve_description
    Description: Substitute profile and config values embedded in a testcase name.
    Parameters:
        description: Testcase name template.
        profile: Normalized unit profile.
        config: DUT configuration.
    Returns: Testcase name with placeholders resolved.
    Used by: apply_profile().
    """
    def replace(match):
        try:
            value = _lookup(match[1], match[2], profile, config)
        except _Omit:
            return "not specified"
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    return PLACEHOLDER.sub(replace, description)


def apply_profile(suite: dict, config: dict) -> dict:
    """
    FunctionName: apply_profile
    Description: Bind the DUT's unit profile into a loaded suite: fill placeholders, apply skip entries and
        profile variables, and mark cases whose required values are missing as configuration errors.
    Parameters:
        suite: Suite dictionary read from JSON.
        config: DUT configuration, including the optional `device_profile`.
    Returns: A new suite dictionary ready to run.
    Used by: definitions.load_suite.
    """
    profile = config.get("device_profile") or {}
    suite = copy.deepcopy(suite)
    variables = {**suite.get("variables", {}), **copy.deepcopy(profile.get("variables", {}))}
    details = next((entry.get("expected") for name, entry in profile.get("apis", {}).items()
                    if name.lower() == "network.interfacedetails"), None)
    if "network_interface" not in profile.get("variables", {}) and isinstance(details, dict) and details.get("name"):
        variables["network_interface"] = details["name"]
    if variables:
        suite["variables"] = variables

    skips = {name.lower(): reason for name, reason in profile.get("skip", {}).items()}
    skips.update({name.lower(): entry["skip"] for name, entry in profile.get("apis", {}).items() if "skip" in entry})
    tests = [test for test in suite["tests"] if "steps" in test]
    requirements = {name.lower() for test in tests for name in test.get("requirements", [])}
    modules = {name.split(".", 1)[0] + ".*" for name in requirements}
    if any(test.get("type") == "unit" for test in tests):
        for target in skips:
            if target not in requirements and target not in modules:
                raise ValueError(f"{target}: skip must name a unit API or a module pattern such as Metrics.*")
    for index, test in enumerate(suite["tests"]):
        if "steps" not in test:
            continue
        names = [name.lower() for name in test.get("requirements", [])]
        reason = next((skips[target] for target in names + [name.split(".", 1)[0] + ".*" for name in names]
                       if target in skips), None)
        if reason is not None:
            test.setdefault("skip", reason)
        if "skip" in test:
            test.pop("configuration_error", None)
            test["name"] = f"Test skipped: {test['skip']}"
            continue
        try:
            resolved = _resolve(test, profile, config)
            if isinstance(test.get("name"), str):
                resolved["name"] = _resolve_description(test["name"], profile, config)
            suite["tests"][index] = resolved
        except _Missing as error:
            test["configuration_error"] = str(error)
            test["name"] = f"Configuration required: {error}"
    return suite


async def ssh_reference(config: dict, step: dict, record: dict) -> dict:
    """
    FunctionName: ssh_reference
    Description: Execute a configured read-only SSH command and parse its requested output.
    Parameters:
        config: Device and web-app SSH configuration.
        step: Reference step with a command and optional output format.
        record: Step evidence mapping updated with the response and parsed result.
    Returns: Response mapping containing stdout, stderr, status, and parsed result.
    Used by: runner.Context.execute for SSH reference steps; tests/test_references.py.
    """
    from .definitions import FIREBOLT_WEB_APP_DEFAULTS
    from .provision import device_host, state_dir

    settings = {**FIREBOLT_WEB_APP_DEFAULTS, **config}
    known_hosts = state_dir() / "known_hosts"
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={os.devnull}", "-o", "LogLevel=ERROR", "-p", str(settings["firebolt_web_app_ssh_port"]),
        "-l", settings["firebolt_web_app_ssh_user"], "--", device_host(config), shlex.join(step["command"]),
    ]
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    response = {"stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"), "returncode": process.returncode}
    record["response"] = response
    if process.returncode != 0:
        raise RuntimeError(f"DUT SSH reference command failed (exit {process.returncode}): "
                           f"{response['stderr'][-2000:]}")
    output = step.get("output", "text")
    if output == "text":
        value = response["stdout"].strip()
    elif output == "json":
        def invalid_constant(constant: str):
            """
            FunctionName: invalid_constant
            Description: Reject non-standard numeric constants while parsing SSH JSON output.
            Parameters:
                constant: Non-standard JSON constant encountered by the decoder.
            Returns: Never returns; raises ValueError.
            Used by: ssh_reference as json.loads parse_constant callback.
            """
            raise ValueError(f"SSH reference returned non-JSON numeric constant: {constant}")

        value = json.loads(response["stdout"], parse_constant=invalid_constant)
    else:
        value = float(response["stdout"].strip())
        if not math.isfinite(value):
            raise ValueError("SSH reference number must be finite")
    response["result"] = value
    return response


