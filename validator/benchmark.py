"""
Benchmark harness for qontract-bundler and qontract-validator.

Supports both a deterministic synthetic dataset (for CI regression checks without
needing app-interface) and real local checkouts via --schema-dir/--data-dir.
"""

import argparse
import cProfile
import json
import pstats
import statistics
import sys
import tempfile
import time
import tracemalloc
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from validator.bundle import load_bundle
from validator.bundler import DEFAULT_MAX_WORKERS, build_bundle
from validator.utils import json_dump
from validator.validator import ValidationStatus, validate_bundle

_GIT_COMMIT = "0000000000000000000000000000000000000000"
_GIT_TIMESTAMP = "1700000000"

_COMMON_SCHEMA: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-06/schema",
    "definitions": {
        "crossref": {
            "type": "object",
            "properties": {"$ref": {"type": "string"}},
            "required": ["$ref"],
            "additionalProperties": False,
        },
        "resourceref": {"type": "string"},
        "labels": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
    },
}

_METASCHEMA: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-06/schema",
    "type": "object",
    "properties": {
        "$schema": {"type": "string"},
        "version": {"type": "string"},
        "type": {"type": "string"},
        "properties": {"type": "object"},
        "required": {"type": "array"},
        "additionalProperties": {"type": "boolean"},
    },
    "required": ["$schema", "version", "properties"],
}

_GRAPHQL_META_SCHEMA: dict[str, Any] = {
    "$schema": "/metaschema-1.json",
    "version": "1.0",
    "type": "object",
    "properties": {
        "$schema": {"type": "string", "enum": ["/graphql-schemas-1.yml"]},
        "confs": {"type": "array"},
    },
    "required": ["$schema", "confs"],
    "additionalProperties": False,
}

_TEAM_SCHEMA: dict[str, Any] = {
    "$schema": "/metaschema-1.json",
    "version": "1.0",
    "type": "object",
    "properties": {
        "$schema": {"type": "string", "enum": ["/team-1.yml"]},
        "labels": {"$ref": "/common-1.json#/definitions/labels"},
        "name": {"type": "string", "pattern": "^[a-z0-9-]+$"},
        "description": {"type": "string"},
    },
    "required": ["$schema", "labels", "name"],
    "additionalProperties": False,
}

