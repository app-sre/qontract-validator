import argparse
import hashlib
import logging
import multiprocessing as mp
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson

from validator.bundle import Bundle, Resource
from validator.postprocess import postprocess_bundle
from validator.utils import (
    SUPPORTED_EXTENSIONS,
    FileType,
    get_available_cpus,
    get_checksum,
    get_file_type,
    json_dump,
    load_yaml,
    parse_anymarkup_file,
)

logging.basicConfig(format="%(levelname)s: %(message)s", level=logging.WARNING)
logger = logging.getLogger(__name__)

# regex to get the schema from the resource files.
# we use multiline as we have a raw string with newlines characters
# we don't use pyyaml to parse it as they are jinja templates in most cases
SCHEMA_RE = re.compile(r"^\$schema: (?P<schema>.+\.ya?ml)$", re.MULTILINE)

CHECKSUM_SCHEMA_FIELD = "$file_sha256sum"
_DATA_EXTENSIONS = (".yml", ".yaml", ".json")
_PARALLEL_MIN_DIRS = 6


@dataclass(frozen=True)
class Spec:
    work_dir: Path
    root: Path
    name: str
    checksum_field_name: str | None = None


def build_content(
    content: dict,
    checksum_field_name: str | None = None,
    checksum: str | None = None,
) -> dict:
    if checksum_field_name:
        content[checksum_field_name] = checksum
    return content


