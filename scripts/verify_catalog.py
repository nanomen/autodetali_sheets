#!/usr/bin/env python3
"""Independent, offline structural verification of a catalogue JSON/SQLite pair.

Uses Python's standard library only. Does not import or run the catalogue builder,
modify catalogue inputs, access the network, or test a browser. A passed result
means the listed structural and arithmetic checks passed; it does not establish
technical correctness of every source claim or completeness of the Russian market.

Usage: python scripts/verify_catalog.py --directory .
Outputs: audit_report.json, field_coverage.csv, source_register.csv, entity_audit.csv
Exit status: 0 = checks passed, 1 = checks failed, 2 = invalid command-line arguments.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime
import hashlib
import json
import math
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

VERSION = "1.1.0"
ENGINE_FIELDS = (
    "engine_model", "displacement_l", "power_kw", "power_hp_source",
    "power_basis", "rated_rpm", "torque_nm", "torque_rpm",
)
ENTITY_TYPES = {"machine", "engine", "equipment", "transmission"}
VALID_NUMERIC_FUEL_STATUSES = {"measured", "calculated", "published", "estimated", "normative"}
REQUIRED_TABLES = {
    "metadata", "sources", "entities", "entity_sources", "specifications",
    "specification_sources", "relationships", "relationship_sources",
    "operating_modes", "operating_mode_sources", "transmission_ratios",
    "curation_issues", "crawl_targets",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def file_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def contains_number(value):
    if number(value):
        return True
    if isinstance(value, list):
        return any(contains_number(v) for v in value)
    if isinstance(value, dict):
        return any(contains_number(v) for v in value.values())
    return False


def nonempty(value):
    return value is not None and value != "" and value != [] and value != {}


def reference_ids(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return reference_ids(value.get("source_ids", value.get("source_id")))
    return []


def text_value(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def equal_value(left, right):
    if number(left) and number(right):
        return math.isclose(left, right, rel_tol=1e-11, abs_tol=1e-11)
    return left == right


def safe_csv(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = canonical(value)
    text = str(value)
    # Do not allow spreadsheet formula execution when an exported CSV is opened.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, delimiter=";")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: safe_csv(row.get(column)) for column in columns})


class Audit:
    def __init__(self):
        self.checks = collections.OrderedDict()
        self.errors = []
        self.warnings = []

    def check(self, group, condition, message="", **context):
        item = self.checks.setdefault(group, {"checked": 0, "failed": 0})
        item["checked"] += 1
        if not condition:
            item["failed"] += 1
            self.errors.append({"check": group, "message": message, **context})
        return bool(condition)

    def warning(self, message, **context):
        self.warnings.append({"message": message, **context})


def indexed(records, label, audit):
    result = {}
    for position, record in enumerate(records):
        if not audit.check("json_record_shape", isinstance(record, dict),
                           "Record is not an object", collection=label, position=position):
            continue
        identifier = record.get("id")
        valid = isinstance(identifier, str) and bool(identifier.strip())
        audit.check("json_unique_ids", valid, "Missing/non-string ID",
                    collection=label, position=position)
        if not valid:
            continue
        audit.check("json_unique_ids", identifier not in result, "Duplicate ID",
                    collection=label, id=identifier)
        result[identifier] = record
    return result


def validate_refs(raw, sources, audit, group, owner, field=None):
    refs = reference_ids(raw)
    valid = bool(refs) and all(isinstance(s, str) and s in sources for s in refs)
    audit.check(group, valid, "Missing or unknown source reference",
                id=owner, field=field, source_ids=refs)
    audit.check(group, len(refs) == len(set(map(str, refs))), "Duplicate source reference",
                id=owner, field=field)
    return refs


def validate_json(data, audit):
    for key in ("sources", "entities", "operations", "relationships", "issues", "crawl_targets"):
        audit.check("json_collection_shape", isinstance(data.get(key, []), list),
                    "Collection is not an array", collection=key)
    sources = indexed(data.get("sources", []), "sources", audit)
    entities = indexed(data.get("entities", []), "entities", audit)
    operations = indexed(data.get("operations", []), "operations", audit)
    relationships = indexed(data.get("relationships", []), "relationships", audit)
    issues = indexed(data.get("issues", []), "issues", audit)
    for source in sources.values():
        parts = urlsplit(source.get("url", ""))
        audit.check("source_identity", parts.scheme in ("http", "https") and bool(parts.netloc),
                    "Source URL is not an absolute HTTP(S) URL", id=source["id"])
        for field in ("title", "publisher", "source_kind", "accessed"):
            audit.check("source_identity", nonempty(source.get(field)),
                        "Missing source metadata", id=source["id"], field=field)
    for entity in entities.values():
        eid = entity["id"]
        audit.check("entity_identity", entity.get("type") in ENTITY_TYPES,
                    "Unknown entity type", id=eid)
        for field in ("brand", "model"):
            audit.check("entity_identity", nonempty(entity.get(field)),
                        "Missing identity field", id=eid, field=field)
        validate_refs(entity.get("source_ids"), sources, audit, "entity_sources", eid)
        specs = entity.get("specs", {})
        if not audit.check("specification_shape", isinstance(specs, dict),
                           "Specs is not an object", id=eid):
            continue
        for field, value in specs.items():
            if value is None:
                continue
            validate_refs(entity.get("field_sources", {}).get(field), sources, audit,
                          "filled_specification_sources", eid, field)
            try:
                canonical(value)
                finite = True
            except (TypeError, ValueError):
                finite = False
            audit.check("specification_values", finite, "Unserializable/non-finite value",
                        id=eid, field=field)
        for applied_id in entity.get("application_machine_ids", []):
            audit.check("application_references",
                        applied_id in entities and entities[applied_id].get("type") == "machine",
                        "Invalid engine application machine", id=eid, machine_id=applied_id)
        if eid.startswith("TR_ENGINE_"):
            audit.check("tractor_application_labels", "; применение: " in entity.get("variant", ""),
                        "Tractor calibration lacks an explicit application label", id=eid)
    for relation in relationships.values():
        for field in ("from_id", "to_id"):
            audit.check("relationship_references", relation.get(field) in entities,
                        "Missing relationship endpoint", id=relation["id"], field=field,
                        referenced_id=relation.get(field))
        validate_refs(relation.get("source_ids"), sources, audit,
                      "relationship_sources", relation["id"])
    for issue in issues.values():
        audit.check("issue_references", not issue.get("entity_id") or issue["entity_id"] in entities,
                    "Issue refers to an unknown entity", id=issue["id"])
    for mode in operations.values():
        oid = mode["id"]
        for field, entity_type in (("machine_id", "machine"), ("equipment_id", "equipment")):
            ref = mode.get(field)
            if ref:
                audit.check("mode_references",
                            ref in entities and entities[ref].get("type") == entity_type,
                            "Invalid operating-mode endpoint", id=oid, field=field,
                            referenced_id=ref)
        validate_refs(mode.get("source_ids"), sources, audit, "mode_sources", oid)
        if mode.get("power_kw") is not None:
            audit.check("mode_power", number(mode["power_kw"]) and mode["power_kw"] >= 0,
                        "Invalid mode power", id=oid)
            audit.check("mode_power", nonempty(mode.get("power_basis")),
                        "Mode power lacks its basis", id=oid)
        for lo, hi in (("power_kw_min", "power_kw_max"),):
            if mode.get(lo) is not None and mode.get(hi) is not None:
                audit.check("mode_power", number(mode[lo]) and number(mode[hi])
                            and 0 <= mode[lo] <= mode[hi], "Invalid power bounds", id=oid)
    return sources, entities, operations, relationships, issues


def validate_fuel(operations, sources, audit):
    """Reproduce supported fuel formula families without evaluating stored formulas."""
    observations = []

    def unit(value):
        return str(value or "").lower().replace(" ", "").replace("·", "").replace("*", "").replace("(", "").replace(")", "")

    for mode in operations.values():
        oid = mode["id"]
        low, high = mode.get("fuel_l_h_min"), mode.get("fuel_l_h_max")
        has_fuel = low is not None or high is not None
        status = mode.get("fuel_status")
        audit.check("fuel_status", isinstance(status, str) and bool(status),
                    "Fuel status is missing", id=oid)
        if not has_fuel:
            audit.check("fuel_status", status not in VALID_NUMERIC_FUEL_STATUSES,
                        "Status declares fuel values but values are absent", id=oid)
            continue
        for key, value in (("fuel_l_h_min", low), ("fuel_l_h_max", high)):
            audit.check("fuel_bounds", number(value) and value >= 0,
                        "Fuel endpoint is missing, negative or non-finite", id=oid, field=key)
        if number(low) and number(high):
            audit.check("fuel_bounds", low <= high, "Reversed fuel bounds", id=oid)
        audit.check("fuel_status", status in VALID_NUMERIC_FUEL_STATUSES,
                    "Numeric fuel values have an incompatible status", id=oid, status=status)
        time_basis = mode.get("fuel_time_basis") or mode.get("time_basis")
        audit.check("fuel_time_basis", nonempty(time_basis),
                    "Numeric fuel values lack an explicit time basis", id=oid)
        audit.check("fuel_context", nonempty(mode.get("name")) and nonempty(mode.get("mode")),
                    "Fuel values lack operating context", id=oid)
        upper = mode.get("fuel_relation") == "le" or mode.get("fuel_value_type") == "upper_bound"
        if upper:
            audit.check("fuel_upper_limits", mode.get("fuel_relation") == "le"
                        and mode.get("fuel_value_type") == "upper_bound",
                        "Upper-limit markers are incomplete or inconsistent", id=oid)
            audit.check("fuel_upper_limits", nonempty(mode.get("notes")),
                        "Upper limit has no scope explanation", id=oid)
        observations.append({"id": oid, "status": status, "min_l_h": low, "max_l_h": high,
                             "single_point": low == high, "upper_bound": upper,
                             "measurement_type": mode.get("measurement_type"),
                             "fuel_is_approximate": bool(mode.get("fuel_is_approximate", False)),
                             "time_basis": time_basis, "machine_id": mode.get("machine_id"),
                             "equipment_id": mode.get("equipment_id")})
        if status not in ("calculated", "estimated", "normative"):
            continue
        audit.check("fuel_quality_disclosure", mode.get("fuel_is_approximate") is True
                    and nonempty(mode.get("fuel_quality_warning")),
                    "Approximate/derived fuel lacks an explicit warning and flag", id=oid)
        audit.check("fuel_quality_disclosure", nonempty(mode.get("fuel_scope")),
                    "Approximate/derived fuel lacks a scope", id=oid)
        validate_refs(mode.get("source_ids"), sources, audit, "fuel_traceability_sources", oid)
        raw = mode.get("raw_inputs", {})
        assumptions = mode.get("assumptions", {})
        calc = mode.get("calculation", {})
        if not audit.check("fuel_calculation_shape", isinstance(calc, dict) and bool(calc)
                           and nonempty(calc.get("formula")),
                           "Missing reproducible calculation object/formula", id=oid):
            continue
        if status in ("calculated", "estimated"):
            if not audit.check("fuel_assumptions", isinstance(assumptions, dict) and bool(assumptions),
                               "Derived value lacks explicit assumptions", id=oid):
                assumptions = {}
            if not audit.check("fuel_raw_inputs", isinstance(raw, dict) and bool(raw),
                               "Derived value lacks raw inputs", id=oid):
                raw = {}

        def item(name, allowed_units, positive=True, needs_source=True):
            value = raw.get(name, {})
            if not audit.check("fuel_raw_inputs", isinstance(value, dict),
                               "Input must be a value/unit object", id=oid, field=name):
                return None
            n = value.get("value")
            valid = number(n) and (n > 0 if positive else n >= 0)
            audit.check("fuel_formula_inputs", valid, "Invalid formula input", id=oid, field=name)
            audit.check("fuel_input_units", unit(value.get("unit")) in {unit(u) for u in allowed_units},
                        "Unexpected or missing input unit", id=oid, field=name, actual=value.get("unit"))
            if needs_source:
                refs = validate_refs(value.get("source_ids", value.get("source_id")), sources, audit,
                                     "fuel_input_sources", oid, name)
                audit.check("fuel_input_sources", set(refs) <= set(mode.get("source_ids", [])),
                            "Input source omitted from mode source list", id=oid, field=name)
            return n if valid else None

        def density_value():
            density = assumptions.get("diesel_density_kg_l", {})
            if not audit.check("fuel_density_assumption", isinstance(density, dict),
                               "Density assumption is not an object", id=oid):
                return None
            n = density.get("value")
            valid = number(n) and n > 0
            audit.check("fuel_density_assumption", valid and nonempty(density.get("origin")),
                        "Density must be positive and have an explicit assumed/measured origin", id=oid)
            # The legacy key itself declares kg/L. A separately supplied unit must agree.
            if "unit" in density:
                audit.check("fuel_input_units", unit(density["unit"]) == "kg/l",
                            "Unexpected density unit", id=oid)
            return n if valid else None

        def matched_time(left, right):
            a, b = raw.get(left, {}), raw.get(right, {})
            audit.check("fuel_input_time_bases", nonempty(a.get("time_basis"))
                        and a.get("time_basis") == b.get("time_basis"),
                        "Input time bases do not agree", id=oid, fields=[left, right])

        expected = None
        intermediate = {}
        family = None
        if status == "normative":
            # Exact unit conversion has no empirical assumption. Applicability comes from
            # the normative source, operating scope and explicit time basis checked above.
            family = "normative_unit_conversion"
            value, raw_unit = mode.get("raw_value"), mode.get("raw_unit")
            valid = number(value) and value >= 0
            audit.check("normative_raw_value", valid, "Normative raw value is invalid", id=oid)
            multiplier = {"л/ч": 1, "l/h": 1, "л/мин": 60, "l/min": 60}.get(unit(raw_unit))
            audit.check("normative_conversion", multiplier is not None,
                        "Unsupported normative unit; cannot turn distance/cycles into hours", id=oid, unit=raw_unit)
            audit.check("normative_conversion", equal_value(calc.get("input_value"), value)
                        and unit(calc.get("input_unit")) == unit(raw_unit)
                        and unit(calc.get("output_unit")) in ("л/ч", "l/h"),
                        "Normative conversion metadata differs from raw value/units", id=oid)
            audit.check("normative_scope", mode.get("measurement_type") == "normative_point"
                        and nonempty(mode.get("source_locator")),
                        "Normative point lacks a source locator/type", id=oid)
            if valid and multiplier is not None:
                expected = value * multiplier
                intermediate["output_value"] = expected
        elif status == "estimated":
            family = "grisso_full_throttle_scenario"
            pp = item("published_pto_max_kw", ["kW"])
            x = item("chosen_equivalent_load_fraction", ["fraction"], needs_source=False)
            coefficients = raw.get("model_coefficients", {})
            audit.check("scenario_model", isinstance(coefficients, dict)
                        and equal_value(coefficients.get("slope"), 0.22)
                        and equal_value(coefficients.get("intercept"), 0.096),
                        "Unsupported scenario coefficients", id=oid)
            if isinstance(coefficients, dict):
                validate_refs(coefficients.get("source_ids"), sources, audit,
                              "scenario_model_sources", oid)
                audit.check("fuel_input_units", unit(coefficients.get("unit")) == unit("L/(h*kW of rated PTO power)"),
                            "Model coefficients lack the rated-PTO unit basis", id=oid)
            proxy = assumptions.get("rated_pto_power_proxy", {})
            audit.check("scenario_assumptions", isinstance(proxy, dict)
                        and equal_value(proxy.get("value"), pp)
                        and unit(proxy.get("unit")) == "kw" and nonempty(proxy.get("statement")),
                        "PTO maximum-to-rated proxy is not explicitly disclosed", id=oid)
            audit.check("scenario_assumptions", assumptions.get("throttle") == "full_throttle"
                        and equal_value(assumptions.get("load_fraction"), x)
                        and nonempty(assumptions.get("calibration"))
                        and mode.get("confidence") == "low"
                        and mode.get("measurement_type") == "scenario_estimate",
                        "Scenario lacks full-throttle/load/calibration/low-confidence disclosures", id=oid)
            audit.check("scenario_load", number(x) and 0 < x <= 1,
                        "Scenario load fraction lies outside supported operating envelope", id=oid)
            if pp is not None and x is not None:
                expected = (0.22 * x + 0.096) * pp
                intermediate.update(P_rated_PTO_kW_proxy=pp, X=x,
                                    equivalent_pto_power_kw=pp * x)
                audit.check("scenario_power", equal_value(mode.get("power_kw"), pp * x),
                            "Mode power differs from the assumed equivalent PTO load", id=oid)
        elif "fuel_mass_per_area" in raw and "area_productivity" in raw:
            family = "mass_per_area_times_productivity"
            a = item("fuel_mass_per_area", ["kg/ha"], positive=False)
            b = item("area_productivity", ["ha/h"])
            rho = density_value()
            matched_time("fuel_mass_per_area", "area_productivity")
            if None not in (a, b, rho):
                intermediate["fuel_mass_kg_h"] = a * b
                intermediate["density_kg_l"] = rho
                intermediate["diesel_density_kg_l"] = rho
                expected = a * b / rho
        elif "fuel_mass_per_product" in raw and "mass_productivity" in raw:
            family = "mass_per_product_times_productivity"
            a = item("fuel_mass_per_product", ["kg/t"], positive=False)
            b = item("mass_productivity", ["t/h"])
            rho = density_value()
            matched_time("fuel_mass_per_product", "mass_productivity")
            if None not in (a, b, rho):
                intermediate["fuel_mass_kg_h"] = a * b
                intermediate["density_kg_l"] = rho
                intermediate["diesel_density_kg_l"] = rho
                expected = a * b / rho
        elif "shaft_power" in raw and "specific_fuel_consumption" in raw:
            family = "shaft_power_times_bsfc"
            power = item("shaft_power", ["kW"])
            bsfc = item("specific_fuel_consumption", ["g/kWh", "g/(kW*h)", "g/(kW·h)"])
            rho = density_value()
            left, right = raw["shaft_power"], raw["specific_fuel_consumption"]
            audit.check("fuel_power_bsfc_pairing", nonempty(left.get("basis")) and nonempty(right.get("basis")),
                        "Power/BSFC inputs lack operating bases", id=oid)
            left_refs = set(reference_ids(left.get("source_ids", left.get("source_id"))))
            right_refs = set(reference_ids(right.get("source_ids", right.get("source_id"))))
            audit.check("fuel_power_bsfc_pairing", bool(left_refs & right_refs),
                        "Power and BSFC do not share a cited source", id=oid)
            if right.get("relation") == "le" or right.get("source_field") == "bsfc_g_kwh_max":
                audit.check("fuel_upper_limits", upper and mode.get("fuel_relation") == "le",
                            "Upper-bound BSFC lost its inequality in fuel result", id=oid)
                if "result_relation" in calc:
                    audit.check("fuel_upper_limits", calc["result_relation"] == "le",
                                "Calculation metadata lost the upper-bound relation", id=oid)
            if None not in (power, bsfc, rho):
                expected = power * bsfc / (1000 * rho)
                intermediate.update(shaft_power_kw=power, specific_fuel_consumption_g_kwh=bsfc,
                                    diesel_density_kg_l=rho, density_kg_l=rho, fuel_mass_kg_h=power * bsfc / 1000)
                audit.check("fuel_power_bsfc_pairing", equal_value(mode.get("power_kw"), power),
                            "Mode power differs from the fuel-calculation input", id=oid)
        elif "fuel_volume" in raw and "shift_observation_duration" in raw:
            family = "observed_volume_over_time"
            volume = item("fuel_volume", ["l", "L", "л"], positive=False)
            duration = item("shift_observation_duration", ["min", "h", "мин", "ч"])
            duration_unit = unit(raw.get("shift_observation_duration", {}).get("unit"))
            duration_hours = duration / 60 if duration is not None and duration_unit in ("min", "мин") else duration
            scope = assumptions.get("fuel_time_scope", {})
            audit.check("fuel_input_time_bases", isinstance(scope, dict) and nonempty(scope.get("origin")),
                        "Volume/time scope matching is not disclosed", id=oid)
            if volume is not None and duration_hours is not None:
                expected = volume / duration_hours
                intermediate.update(fuel_volume_l=volume, observation_hours=duration_hours)
        else:
            audit.check("fuel_formula_family", False, "Unrecognized derived fuel input family", id=oid)
        if expected is None:
            continue
        decimals = calc.get("display_decimals", 2)
        decimals_valid = isinstance(decimals, int) and not isinstance(decimals, bool) and 0 <= decimals <= 6
        audit.check("fuel_display_precision", decimals_valid,
                    "Invalid display precision", id=oid, value=decimals)
        if not decimals_valid:
            decimals = 2
        stored_expected = round(expected, decimals) if status == "estimated" else expected
        for field in ("fuel_l_h_min", "fuel_l_h_max", "fuel_l_h"):
            if mode.get(field) is not None:
                audit.check("fuel_formula_reproduction", equal_value(mode[field], stored_expected),
                            "Formula does not reproduce stored fuel value", id=oid,
                            field=field, actual=mode[field], expected=stored_expected)
        if status in ("calculated", "estimated"):
            audit.check("fuel_formula_traceability", "unrounded_fuel_l_h" in calc,
                        "Unrounded calculation result is missing", id=oid)
            intermediate["unrounded_fuel_l_h"] = expected
        intermediate["display_fuel_l_h"] = round(expected, decimals)
        for field, expected_value in intermediate.items():
            if field in calc:
                audit.check("fuel_formula_intermediates", equal_value(calc[field], expected_value),
                            "Stored intermediate calculation does not match", id=oid,
                            field=field, actual=calc[field], expected=expected_value)
        observations[-1].update(formula_family=family, formula_reproduced_l_h=expected,
                                stored_value_precision=(decimals if status == "estimated" else "unrounded"))
    return observations


def expected_ratio_rows(entities):
    result = {}
    for entity in entities.values():
        if entity.get("type") != "transmission":
            continue
        for direction in ("forward", "reverse"):
            values = entity.get("specs", {}).get("gear_ratios_" + direction)
            labels = entity.get("specs", {}).get("gear_labels_" + direction, [])
            if isinstance(values, dict):
                pairs = list(values.items())
            elif isinstance(values, list):
                pairs = [(labels[i] if isinstance(labels, list) and i < len(labels) else str(i + 1), value)
                         for i, value in enumerate(values)]
            else:
                pairs = []
            for label, value in pairs:
                if number(value):
                    result[(entity["id"], direction, str(label))] = value
    return result


def verify_database(path, data, maps, audit):
    sources, entities, operations, relationships, issues = maps
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    output = {"counts": {}, "entity_sha256": None, "indexes": []}
    try:
        integrity = [row[0] for row in con.execute("PRAGMA integrity_check")]
        audit.check("sqlite_integrity", integrity == ["ok"],
                    "SQLite integrity_check failed", result=integrity)
        foreign_keys = [list(row) for row in con.execute("PRAGMA foreign_key_check")]
        audit.check("sqlite_foreign_keys", not foreign_keys,
                    "SQLite foreign_key_check returned violations", violations=foreign_keys)
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = REQUIRED_TABLES - tables
        audit.check("sqlite_schema", not missing, "Missing required tables", missing=sorted(missing))
        if missing:
            return output
        mode_columns = {row["name"] for row in con.execute("PRAGMA table_info(operating_modes)")}
        required_quality_columns = {"fuel_is_approximate", "fuel_quality_warning", "fuel_relation", "fuel_value_type", "confidence"}
        audit.check("sqlite_fuel_quality_schema", required_quality_columns <= mode_columns,
                    "Schema 1.1 fuel-quality columns are missing", missing=sorted(required_quality_columns - mode_columns))
        required_foreign_keys = {
            "entity_sources": {("entity_id", "entities", "id"), ("source_id", "sources", "id")},
            "specifications": {("entity_id", "entities", "id")},
            "specification_sources": {("specification_id", "specifications", "id"), ("source_id", "sources", "id")},
            "relationships": {("from_entity_id", "entities", "id"), ("to_entity_id", "entities", "id")},
            "relationship_sources": {("relationship_id", "relationships", "id"), ("source_id", "sources", "id")},
            "operating_modes": {("machine_id", "entities", "id"), ("equipment_id", "entities", "id")},
            "operating_mode_sources": {("operating_mode_id", "operating_modes", "id"), ("source_id", "sources", "id")},
            "transmission_ratios": {("transmission_id", "entities", "id"), ("source_id", "sources", "id")},
            "curation_issues": {("entity_id", "entities", "id")},
        }
        for table, required in required_foreign_keys.items():
            actual = {(row["from"], row["table"], row["to"])
                      for row in con.execute("PRAGMA foreign_key_list(" + table + ")")}
            audit.check("sqlite_declared_foreign_keys", required <= actual,
                        "Required foreign-key declarations are missing", table=table,
                        missing=sorted(required - actual))
        for table, columns in (
            ("entities", ("brand", "model")),
            ("entities", ("type", "category")),
            ("specifications", ("field_key", "value_numeric")),
        ):
            indexes = []
            for row in con.execute("PRAGMA index_list(" + table + ")"):
                name = row["name"]
                quoted = '"' + name.replace('"', '""') + '"'
                cols = tuple(r["name"] for r in con.execute("PRAGMA index_info(" + quoted + ")"))
                indexes.append(cols)
                output["indexes"].append({"table": table, "name": name, "columns": list(cols)})
            audit.check("sqlite_lookup_indexes", columns in indexes,
                        "Expected lookup index columns are absent", table=table, columns=list(columns))
        raw_maps = {}
        for table, expected in (
            ("sources", sources), ("entities", entities), ("operating_modes", operations),
            ("relationships", relationships), ("curation_issues", issues),
        ):
            rows = list(con.execute("SELECT * FROM " + table))
            output["counts"][table] = len(rows)
            ids = [row["id"] for row in rows]
            audit.check("sqlite_json_ids", len(ids) == len(set(ids))
                        and set(ids) == set(expected), "JSON/SQLite identifier sets differ", table=table)
            raw_maps[table] = {}
            for row in rows:
                try:
                    raw = json.loads(row["raw_json"])
                except (ValueError, TypeError):
                    audit.check("sqlite_raw_json", False, "Malformed raw_json",
                                table=table, id=row["id"])
                    continue
                raw_maps[table][row["id"]] = raw
                audit.check("sqlite_raw_json", raw == expected.get(row["id"]),
                            "JSON record differs from SQLite raw_json", table=table, id=row["id"])
                if row["id"] not in expected:
                    continue
                record = expected[row["id"]]
                if table == "entities":
                    selected = {key: record.get(key) for key in
                                ("id", "type", "category", "brand", "model", "variant",
                                 "market", "notes")}
                elif table == "sources":
                    selected = {key: record.get(key) for key in
                                ("id", "title", "url", "publisher", "document_date", "locator",
                                 "source_kind")}
                    selected.update(accessed_at=record.get("accessed"),
                                    notes=text_value(record.get("notes")))
                elif table == "relationships":
                    selected = {"id": record["id"], "from_entity_id": record.get("from_id"),
                                "to_entity_id": record.get("to_id"),
                                "relationship_type": record.get("type", "related"),
                                "notes": text_value(record.get("notes"))}
                elif table == "operating_modes":
                    selected = {key: record.get(key) for key in
                                ("id", "machine_id", "equipment_id", "name", "power_kw",
                                 "power_basis", "engine_rpm", "equipment_rpm", "fuel_l_h_min",
                                 "fuel_l_h_max", "fuel_status", "notes", "power_value_type",
                                 "power_kw_min", "power_kw_max", "fuel_scope", "fuel_quality_warning",
                                 "fuel_relation", "fuel_value_type", "confidence")}
                    selected["fuel_is_approximate"] = int(bool(record.get("fuel_is_approximate", False)))
                    selected["mode_description"] = text_value(record.get("mode"))
                    selected["fuel_time_basis"] = record.get("fuel_time_basis", record.get("time_basis"))
                    selected["fuel_measurement_type"] = record.get(
                        "fuel_measurement_type", record.get("measurement_type"))
                    for field in ("machine_id", "equipment_id"):
                        selected[field] = selected[field] or None
                else:
                    selected = {"id": record["id"], "entity_id": record.get("entity_id"),
                                "issue_type": record.get("type", "source_conflict"),
                                "description": record.get("description", record.get("notes", "Требуется проверка"))}
                for column, expected_value in selected.items():
                    if column not in row.keys():
                        # Optional extended mode columns allow older schema snapshots.
                        if table == "operating_modes" and column in (
                            "power_value_type", "power_kw_min", "power_kw_max",
                            "fuel_measurement_type", "fuel_scope"
                        ):
                            audit.warning("Optional extended mode column is absent", column=column)
                            continue
                        audit.check("sqlite_normalized_values", False, "Column is absent",
                                    table=table, column=column)
                        continue
                    audit.check("sqlite_normalized_values", equal_value(row[column], expected_value),
                                "Normalized SQL value differs from JSON", table=table,
                                id=row["id"], field=column, actual=row[column], expected=expected_value)
        output["entity_sha256"] = digest(sorted(raw_maps["entities"].values(), key=lambda e: e["id"]))
        metadata = {}
        for row in con.execute("SELECT key,value_json FROM metadata"):
            metadata[row["key"]] = json.loads(row["value_json"])
        audit.check("sqlite_metadata", metadata == data.get("meta", {}),
                    "JSON metadata differs from SQLite metadata")
        specs_expected = {(e["id"], key): value for e in entities.values()
                          for key, value in e.get("specs", {}).items() if value is not None}
        spec_rows = list(con.execute("SELECT * FROM specifications"))
        spec_by_id = {row["id"]: row for row in spec_rows}
        actual_keys = {(row["entity_id"], row["field_key"]) for row in spec_rows}
        output["counts"]["specifications"] = len(spec_rows)
        audit.check("sqlite_specification_keys", len(spec_rows) == len(actual_keys)
                    and actual_keys == set(specs_expected), "Specification keys differ from JSON")
        for row in spec_rows:
            key = (row["entity_id"], row["field_key"])
            try:
                value = json.loads(row["value_json"])
            except (ValueError, TypeError):
                audit.check("sqlite_specification_values", False, "Malformed specification value_json",
                            id=row["id"])
                continue
            expected = specs_expected.get(key)
            audit.check("sqlite_specification_values", value == expected,
                        "Specification value differs from JSON", entity_id=key[0], field=key[1])
            numeric_expected = expected if number(expected) else None
            textual_expected = expected if isinstance(expected, str) else None
            audit.check("sqlite_specification_values",
                        equal_value(row["value_numeric"], numeric_expected)
                        and row["value_text"] == textual_expected,
                        "Typed specification projection differs from JSON",
                        entity_id=key[0], field=key[1])
            audit.check("sqlite_specification_units",
                        row["unit"] == data.get("meta", {}).get("units", {}).get(key[1]),
                        "SQL unit differs from declared unit metadata", entity_id=key[0], field=key[1])
        for table, key_column, expected_map in (
            ("entity_sources", "entity_id", entities),
            ("operating_mode_sources", "operating_mode_id", operations),
            ("relationship_sources", "relationship_id", relationships),
        ):
            rows = list(con.execute("SELECT * FROM " + table))
            output["counts"][table] = len(rows)
            actual_pairs = {(row[key_column], row["source_id"]) for row in rows}
            expected_pairs = {(record["id"], sid) for record in expected_map.values()
                              for sid in reference_ids(record.get("source_ids"))}
            audit.check("sqlite_source_links", len(actual_pairs) == len(rows)
                        and actual_pairs == expected_pairs,
                        "Evidence-link table differs from JSON", table=table)
        links = list(con.execute("SELECT specification_id,source_id FROM specification_sources"))
        output["counts"]["specification_sources"] = len(links)
        actual_spec_links = set()
        for link in links:
            row = spec_by_id.get(link["specification_id"])
            if row is not None:
                actual_spec_links.add((row["entity_id"], row["field_key"], link["source_id"]))
        expected_spec_links = {
            (eid, field, sid) for eid, field in specs_expected
            for sid in reference_ids(entities[eid].get("field_sources", {}).get(field))
        }
        audit.check("sqlite_filled_specification_sources",
                    len(actual_spec_links) == len(links) and actual_spec_links == expected_spec_links,
                    "Specification evidence links differ from JSON or are missing")
        expected_ratios = expected_ratio_rows(entities)
        ratios = list(con.execute("SELECT * FROM transmission_ratios"))
        output["counts"]["transmission_ratios"] = len(ratios)
        actual_ratios = {(r["transmission_id"], r["direction"], r["gear_label"]): r["ratio"] for r in ratios}
        audit.check("sqlite_transmission_ratios", len(actual_ratios) == len(ratios)
                    and actual_ratios == expected_ratios, "Normalized ratios differ from JSON")
        for row in ratios:
            eid, direction = row["transmission_id"], row["direction"]
            field = "gear_ratios_" + direction
            allowed = reference_ids(entities.get(eid, {}).get("field_sources", {}).get(field))
            audit.check("sqlite_transmission_ratios", number(row["ratio"]) and row["ratio"] > 0
                        and row["source_id"] in allowed,
                        "Invalid ratio value/source", transmission_id=eid, field=field)
        crawl = list(con.execute("SELECT * FROM crawl_targets ORDER BY id"))
        output["counts"]["crawl_targets"] = len(crawl)
        audit.check("sqlite_crawl_targets", [json.loads(r["raw_json"]) for r in crawl]
                    == data.get("crawl_targets", []), "Crawl-target records differ")
        view_rows = list(con.execute("SELECT id,engine_power_kw,engine_power_ps_derived FROM v_catalog"))
        audit.check("sqlite_catalog_view", {r["id"] for r in view_rows} == set(entities)
                    and len(view_rows) == len(entities), "Catalog view misses or duplicates entities")
        for row in view_rows:
            kw = entities[row["id"]].get("specs", {}).get("power_kw")
            expected_hp = kw / 0.73549875 if number(kw) else None
            audit.check("metric_power_conversion", equal_value(row["engine_power_ps_derived"], expected_hp)
                        and equal_value(row["engine_power_kw"], kw if number(kw) else None),
                        "kW-to-metric-PS view conversion is inconsistent", id=row["id"])
    finally:
        con.close()
    return output


def create_registers(directory, data, maps):
    sources, entities, operations, relationships, _ = maps
    by_type = collections.defaultdict(list)
    for entity in entities.values():
        by_type[entity["type"]].append(entity)
    coverage = []
    for kind, items in sorted(by_type.items()):
        fields = sorted({field for item in items for field in item.get("specs", {})})
        for field in fields:
            has_key = [e for e in items if field in e.get("specs", {})]
            filled = [e for e in has_key if e["specs"][field] is not None]
            with_sources = [e for e in filled if reference_ids(e.get("field_sources", {}).get(field))]
            coverage.append({
                "entity_type": kind, "field_key": field, "records_in_type": len(items),
                "key_present": len(has_key), "non_null_values": len(filled),
                "nonempty_values": sum(nonempty(e["specs"][field]) for e in filled),
                "explicit_nulls": len(has_key) - len(filled), "key_absent": len(items) - len(has_key),
                "coverage_percent_of_type": round(100 * len(filled) / len(items), 3),
                "numeric_scalars": sum(number(e["specs"][field]) for e in filled),
                "numeric_or_numeric_collection": sum(contains_number(e["specs"][field]) for e in filled),
                "with_field_source_reference": len(with_sources),
                "unit_declared_in_metadata": data.get("meta", {}).get("units", {}).get(field),
                "denominator_scope": "records_of_this_type_in_this_dataset_not_market",
            })
    write_csv(directory / "field_coverage.csv", (
        "entity_type", "field_key", "records_in_type", "key_present", "non_null_values",
        "nonempty_values", "explicit_nulls", "key_absent", "coverage_percent_of_type",
        "numeric_scalars", "numeric_or_numeric_collection", "with_field_source_reference",
        "unit_declared_in_metadata", "denominator_scope",
    ), coverage)
    usage = {sid: collections.Counter() for sid in sources}
    for label, records in (("entities", entities), ("operations", operations), ("relationships", relationships)):
        for record in records.values():
            for sid in set(reference_ids(record.get("source_ids"))):
                if sid in usage:
                    usage[sid][label] += 1
    for entity in entities.values():
        for field, value in entity.get("specs", {}).items():
            if value is not None:
                for sid in set(reference_ids(entity.get("field_sources", {}).get(field))):
                    if sid in usage:
                        usage[sid]["specifications"] += 1
    source_rows = []
    for sid, source in sorted(sources.items()):
        source_rows.append({
            "source_id": sid, "title": source.get("title"), "publisher": source.get("publisher"),
            "url": source.get("url"), "document_key_without_fragment": source.get("url", "").split("#")[0],
            "document_date": source.get("document_date"), "accessed": source.get("accessed"),
            "source_kind": source.get("source_kind"), "locator": source.get("locator"),
            "entity_references": usage[sid]["entities"], "filled_field_references": usage[sid]["specifications"],
            "mode_references": usage[sid]["operations"], "relationship_references": usage[sid]["relationships"],
            "source_record_sha256": digest(source), "notes": source.get("notes"),
            "verification_scope": "structural_reference_check_only",
        })
    write_csv(directory / "source_register.csv", (
        "source_id", "title", "publisher", "url", "document_key_without_fragment",
        "document_date", "accessed", "source_kind", "locator", "entity_references",
        "filled_field_references", "mode_references", "relationship_references",
        "source_record_sha256", "notes", "verification_scope",
    ), source_rows)
    entity_rows = []
    for eid, entity in sorted(entities.items()):
        specs = entity.get("specs", {})
        known = sorted(k for k, value in specs.items() if value is not None)
        nulls = sorted(k for k, value in specs.items() if value is None)
        relevant = entity.get("type") in ("machine", "engine")
        engine_present = [key for key in ENGINE_FIELDS if nonempty(specs.get(key))] if relevant else []
        engine_missing = [key for key in ENGINE_FIELDS if not nonempty(specs.get(key))] if relevant else []
        fuel_ops = [o for o in operations.values()
                    if eid in (o.get("machine_id"), o.get("equipment_id"))
                    and (o.get("fuel_l_h_min") is not None or o.get("fuel_l_h_max") is not None)]
        entity_rows.append({
            "entity_id": eid, "type": entity.get("type"), "brand": entity.get("brand"),
            "model": entity.get("model"), "variant": entity.get("variant"),
            "detail_level_source": entity.get("detail_level"),
            "baseflag_model_index": int(entity.get("detail_level") == "model_index"),
            "baseflag_normative_reference": int(entity.get("detail_level") == "normative_reference"),
            "known_fields_count": len(known), "known_field_keys": known,
            "numeric_scalar_fields": sum(number(specs[key]) for key in known),
            "engine_fields_applicable_to_type": int(relevant),
            "engine_fields_count": len(engine_present), "engine_fields_present": engine_present,
            "engine_fields_missing": engine_missing, "explicit_unknown_field_count": len(nulls),
            "explicit_unknown_fields": nulls,
            "filled_fields_without_source": [key for key in known
                                            if not reference_ids(entity.get("field_sources", {}).get(key))],
            "row_source_count": len(reference_ids(entity.get("source_ids"))),
            "fuel_point_or_range_count": len(fuel_ops),
            "entity_record_sha256": digest(entity), "verification_scope": "structural_checks_not_full_technical_audit",
        })
    write_csv(directory / "entity_audit.csv", (
        "entity_id", "type", "brand", "model", "variant", "detail_level_source",
        "baseflag_model_index", "baseflag_normative_reference", "known_fields_count", "known_field_keys", "numeric_scalar_fields",
        "engine_fields_applicable_to_type", "engine_fields_count", "engine_fields_present",
        "engine_fields_missing", "explicit_unknown_field_count", "explicit_unknown_fields",
        "filled_fields_without_source", "row_source_count", "fuel_point_or_range_count",
        "entity_record_sha256", "verification_scope",
    ), entity_rows)
    return coverage, entity_rows


def run(directory):
    audit = Audit()
    report = {
        "audit_version": VERSION,
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "verification_scope": "Independent offline structural, cross-format and selected arithmetic checks.",
        "does_not_establish": [
            "Independent technical revalidation of every value against its original document.",
            "Completeness of the Russian market, current sales availability or all model variants.",
            "Authenticity or immutable archival preservation of external source documents.",
            "Browser rendering, browser interaction or operational performance of real machines.",
            "A general fuel-consumption norm from a single measured or calculated point.",
            "Calibration of generalized estimated scenarios for a specific tractor or normative figures as measurements.",
        ],
        "limitations": [],
        "hash_definition": "UTF-8 JSON, sorted keys, compact separators; entity arrays sorted by id. "
                           "Hashes establish snapshot identity and JSON/SQLite agreement, not source truth.",
        "hashes": {},
        "csv_definitions": {
            "field_coverage": "Counts by entity type and each actual field key present in that type. "
                              "Non-null is storage coverage; nonempty is separately counted. "
                              "The denominator is this dataset, never the market.",
            "entity_audit": "Base flag copies explicit detail_level=model_index. Engine fields are an "
                            "eight-field descriptive checklist for machine/engine records; empty fields "
                            "are not proof that a specification is inapplicable. No fully-audited flag.",
        },
    }
    json_path, sqlite_path = directory / "catalog.json", directory / "catalog.sqlite"
    for path in (json_path, sqlite_path):
        audit.check("input_files", path.is_file(), "Required input is absent", filename=path.name)
        if path.is_file():
            report["hashes"][path.name] = file_digest(path)
    try:
        report["hashes"]["verification_script_sha256"] = file_digest(Path(__file__))
        with json_path.open(encoding="utf-8") as stream:
            data = json.load(stream, parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError("Non-finite JSON constant: " + value)))
        maps = validate_json(data, audit)
        sources, entities, operations, relationships, issues = maps
        fuel = validate_fuel(operations, sources, audit)
        counts = {
            "entities": len(entities), "sources": len(sources),
            "documents": len({source.get("url", "").split("#")[0] for source in sources.values()}),
            "specifications": sum(value is not None for entity in entities.values()
                                  for value in entity.get("specs", {}).values()),
            "operations": len(operations), "relationships": len(relationships),
            "fuel_observations": len(fuel),
            "model_index_cards": sum(e.get("detail_level") == "model_index" for e in entities.values()),
            "normative_reference_cards": sum(e.get("detail_level") == "normative_reference" for e in entities.values()),
            **collections.Counter(e.get("type") for e in entities.values()),
        }
        report["dataset_version"] = data.get("meta", {}).get("dataset_version")
        report["counts_json"] = counts
        report["fuel_observations"] = fuel
        report["fuel_summary"] = {
            "measured": sum(f["status"] == "measured" for f in fuel),
            "calculated": sum(f["status"] == "calculated" for f in fuel),
            "estimated": sum(f["status"] == "estimated" for f in fuel),
            "normative": sum(f["status"] == "normative" for f in fuel),
            "published": sum(f["status"] == "published" for f in fuel),
            "numeric_records": len(fuel),
            "upper_bounds": sum(f["upper_bound"] for f in fuel),
            "single_points_excluding_upper_limits": sum(f["single_point"] and not f["upper_bound"] for f in fuel),
            "equal_endpoint_records": sum(f["single_point"] for f in fuel),
            "ranges": sum(not f["single_point"] and not f["upper_bound"] for f in fuel),
            "formula_families": dict(collections.Counter(f.get("formula_family", "measured_or_published") for f in fuel)),
            "all_mode_status_counts": dict(collections.Counter(o.get("fuel_status") for o in operations.values())),
        }
        report["limits_from_catalogue"] = data.get("meta", {}).get("limitations", [])
        report["hashes"]["canonical_entities_json_sha256"] = digest(
            sorted(entities.values(), key=lambda entity: entity["id"]))
        for key, expected in counts.items():
            declared = data.get("meta", {}).get("counts", {}).get(key)
            audit.check("metadata_counts", declared == expected,
                        "Declared JSON metadata count differs from independently counted records",
                        field=key, declared=declared, counted=expected)
        for field, declared in data.get("meta", {}).get("field_coverage", {}).items():
            counted = sum(e.get("specs", {}).get(field) is not None for e in entities.values())
            audit.check("metadata_coverage", counted == declared,
                        "Declared field coverage differs from independently counted records",
                        field=field, declared=declared, counted=counted)
        quality = data.get("meta", {}).get("quality", {})
        if "fuel_status_counts" in quality:
            counted_statuses = dict(collections.Counter(f["status"] for f in fuel))
            audit.check("quality_fuel_status_counts", quality["fuel_status_counts"] == counted_statuses,
                        "Declared numeric-fuel status counts differ", declared=quality["fuel_status_counts"], counted=counted_statuses)
        quality_counts = {
            "source_records_without_document_date": sum(not nonempty(s.get("document_date"))
                                                         for s in sources.values()),
            "numeric_specification_fields": sum(number(v) for e in entities.values()
                                                 for v in e.get("specs", {}).values()),
            "numeric_fuel_points": len(fuel),
            "fuel_ranges": sum(not observation["single_point"] for observation in fuel),
            "curation_issues": len(issues),
        }
        for field, counted in quality_counts.items():
            if field in quality:
                audit.check("quality_metadata_counts", quality[field] == counted,
                            "Quality metadata count differs from actual records", field=field,
                            declared=quality[field], counted=counted)
        db_result = verify_database(sqlite_path, data, maps, audit)
        report["counts_sqlite"] = db_result["counts"]
        report["sqlite_lookup_indexes"] = db_result["indexes"]
        report["hashes"]["canonical_entities_sqlite_sha256"] = db_result["entity_sha256"]
        audit.check("entity_snapshot_hash_agreement",
                    db_result["entity_sha256"] == report["hashes"]["canonical_entities_json_sha256"],
                    "Canonical entity data hashes differ between JSON and SQLite")
        for json_key, sql_table in (
            ("entities", "entities"), ("sources", "sources"), ("operations", "operating_modes"),
            ("relationships", "relationships"), ("specifications", "specifications")
        ):
            audit.check("json_sqlite_counts", counts[json_key] == db_result["counts"].get(sql_table),
                        "JSON and SQLite row counts differ", collection=json_key)
        coverage, entity_rows = create_registers(directory, data, maps)
        report["coverage_csv_rows"] = len(coverage)
        report["entity_audit_csv_rows"] = len(entity_rows)
        report["numeric_fields"] = {
            "scalar_spec_fields": sum(number(v) for e in entities.values()
                                      for v in e.get("specs", {}).values()),
            "scalar_or_collection_spec_fields": sum(contains_number(v) for e in entities.values()
                                                    for v in e.get("specs", {}).values()),
        }
        report["source_register_summary"] = {
            "source_rows_without_document_date": sum(not nonempty(s.get("document_date"))
                                                     for s in sources.values()),
            "unique_documents_definition": "URL before fragment (#); no claim of deduplicating mirrors.",
        }
        for filename in ("field_coverage.csv", "source_register.csv", "entity_audit.csv"):
            report["hashes"][filename] = file_digest(directory / filename)
        report["limitations"].append(
            "Technical correctness is not inferred from source-link presence. Selected formula checks "
            "do not validate all engineering interpretations, compatibility or operating regimes.")
        report["limitations"].append(
            "Unknown values stay unknown. Arrays, intervals and source text remain distinct from scalar "
            "numbers; aggregate counts include archived versions and engine applications.")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        audit.check("verification_execution", False, str(exc), exception_type=type(exc).__name__)
    report["checks"] = [{"name": name, "passed": values["failed"] == 0, **values}
                        for name, values in audit.checks.items()]
    report["passed"] = not audit.errors
    report["errors"] = audit.errors
    report["warnings"] = audit.warnings
    report["checked_assertions"] = sum(values["checked"] for values in audit.checks.values())
    report["failed_assertions"] = len(audit.errors)
    report["input_files_unchanged"] = {}
    for path in (json_path, sqlite_path):
        if path.is_file() and path.name in report["hashes"]:
            same = file_digest(path) == report["hashes"][path.name]
            report["input_files_unchanged"][path.name] = same
            if not same:
                report["passed"] = False
                report["errors"].append({"check": "input_stability",
                                         "message": "Input changed during verification", "filename": path.name})
                report["failed_assertions"] += 1
    (directory / "audit_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "failed_assertions": report["failed_assertions"],
                      "checked_assertions": report["checked_assertions"],
                      "counts": report.get("counts_json", {}),
                      "report": str(directory / "audit_report.json")}, ensure_ascii=False))
    return 0 if report["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--directory", type=Path, required=True,
                        help="Directory containing catalog.json and catalog.sqlite; receives the four audit outputs.")
    args = parser.parse_args()
    directory = args.directory.expanduser().resolve()
    if not directory.is_dir():
        parser.error("--directory must be an existing directory")
    return run(directory)


if __name__ == "__main__":
    sys.exit(main())