_SERVICE_SCHEMA: dict[str, Any] = {
    "$schema": "/metaschema-1.json",
    "version": "1.0",
    "type": "object",
    "properties": {
        "$schema": {"type": "string", "enum": ["/service-1.yml"]},
        "labels": {"$ref": "/common-1.json#/definitions/labels"},
        "name": {"type": "string", "pattern": "^[a-z0-9-]+$"},
        "owner": {
            "$ref": "/common-1.json#/definitions/crossref",
            "$schemaRef": "/team-1.yml",
        },
        "resourceTemplate": {"$ref": "/common-1.json#/definitions/resourceref"},
        "targets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "env": {"type": "string"},
                    "replicas": {"type": "integer", "minimum": 1},
                },
                "required": ["env", "replicas"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["$schema", "labels", "name", "owner", "resourceTemplate", "targets"],
    "additionalProperties": False,
}

_RESOURCE_SCHEMA: dict[str, Any] = {
    "$schema": "/metaschema-1.json",
    "version": "1.0",
    "type": "object",
    "properties": {
        "$schema": {"type": "string", "enum": ["/resource-1.yml"]},
        "kind": {"type": "string"},
        "name": {"type": "string"},
        "rules": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "alert": {"type": "string"},
                    "expr": {"type": "string"},
                },
                "required": ["alert", "expr"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["$schema", "kind", "name", "rules"],
    "additionalProperties": False,
}

_GRAPHQL_SCHEMA_YAML = """$schema: /graphql-schemas-1.yml
confs:
- name: Team_v1
  datafile: /team-1.yml
  fields:
  - name: name
    type: string
    isUnique: true
  - name: description
    type: string
- name: Target_v1
  fields:
  - name: env
    type: string
    isContextUnique: true
  - name: replicas
    type: int
- name: Service_v1
  datafile: /service-1.yml
  fields:
  - name: name
    type: string
    isUnique: true
  - name: owner
    type: Team_v1
  - name: resourceTemplate
    type: string
  - name: targets
    type: Target_v1
"""


@dataclass(frozen=True)
class BenchmarkStats:
    median_s: float
    min_s: float
    max_s: float
    runs_s: list[float]


@dataclass(frozen=True)
class ProfileStats:
    total_calls: int
    peak_bytes: int


@dataclass(frozen=True)
class BenchmarkReport:
    num_schemas: int
    num_datafiles: int
    num_resources: int
    bundle_bytes: int
    bundler: BenchmarkStats
    validator: BenchmarkStats
    bundler_validate: BenchmarkStats
    bundler_profile: ProfileStats
    validator_profile: ProfileStats


def generate_synthetic_dataset(
    root: Path,
    *,
    num_datafiles: int = 2000,
    num_resources: int = 300,
) -> tuple[Path, Path, Path, Path]:
    """Generate a realistic synthetic schemas/graphql/data/resources directory tree."""
    schema_dir = root / "schemas"
    graphql_dir = root / "graphql-schemas"
    data_dir = root / "data"
    resource_dir = root / "resources"
    for d in (schema_dir, graphql_dir, data_dir, resource_dir):
        d.mkdir(parents=True, exist_ok=True)

    (schema_dir / "common-1.json").write_text(
        json.dumps(_COMMON_SCHEMA), encoding="utf-8"
    )
    (schema_dir / "metaschema-1.json").write_text(
        json.dumps(_METASCHEMA), encoding="utf-8"
    )
    (schema_dir / "graphql-schemas-1.yml").write_text(
        json.dumps(_GRAPHQL_META_SCHEMA), encoding="utf-8"
    )
    (schema_dir / "team-1.yml").write_text(json.dumps(_TEAM_SCHEMA), encoding="utf-8")
    (schema_dir / "service-1.yml").write_text(
        json.dumps(_SERVICE_SCHEMA), encoding="utf-8"
    )
    (schema_dir / "resource-1.yml").write_text(
        json.dumps(_RESOURCE_SCHEMA), encoding="utf-8"
    )

    graphql_file = graphql_dir / "schema.yml"
    graphql_file.write_text(_GRAPHQL_SCHEMA_YAML, encoding="utf-8")

    num_teams = max(1, min(50, num_datafiles // 10 or 1))
    num_services = max(0, num_datafiles - num_teams)
    actual_resources = max(1, num_resources)

    teams_dir = data_dir / "teams"
    teams_dir.mkdir(exist_ok=True)
    for i in range(num_teams):
        (teams_dir / f"team-{i:04d}.yml").write_text(
            f"$schema: /team-1.yml\n"
            f"labels:\n"
            f"  tier: platform\n"
            f"name: team-{i:04d}\n"
            f"description: Synthetic team {i}\n",
            encoding="utf-8",
        )

    for i in range(actual_resources):
        res_bucket = resource_dir / f"group-{i % 10:02d}"
        res_bucket.mkdir(exist_ok=True)
        (res_bucket / f"rules-{i:04d}.yml").write_text(
            f"$schema: /resource-1.yml\n"
            f"kind: PrometheusRule\n"
            f"name: rule-{i:04d}\n"
            f"rules:\n"
            f"- alert: HighLatency{i}\n"
            f"  expr: rate(http_requests_total[5m]) > 0.5\n",
            encoding="utf-8",
        )

    for i in range(num_services):
        svc_bucket = data_dir / "services" / f"svc-{i % 20:02d}"
        svc_bucket.mkdir(parents=True, exist_ok=True)
        team_idx = i % num_teams
        res_idx = i % actual_resources
        (svc_bucket / f"service-{i:05d}.yml").write_text(
            f"$schema: /service-1.yml\n"
            f"labels:\n"
            f"  service: svc-{i:05d}\n"
            f"name: svc-{i:05d}\n"
            f"owner:\n"
            f"  $ref: /teams/team-{team_idx:04d}.yml\n"
            f"resourceTemplate: /group-{res_idx % 10:02d}/rules-{res_idx:04d}.yml\n"
            f"targets:\n"
            f"- env: stage\n"
            f"  replicas: 2\n"
            f"- env: prod\n"
            f"  replicas: 3\n",
            encoding="utf-8",
        )

    return schema_dir, graphql_file, data_dir, resource_dir


def profile_bundler_and_validator(
    *,
    schema_dir: Path,
    graphql_schema_file: Path,
    data_dir: Path,
    resource_dir: Path,
) -> tuple[ProfileStats, ProfileStats]:
    """Measure deterministic single-process Python call counts and peak heap allocations."""
    tracemalloc.start()
    pr_bundle = cProfile.Profile()
    pr_bundle.enable()
    bundle = build_bundle(
        max_workers=1,
        schema_dir=schema_dir,
        graphql_schema_file=graphql_schema_file,
        data_dir=data_dir,
        resource_dir=resource_dir,
        git_commit=_GIT_COMMIT,
        git_commit_timestamp=_GIT_TIMESTAMP,
    )
    pr_bundle.disable()
    _, peak_bundle_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    bundle_calls: int = pstats.Stats(pr_bundle).total_calls  # type: ignore[attr-defined]

    tracemalloc.start()
    pr_validate = cProfile.Profile()
    pr_validate.enable()
    errors = [
        r
        for r in validate_bundle(bundle)
        if r["result"]["status"] == ValidationStatus.ERROR
    ]
    pr_validate.disable()
    _, peak_validate_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    validate_calls: int = pstats.Stats(pr_validate).total_calls  # type: ignore[attr-defined]
    if errors:
        msg = f"Profiled bundle failed validation with {len(errors)} errors"
        raise RuntimeError(msg)

    return (
        ProfileStats(total_calls=bundle_calls, peak_bytes=peak_bundle_bytes),
        ProfileStats(total_calls=validate_calls, peak_bytes=peak_validate_bytes),
    )


def _summarize(samples: list[float]) -> BenchmarkStats:
    return BenchmarkStats(
        median_s=round(statistics.median(samples), 4),
        min_s=round(min(samples), 4),
        max_s=round(max(samples), 4),
        runs_s=[round(s, 4) for s in samples],
    )


def run_benchmark(
    *,
    schema_dir: Path,
    graphql_schema_file: Path,
    data_dir: Path,
    resource_dir: Path,
    runs: int = 3,
    max_workers: int | None = DEFAULT_MAX_WORKERS,
) -> BenchmarkReport:
    """Benchmark bundler, validator, and in-memory bundle+validate over N runs."""
    bundler_times: list[float] = []
    validator_times: list[float] = []
    combined_times: list[float] = []
    bundle_bytes = 0
    num_schemas = 0
    num_datafiles = 0
    num_resources = 0

    with tempfile.TemporaryDirectory(prefix="qv-bench-") as tmp:
        bundle_path = Path(tmp) / "bundle.json"

        for _ in range(runs):
            t0 = time.perf_counter()
            bundle = build_bundle(
                max_workers=max_workers,
                schema_dir=schema_dir,
                graphql_schema_file=graphql_schema_file,
                data_dir=data_dir,
                resource_dir=resource_dir,
                git_commit=_GIT_COMMIT,
                git_commit_timestamp=_GIT_TIMESTAMP,
            )
            with bundle_path.open("w", encoding="utf-8") as out:
                json_dump(
                    {
                        "graphql": bundle.graphql,
                        "data": bundle.data,
                        "schemas": bundle.schemas,
                        "resources": bundle.resources,
                        "git_commit": bundle.git_commit,
                        "git_commit_timestamp": bundle.git_commit_timestamp,
                    },
                    out,
                    compact=True,
                    sort_keys=True,
                )
            t1 = time.perf_counter()
            bundler_times.append(t1 - t0)

            num_schemas = len(bundle.schemas)
            num_datafiles = len(bundle.data)
            num_resources = len(bundle.resources)
            bundle_bytes = bundle_path.stat().st_size

            t2 = time.perf_counter()
            with bundle_path.open("rb") as inp:
                loaded = load_bundle(inp)
            errors = [
                r
                for r in validate_bundle(loaded)
                if r["result"]["status"] == ValidationStatus.ERROR
            ]
            t3 = time.perf_counter()
            if errors:
                msg = f"Benchmark bundle failed validation with {len(errors)} errors"
                raise RuntimeError(msg)
            validator_times.append(t3 - t2)

            t4 = time.perf_counter()
            bundle2 = build_bundle(
                max_workers=max_workers,
                schema_dir=schema_dir,
                graphql_schema_file=graphql_schema_file,
                data_dir=data_dir,
                resource_dir=resource_dir,
                git_commit=_GIT_COMMIT,
                git_commit_timestamp=_GIT_TIMESTAMP,
            )
            errors2 = [
                r
                for r in validate_bundle(bundle2)
                if r["result"]["status"] == ValidationStatus.ERROR
            ]
            if errors2:
                msg = f"In-memory validation failed with {len(errors2)} errors"
                raise RuntimeError(msg)
            t5 = time.perf_counter()
            combined_times.append(t5 - t4)

    bundler_profile, validator_profile = profile_bundler_and_validator(
        schema_dir=schema_dir,
        graphql_schema_file=graphql_schema_file,
        data_dir=data_dir,
        resource_dir=resource_dir,
    )

    return BenchmarkReport(
        num_schemas=num_schemas,
        num_datafiles=num_datafiles,
        num_resources=num_resources,
        bundle_bytes=bundle_bytes,
        bundler=_summarize(bundler_times),
        validator=_summarize(validator_times),
        bundler_validate=_summarize(combined_times),
        bundler_profile=bundler_profile,
        validator_profile=validator_profile,
    )


def _format_report(report: BenchmarkReport) -> str:
    size_mb = report.bundle_bytes / (1024 * 1024)
    b_mb = report.bundler_profile.peak_bytes / (1024 * 1024)
    v_mb = report.validator_profile.peak_bytes / (1024 * 1024)
    return (
        f"Dataset: {report.num_schemas} schemas, {report.num_datafiles} datafiles, "
        f"{report.num_resources} resources ({size_mb:.2f} MB)\n"
        f"  bundler:          median={report.bundler.median_s:.3f}s "
        f"(min={report.bundler.min_s:.3f}s, max={report.bundler.max_s:.3f}s) "
        f"| calls={report.bundler_profile.total_calls:,} peak_mem={b_mb:.2f} MB\n"
        f"  validator:        median={report.validator.median_s:.3f}s "
        f"(min={report.validator.min_s:.3f}s, max={report.validator.max_s:.3f}s) "
        f"| calls={report.validator_profile.total_calls:,} peak_mem={v_mb:.2f} MB\n"
        f"  bundle+validate:  median={report.bundler_validate.median_s:.3f}s "
        f"(min={report.bundler_validate.min_s:.3f}s, max={report.bundler_validate.max_s:.3f}s)\n"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark qontract-bundler and qontract-validator"
    )
    parser.add_argument("--runs", type=int, default=3, help="Number of timed runs")
    parser.add_argument(
        "--max-workers",
        "--thread-pool-size",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help="Maximum workers (default: %(default)s).",
    )
    parser.add_argument(
        "--datafiles", type=int, default=2000, help="Synthetic datafile count"
    )
    parser.add_argument(
        "--resources", type=int, default=300, help="Synthetic resource count"
    )
    parser.add_argument("--schema-dir", type=Path, help="Real schema directory")
    parser.add_argument(
        "--graphql-schema-file", type=Path, help="Real GraphQL schema file"
    )
    parser.add_argument("--data-dir", type=Path, help="Real data directory")
    parser.add_argument("--resource-dir", type=Path, help="Real resource directory")
    parser.add_argument(
        "--max-bundler-seconds",
        type=float,
        help="Fail if bundler median exceeds this threshold",
    )
    parser.add_argument(
        "--max-validator-seconds",
        type=float,
        help="Fail if validator median exceeds this threshold",
    )
    parser.add_argument("--json", action="store_true", help="Print report as JSON")
    args = parser.parse_args(argv)

    real_paths = [
        args.schema_dir,
        args.graphql_schema_file,
        args.data_dir,
        args.resource_dir,
    ]
    if any(p is not None for p in real_paths):
        if not all(p is not None for p in real_paths):
            parser.error(
                "Pass all four of --schema-dir, --graphql-schema-file, --data-dir, --resource-dir"
            )
        report = run_benchmark(
            schema_dir=args.schema_dir,
            graphql_schema_file=args.graphql_schema_file,
            data_dir=args.data_dir,
            resource_dir=args.resource_dir,
            runs=args.runs,
            max_workers=args.max_workers,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="qv-synth-") as tmp:
            s_dir, gql_file, d_dir, r_dir = generate_synthetic_dataset(
                Path(tmp),
                num_datafiles=args.datafiles,
                num_resources=args.resources,
            )
            report = run_benchmark(
                schema_dir=s_dir,
                graphql_schema_file=gql_file,
                data_dir=d_dir,
                resource_dir=r_dir,
                runs=args.runs,
                max_workers=args.max_workers,
            )

    if args.json:
        sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    else:
        sys.stdout.write(_format_report(report))

    failed = False
    if (
        args.max_bundler_seconds is not None
        and report.bundler.median_s > args.max_bundler_seconds
    ):
        sys.stderr.write(
            f"FAIL: bundler median {report.bundler.median_s:.3f}s > {args.max_bundler_seconds:.3f}s\n"
        )
        failed = True
    if (
        args.max_validator_seconds is not None
        and report.validator.median_s > args.max_validator_seconds
    ):
        sys.stderr.write(
            f"FAIL: validator median {report.validator.median_s:.3f}s > {args.max_validator_seconds:.3f}s\n"
        )
        failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
