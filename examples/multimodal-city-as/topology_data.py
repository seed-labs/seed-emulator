"""Load portable example data and validate structure and references."""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"


class DataError(ValueError):
    pass


def read_json(path: Path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def validate_schema(value, schema, path="$", root=None):
    """Validate the JSON Schema keyword subset used by this example."""
    root = schema if root is None else root
    if "$ref" in schema:
        target = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        return validate_schema(value, target, path, root)
    types = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "number": lambda v: type(v) in (int, float) and math.isfinite(v),
        "integer": lambda v: type(v) is int,
        "boolean": lambda v: type(v) is bool,
    }
    if "type" in schema and not types[schema["type"]](value):
        raise DataError(f"{path}: expected {schema['type']}")
    if "enum" in schema and value not in schema["enum"]:
        raise DataError(f"{path}: unsupported value {value!r}")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        if missing:
            raise DataError(f"{path}: missing {sorted(missing)}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and value.keys() - properties.keys():
            raise DataError(f"{path}: unknown fields {sorted(value.keys() - properties.keys())}")
        for key, item in value.items():
            if key in properties:
                validate_schema(item, properties[key], f"{path}.{key}", root)
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise DataError(f"{path}: too few items")
        if schema.get("uniqueItems") and len(
            {json.dumps(x, sort_keys=True) for x in value}
        ) != len(value):
            raise DataError(f"{path}: duplicate items")
        for index, item in enumerate(value):
            validate_schema(item, schema.get("items", {}), f"{path}[{index}]", root)
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise DataError(f"{path}: empty string")
    elif type(value) in (float, int):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise DataError(f"{path}: value outside allowed range")


def indexed(items, label):
    result = {}
    for item in items:
        key = item["id"]
        if key in result:
            raise DataError(f"duplicate {label} id: {key}")
        result[key] = item
    return result


def validate_dataset(dataset, schema):
    """Validate topology fields, identifiers, references, and graph structure."""
    validate_schema(dataset, schema)
    cities = indexed(dataset["cities"], "city")
    asns = [city["asn"] for city in cities.values()]
    if len(set(asns)) != len(asns):
        raise DataError("city ASNs must be unique")
    pairs = set()
    for field in ("underlay_links", "modal_connections"):
        indexed(dataset[field], field)
        pairs.clear()
        for link in dataset[field]:
            src, dst = link["from_city"], link["to_city"]
            if src not in cities or dst not in cities or src == dst:
                raise DataError(f"{field}: invalid city reference or self-link")
            pair = tuple(sorted((src, dst))) if link["bidirectional"] else (src, dst)
            key = (pair, link["bidirectional"], link.get("modality"))
            if key in pairs:
                raise DataError(f"{field}: duplicate edge")
            pairs.add(key)
    endpoints = indexed(dataset["endpoints"], "endpoint")
    eids = [item["eid"] for item in endpoints.values()]
    if len(set(eids)) != len(eids):
        raise DataError("duplicate endpoint EID")
    addresses = set()
    for item in endpoints.values():
        if item["city"] not in cities:
            raise DataError("endpoint references unknown city")
        try:
            address = ipaddress.ip_interface(f"{item['ip']}/{item['mask']}")
        except ValueError as exc:
            raise DataError("invalid endpoint address") from exc
        if address.ip in addresses:
            raise DataError("duplicate endpoint address")
        addresses.add(address.ip)


def select_profile(dataset, profile, schema):
    validate_schema(profile, schema)
    collections = {
        "city_ids": "cities",
        "underlay_link_ids": "underlay_links",
        "modal_connection_ids": "modal_connections",
        "endpoint_ids": "endpoints",
    }
    result = {
        "schema_version": dataset["schema_version"],
        "dataset_id": dataset["dataset_id"],
        "profile_id": profile["id"],
    }
    for selected, field in collections.items():
        lookup = indexed(dataset[field], field)
        if set(profile[selected]) - lookup.keys():
            raise DataError(f"{selected}: unknown profile reference")
        result[field] = [lookup[key] for key in profile[selected]]
    cities = {x["id"] for x in result["cities"]}
    graph = {city: set() for city in cities}
    for link in result["underlay_links"] + result["modal_connections"]:
        if not {link["from_city"], link["to_city"]} <= cities:
            raise DataError("profile edge leaves selected cities")
    for link in result["underlay_links"]:
        graph[link["from_city"]].add(link["to_city"])
        if link["bidirectional"]:
            graph[link["to_city"]].add(link["from_city"])
    for endpoint in result["endpoints"]:
        if endpoint["city"] not in cities:
            raise DataError("profile endpoint leaves selected cities")
    for start in cities:
        reached, pending = set(), [start]
        while pending:
            city = pending.pop()
            if city not in reached:
                reached.add(city)
                pending.extend(graph[city] - reached)
        if reached != cities:
            raise DataError("profile underlay graph is not strongly connected")
    return result


def load_topology(data_dir=DATA_DIR, profile="ci"):
    data_dir = Path(data_dir)
    if profile not in {"ci", "national"}:
        raise DataError("profile must be ci or national")
    dataset = read_json(data_dir / "national_topology.json")
    validate_dataset(dataset, read_json(data_dir / "national_topology.schema.json"))
    return select_profile(
        dataset,
        read_json(data_dir / "profiles" / f"{profile}.json"),
        read_json(data_dir / "profile.schema.json"),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA_DIR)
    parser.add_argument("--profile", choices=["ci", "national"], default="ci")
    args = parser.parse_args()
    data = load_topology(args.data, args.profile)
    print(
        json.dumps(
            {
                "profile": args.profile,
                "cities": len(data["cities"]),
                "city_asns": len({x["asn"] for x in data["cities"]}),
                "underlay_links": len(data["underlay_links"]),
                "modal_connections": len(data["modal_connections"]),
                "endpoints": len(data["endpoints"]),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