def _split_top_dirs(root: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """Split a directory 1 level deep so workers can walk subdirectories in parallel."""
    root_str = root.as_posix()
    prefix_len = len(root_str)
    dirs: list[str] = []
    files: list[tuple[str, str]] = []

    def _collect(d: str, depth: int) -> None:
        with os.scandir(d) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth > 0:
                        _collect(entry.path, depth - 1)
                    else:
                        dirs.append(entry.path)
                else:
                    files.append((entry.path[prefix_len:], entry.path))

    _collect(root_str, 1)
    return dirs, files


def _scan_dirs(
    dirs: list[str],
    prefix_len: int,
    extensions: tuple[str, ...] | None = None,
) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    stack = list(dirs)
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif extensions is None or name.endswith(extensions):
                    files.append((entry.path[prefix_len:], entry.path))
    return files


def _load_datafile_chunk(
    args: tuple[list[tuple[str, str]], str | None],
) -> dict[str, dict[str, Any]]:
    files, checksum_field_name = args
    out: dict[str, dict[str, Any]] = {}
    for rel_path, full_path in files:
        raw = Path(full_path).read_bytes()
        content = orjson.loads(raw) if full_path.endswith(".json") else load_yaml(raw)
        if content is not None:
            if checksum_field_name:
                content[checksum_field_name] = hashlib.sha256(raw).hexdigest()
            out[rel_path] = content
    return out


def _load_resource_chunk(files: list[tuple[str, str]]) -> dict[str, Resource]:
    out: dict[str, Resource] = {}
    for rel_path, full_path in files:
        raw = Path(full_path).read_bytes()
        text = raw.decode("utf-8")
        schema: str | None = None
        if full_path.endswith((".yml", ".yaml")) and (m := SCHEMA_RE.search(text)):
            schema = m.group("schema")
        out[rel_path] = Resource({
            "path": rel_path,
            "content": text,
            "$schema": schema,
            "sha256sum": hashlib.sha256(raw).hexdigest(),
            "backrefs": [],
        })
    return out


def _load_data_dirs_chunk(
    args: tuple[list[str], list[tuple[str, str]], int, str | None],
) -> dict[str, dict[str, Any]]:
    dirs, extra_files, prefix_len, checksum_field_name = args
    files = _scan_dirs(dirs, prefix_len, _DATA_EXTENSIONS)
    files.extend(
        (rel, full) for rel, full in extra_files if full.endswith(_DATA_EXTENSIONS)
    )
    return _load_datafile_chunk((files, checksum_field_name))


def _load_res_dirs_chunk(
    args: tuple[list[str], list[tuple[str, str]], int],
) -> dict[str, Resource]:
    dirs, extra_files, prefix_len = args
    files = _scan_dirs(dirs, prefix_len)
    files.extend(extra_files)
    return _load_resource_chunk(files)


def bundle_datafiles(
    data_dir: Path,
    thread_pool_size: int,  # ruff: ignore[unused-function-argument]
    checksum_field_name: str | None = None,
) -> dict[str, dict]:
    root_str = data_dir.as_posix()
    files = _scan_dirs([root_str], len(root_str), _DATA_EXTENSIONS)
    return _load_datafile_chunk((files, checksum_field_name))


def bundle_datafile_spec(spec: Spec) -> tuple[str | None, dict | None, str | None]:
    path = spec.root / spec.name
    if path.suffix not in SUPPORTED_EXTENSIONS:
        return None, None, None
    rel_abs_path = path.as_posix().removeprefix(spec.work_dir.as_posix())
    logger.info("Processing: %s\n", rel_abs_path)
    content, checksum = parse_anymarkup_file(path, spec.checksum_field_name)
    return rel_abs_path, content, checksum


def bundle_resources(
    resource_dir: Path,
    thread_pool_size: int,  # ruff: ignore[unused-function-argument]
) -> dict[str, Resource]:
    root_str = resource_dir.as_posix()
    files = _scan_dirs([root_str], len(root_str))
    return _load_resource_chunk(files)


def get_schema_from_resource(
    path: Path,
    content: str,
) -> str | None:
    if get_file_type(path) != FileType.YAML:
        return None
    if s := SCHEMA_RE.search(content):
        return s.group("schema")
    return None


def bundle_resource_spec(spec: Spec) -> tuple[str, Resource]:
    path = spec.root / spec.name
    rel_abs_path = path.as_posix().removeprefix(spec.work_dir.as_posix())

    logger.info("Resource: %s\n", rel_abs_path)
    data = path.read_bytes()
    content = data.decode("utf-8")
    schema = get_schema_from_resource(path, content)
    sha256sum = get_checksum(data)
    return rel_abs_path, Resource({
        "path": rel_abs_path,
        "content": content,
        "$schema": schema,
        "sha256sum": sha256sum,
        "backrefs": [],
    })


def init_specs(
    work_dir: Path,
    checksum_field_name: str | None = None,
) -> list[Spec]:
    return [
        Spec(
            work_dir=work_dir,
            root=root,
            name=name,
            checksum_field_name=checksum_field_name,
        )
        for root, _, files in work_dir.walk(top_down=False)
        for name in files
        if not name.startswith(".")
    ]


def bundle_graphql(graphql_schema_file: Path) -> dict:
    if not graphql_schema_file.is_file():
        msg = f"could not find file {graphql_schema_file}"
        raise FileNotFoundError(msg)
    content, _ = parse_anymarkup_file(graphql_schema_file)
    if confs := content.get("confs"):
        content["confs"] = sorted(confs, key=lambda conf: conf.get("name") or "")
    return content


def build_bundle(
    thread_pool_size: int,
    schema_dir: Path,
    graphql_schema_file: Path,
    data_dir: Path,
    resource_dir: Path,
    git_commit: str,
    git_commit_timestamp: str,
) -> Bundle:
    schemas = bundle_datafiles(schema_dir, thread_pool_size)
    graphql = bundle_graphql(graphql_schema_file)
    d_dirs, d_top = _split_top_dirs(data_dir)
    r_dirs, r_top = _split_top_dirs(resource_dir)
    d_prefix = len(data_dir.as_posix())
    r_prefix = len(resource_dir.as_posix())

    # Use a fork-based process pool rather than threads: YAML parsing holds the GIL,
    # so separate processes parallelize both disk I/O and parsing.
    nworkers = min(thread_pool_size, get_available_cpus())
    if (
        nworkers > 1
        and "fork" in mp.get_all_start_methods()
        and len(d_dirs) + len(r_dirs) >= _PARALLEL_MIN_DIRS
    ):
        d_batch = max(1, len(d_dirs) // (nworkers * 4))
        r_batch = max(1, len(r_dirs) // (nworkers * 4))
        data_chunks: list[tuple[list[str], list[tuple[str, str]], int, str | None]] = [
            (d_dirs[i : i + d_batch], [], d_prefix, CHECKSUM_SCHEMA_FIELD)
            for i in range(0, len(d_dirs), d_batch)
        ]
        if d_top:
            data_chunks.append(([], d_top, d_prefix, CHECKSUM_SCHEMA_FIELD))
        res_chunks: list[tuple[list[str], list[tuple[str, str]], int]] = [
            (r_dirs[i : i + r_batch], [], r_prefix)
            for i in range(0, len(r_dirs), r_batch)
        ]
        if r_top:
            res_chunks.append(([], r_top, r_prefix))

        with mp.get_context("fork").Pool(nworkers) as pool:
            data_future = pool.map_async(
                _load_data_dirs_chunk, data_chunks, chunksize=1
            )
            res_future = pool.map_async(_load_res_dirs_chunk, res_chunks, chunksize=1)
            data: dict[str, dict[str, Any]] = {}
            for d_part in data_future.get():
                data.update(d_part)
            resources: dict[str, Resource] = {}
            for r_part in res_future.get():
                resources.update(r_part)
    else:
        data = _load_data_dirs_chunk((d_dirs, d_top, d_prefix, CHECKSUM_SCHEMA_FIELD))
        resources = _load_res_dirs_chunk((r_dirs, r_top, r_prefix))

    bundle = Bundle(
        git_commit=git_commit,
        git_commit_timestamp=git_commit_timestamp,
        schemas=schemas,
        graphql=graphql,
        data=data,
        resources=resources,
    )
    postprocess_bundle(bundle, checksum_field_name=CHECKSUM_SCHEMA_FIELD)
    return bundle


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bundle datafiles, schemas, graphql schema and resources"
    )
    parser.add_argument(
        "--thread-pool-size",
        type=int,
        default=10,
        help="number of threads to run in parallel.",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Experimental: validate the bundle in-memory before writing it to stdout (errors printed to stderr).",
    )
    parser.add_argument("schema_dir", help="Schema directory path")
    parser.add_argument("graphql_schema_file", help="GraphQL schema file path")
    parser.add_argument("data_dir", help="Data directory path")
    parser.add_argument("resource_dir", help="Resource directory path")
    parser.add_argument("git_commit", help="Git commit hash")
    parser.add_argument("git_commit_timestamp", help="Git commit timestamp")
    args = parser.parse_args()

    schema_dir = Path(args.schema_dir)
    graphql_schema_file = Path(args.graphql_schema_file)
    data_dir = Path(args.data_dir)
    resource_dir = Path(args.resource_dir)

    for path in [schema_dir, graphql_schema_file, data_dir, resource_dir]:
        if not path.exists():
            parser.error(f"Path does not exist: {path}")

    bundle = build_bundle(
        thread_pool_size=args.thread_pool_size,
        schema_dir=schema_dir,
        graphql_schema_file=graphql_schema_file,
        data_dir=data_dir,
        resource_dir=resource_dir,
        git_commit=args.git_commit,
        git_commit_timestamp=args.git_commit_timestamp,
    )
    if args.validate:
        from validator.validator import (  # ruff: ignore[import-outside-top-level]
            validate_bundle,
        )

        if errors := list(validate_bundle(bundle, only_errors=True)):
            json_dump(errors, sys.stderr, indent=2, sort_keys=True)
            sys.exit(1)

    # Build the top-level dict directly instead of dataclasses.asdict(bundle),
    # which deep-copies every nested dict and list in the bundle.
    json_dump(
        {
            "graphql": bundle.graphql,
            "data": bundle.data,
            "schemas": bundle.schemas,
            "resources": bundle.resources,
            "git_commit": bundle.git_commit,
            "git_commit_timestamp": bundle.git_commit_timestamp,
        },
        sys.stdout,
        compact=True,
        sort_keys=True,
    )
