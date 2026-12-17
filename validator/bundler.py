import argparse
import logging
import multiprocessing as mp
import re
import sys
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from validator.bundle import Bundle, Resource
from validator.postprocess import postprocess_bundle
from validator.utils import (
    SUPPORTED_EXTENSIONS,
    FileType,
    get_checksum,
    get_file_type,
    json_dump,
    parse_anymarkup_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logging.basicConfig(format="%(levelname)s: %(message)s", level=logging.WARNING)
logger = logging.getLogger(__name__)

# regex to get the schema from the resource files.
# we use multiline as we have a raw string with newlines characters
# we don't use pyyaml to parse it as they are jinja templates in most cases
SCHEMA_RE = re.compile(r"^\$schema: (?P<schema>.+\.ya?ml)$", re.MULTILINE)

CHECKSUM_SCHEMA_FIELD = "$file_sha256sum"


DEFAULT_MAX_WORKERS = 4
_PARALLEL_MIN_FILES = 1000
_BATCH_SIZE = 64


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


def _map_specs[T](
    fn: Callable[[Spec], T], specs: list[Spec], max_workers: int | None
) -> Iterator[T]:
    if max_workers == 1 or len(specs) < _PARALLEL_MIN_FILES:
        yield from map(fn, specs)
        return
    pool: ProcessPoolExecutor | ThreadPoolExecutor
    if "fork" in mp.get_all_start_methods():
        pool = ProcessPoolExecutor(
            max_workers=max_workers, mp_context=mp.get_context("fork")
        )
    else:
        pool = ThreadPoolExecutor(max_workers=max_workers)
    with pool:
        yield from pool.map(fn, specs, chunksize=_BATCH_SIZE)


def bundle_datafiles(
    data_dir: Path,
    max_workers: int | None,
    checksum_field_name: str | None = None,
) -> dict[str, dict]:
    specs = init_specs(data_dir, checksum_field_name)
    return {
        path: build_content(content, checksum_field_name, checksum)
        for path, content, checksum in _map_specs(
            bundle_datafile_spec, specs, max_workers
        )
        if path is not None and content is not None
    }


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
    max_workers: int | None,
) -> dict[str, Resource]:
    specs = init_specs(resource_dir)
    return dict(_map_specs(bundle_resource_spec, specs, max_workers))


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
    max_workers: int | None,
    schema_dir: Path,
    graphql_schema_file: Path,
    data_dir: Path,
    resource_dir: Path,
    git_commit: str,
    git_commit_timestamp: str,
) -> Bundle:
    bundle = Bundle(
        git_commit=git_commit,
        git_commit_timestamp=git_commit_timestamp,
        schemas=bundle_datafiles(
            data_dir=schema_dir,
            max_workers=max_workers,
        ),
        graphql=bundle_graphql(graphql_schema_file),
        data=bundle_datafiles(
            data_dir=data_dir,
            max_workers=max_workers,
            checksum_field_name=CHECKSUM_SCHEMA_FIELD,
        ),
        resources=bundle_resources(
            resource_dir=resource_dir,
            max_workers=max_workers,
        ),
    )
    postprocess_bundle(bundle, checksum_field_name=CHECKSUM_SCHEMA_FIELD)
    return bundle


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bundle datafiles, schemas, graphql schema and resources"
    )
    parser.add_argument(
        "--max-workers",
        "--thread-pool-size",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help="Maximum workers (default: %(default)s).",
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
        max_workers=args.max_workers,
        schema_dir=schema_dir,
        graphql_schema_file=graphql_schema_file,
        data_dir=data_dir,
        resource_dir=resource_dir,
        git_commit=args.git_commit,
        git_commit_timestamp=args.git_commit_timestamp,
    )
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
