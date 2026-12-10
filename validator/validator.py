import argparse
import logging
import multiprocessing as mp
import sys
from collections import defaultdict
from collections.abc import Iterator, Sized
from enum import StrEnum
from itertools import chain
from pathlib import Path
from typing import Any, NamedTuple, NotRequired, TypedDict

import jsonschema_rs
from yaml import YAMLError

from validator.bundle import (
    Bundle,
    Resource,
    load_bundle,
)
from validator.traverse import LeafView, walk_data
from validator.utils import get_available_cpus, json_dump, load_yaml

GRAPHQL_FILE_NAME = "graphql-schemas/schema.yml"
_DRAFT6_META_SCHEMA_URI = "http://json-schema.org/draft-06/schema#"
_DRAFT6_META_SCHEMA_URIS = frozenset({
    "http://json-schema.org/draft-06/schema",
    "http://json-schema.org/draft-06/schema#",
})


logging.basicConfig(format="%(levelname)s: %(message)s", level=logging.WARNING)
logger = logging.getLogger(__name__)


_DRAFT6_META_VALIDATOR = jsonschema_rs.Draft6Validator(
    {"$ref": _DRAFT6_META_SCHEMA_URI},
    validate_formats=False,
)


def _normalize_pattern(pattern: str) -> str:
    # Python re's `$` matches before a trailing newline as well as end-of-string;
    # ECMA-262/Rust regex's `$` only matches end-of-string.
    if pattern.endswith("$") and not pattern.endswith(r"\$"):
        return pattern[:-1] + r"(?:\n?$)"
    return pattern


def _prepare_rs_dict(schema: dict[str, Any], *, is_root: bool) -> dict[str, Any]:
    changed = (is_root and "$schema" in schema) or (
        "description" in schema and not isinstance(schema["description"], (dict, str))
    )
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if (is_root and k == "$schema") or (
            k == "description" and not isinstance(v, (dict, str))
        ):
            continue
        if k == "pattern" and isinstance(v, str):
            nv: Any = _normalize_pattern(v)
        elif isinstance(v, (dict, list)):
            nv = _prepare_rs_schema(v, is_root=False)
        else:
            nv = v
        if nv is not v:
            changed = True
        out[k] = nv
    return out if changed else schema


def _prepare_rs_schema(schema: Any, *, is_root: bool = True) -> Any:  # ruff: ignore[any-type]
    """Strip root $schema (relative paths aren't valid URIs) and normalize trailing `$` regexes."""
    if isinstance(schema, dict):
        return _prepare_rs_dict(schema, is_root=is_root)
    if isinstance(schema, list):
        changed = False
        out: list[Any] = []
        for item in schema:
            ni = (
                _prepare_rs_schema(item, is_root=False)
                if isinstance(item, (dict, list))
                else item
            )
            if ni is not item:
                changed = True
            out.append(ni)
        return out if changed else schema
    return schema


def _to_rs_uri(uri: str) -> str:
    return f"file://{uri}" if uri.startswith("/") else uri


class _ValidatorCache:
    """Caches compiled jsonschema-rs Draft 6 validators backed by an in-memory Registry."""

    def __init__(self, bundle: Bundle) -> None:
        self.bundle = bundle
        self._prepared_schemas: dict[str, Any] = {
            k: _prepare_rs_schema(v, is_root=True) for k, v in bundle.schemas.items()
        }
        self._registry = jsonschema_rs.Registry([
            (_to_rs_uri(k), v) for k, v in self._prepared_schemas.items()
        ])
        self._validators: dict[str, jsonschema_rs.Draft6Validator] = {}
        self._inline_validators: dict[int, jsonschema_rs.Draft6Validator] = {}

    def get_validator(self, schema_url: str) -> jsonschema_rs.Draft6Validator | None:
        val = self._validators.get(schema_url)
        if val is not None:
            return val
        prepared = self._prepared_schemas.get(schema_url)
        if prepared is None:
            return None
        val = jsonschema_rs.Draft6Validator(
            prepared,
            registry=self._registry,
            base_uri=_to_rs_uri(schema_url),
            validate_formats=False,
        )
        self._validators[schema_url] = val
        return val

    def validate_inline(
        self,
        expected_schema: dict[str, Any],
        data: Any,  # ruff: ignore[any-type]
    ) -> None:
        sid = id(expected_schema)
        val = self._inline_validators.get(sid)
        if val is None:
            val = jsonschema_rs.Draft6Validator(
                _prepare_rs_schema(expected_schema, is_root=True),
                validate_formats=False,
            )
            self._inline_validators[sid] = val
        val.validate(data)


class ValidatedFileKind(StrEnum):
    SCHEMA = "SCHEMA"
    FILE = "FILE"
    REF = "REF"
    UNIQUE = "UNIQUE"


class ValidationStatus(StrEnum):
    OK = "OK"
    ERROR = "ERROR"


class _ValidationResult(TypedDict):
    summary: str
    status: ValidationStatus
    schema_url: NotRequired[str]
    reason: NotRequired[str]
    error: NotRequired[str]


class ValidationResult(TypedDict):
    filename: str
    kind: ValidatedFileKind
    result: _ValidationResult


class UniqueConstraintKey(NamedTuple):
    graphql_type: str
    graphql_field: str
    value: Any


class ContextUniqueConstraintKey(NamedTuple):
    filename: str
    jsonpath: str
    field_names: str
    identifier: str


def build_ok_validation_result(
    filename: str,
    kind: ValidatedFileKind,
    schema_url: str | None = None,
    ref: str | None = None,
) -> ValidationResult:
    base_summary = f"OK: {filename}"
    ref_summary = f" ({ref})" if ref else ""
    schema_summary = f" ({schema_url})" if schema_url else ""
    result = _ValidationResult(
        status=ValidationStatus.OK,
        summary=f"{base_summary}{ref_summary}{schema_summary}",
    )
    if schema_url:
        result["schema_url"] = schema_url
    return ValidationResult(
        filename=filename,
        kind=kind,
        result=result,
    )


def build_error_validation_result(
    filename: str,
    kind: ValidatedFileKind,
    reason: str,
    error: str,
    schema_url: str | None = None,
) -> ValidationResult:
    base_summary = f"ERROR: {filename}"
    schema_summary = f" ({schema_url})" if schema_url else ""
    result = _ValidationResult(
        status=ValidationStatus.ERROR,
        reason=reason,
        summary=f"{base_summary}{schema_summary}",
        error=error,
    )
    if schema_url:
        result["schema_url"] = schema_url
    return ValidationResult(
        filename=filename,
        kind=kind,
        result=result,
    )


def _check_draft6_schema(schema: dict[str, Any]) -> None:
    _DRAFT6_META_VALIDATOR.validate(schema)


def validate_schemas(
    bundle: Bundle,
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> Iterator[ValidationResult]:
    for schema_path, schema in bundle.schemas.items():
        res = validate_schema(schema_path, schema, cache, only_errors=only_errors)
        if res is not None:
            yield res


def validate_schema(
    schema_path: str,
    schema: dict[str, Any],
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> ValidationResult | None:
    logger.info("validating schema: %s", schema_path)
    meta_schema_url = schema.get("$schema")
    if meta_schema_url is None:
        return build_error_validation_result(
            filename=schema_path,
            kind=ValidatedFileKind.SCHEMA,
            reason="MISSING_SCHEMA_URL",
            error=f"Missing schema URL in file {schema_path}",
        )

    is_draft6_meta = meta_schema_url in _DRAFT6_META_SCHEMA_URIS
    meta_validator = None if is_draft6_meta else cache.get_validator(meta_schema_url)
    if not is_draft6_meta and meta_validator is None:
        return build_error_validation_result(
            filename=schema_path,
            kind=ValidatedFileKind.SCHEMA,
            reason="META_SCHEMA_NOT_FOUND",
            error=f"Meta schema {meta_schema_url} not found in the file {schema_path}",
            schema_url=meta_schema_url,
        )

    try:
        _check_draft6_schema(schema)
    except jsonschema_rs.ValidationError as e:
        return build_error_validation_result(
            filename=schema_path,
            kind=ValidatedFileKind.SCHEMA,
            reason="SCHEMA_ERROR",
            error=str(e),
            schema_url=meta_schema_url,
        )

    if meta_validator is not None:
        try:
            meta_validator.validate(schema)
        except jsonschema_rs.ValidationError as e:
            return build_error_validation_result(
                filename=schema_path,
                kind=ValidatedFileKind.SCHEMA,
                reason="VALIDATION_ERROR",
                error=str(e),
                schema_url=meta_schema_url,
            )

    if only_errors:
        return None
    return build_ok_validation_result(
        filename=schema_path,
        kind=ValidatedFileKind.SCHEMA,
        schema_url=meta_schema_url,
    )


def find_duplicates[K, V: Sized](data: dict[K, V]) -> Iterator[tuple[K, V]]:
    for key, value in data.items():
        if len(value) > 1:
            yield key, value


def _validate_ref_fast(
    filename: str,
    ref: Any,  # ruff: ignore[any-type]
    schema: Any,  # ruff: ignore[any-type]
    schema_path: str | None,
    bundle_data: dict[str, dict[str, Any]],
    cache: _ValidatorCache,
    *,
    only_errors: bool,
) -> ValidationResult | None:
    ref_data = bundle_data.get(ref)
    if ref_data is None:
        return build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.REF,
            reason="FILE_NOT_FOUND",
            error=f"Reference to file {ref} in file {filename} not found",
        )

    if (
        (ref_data_schema := ref_data.get("$schema"))
        and schema
        and (expected_schema := schema.get("$schemaRef"))
    ):
        if isinstance(expected_schema, str):
            if expected_schema != ref_data_schema:
                return build_error_validation_result(
                    filename=filename,
                    kind=ValidatedFileKind.REF,
                    reason="INCORRECT_SCHEMA",
                    error=f"incorrect schema: got `{ref_data_schema}`, expecting `{expected_schema}`",
                )
        else:
            try:
                cache.validate_inline(expected_schema, ref_data)
            except jsonschema_rs.ValidationError as e:
                return build_error_validation_result(
                    filename=filename,
                    kind=ValidatedFileKind.REF,
                    reason="SCHEMA_REF_VALIDATION_ERROR",
                    error=str(e),
                    schema_url=ref_data_schema,
                )

    if only_errors:
        return None
    return build_ok_validation_result(
        filename=filename,
        kind=ValidatedFileKind.REF,
        schema_url=schema_path,
        ref=ref,
    )


def _record_context_unique_ref(
    datafile_path: str,
    val: Any,  # ruff: ignore[any-type]
    jsonpath: str,
    list_index: int,
    bundle_data: dict[str, dict[str, Any]],
    type_by_schema: dict[str, Any],
    context_unique_constraint: defaultdict[ContextUniqueConstraintKey, list[int]],
) -> None:
    if not val or type(val) is not str:
        return
    ref_data = bundle_data.get(val)
    if not ref_data:
        return
    identifier = ref_data.get("__identifier")
    ref_sp = ref_data.get("$schema")
    if identifier and ref_sp and (ref_gt := type_by_schema.get(ref_sp)):
        ckey = ContextUniqueConstraintKey(
            filename=datafile_path,
            jsonpath=jsonpath,
            field_names=ref_gt.context_unique_field_names_str,
            identifier=identifier,
        )
        context_unique_constraint[ckey].append(list_index)


def _iter_unique_errors(
    unique_constraint: dict[UniqueConstraintKey, list[str]],
    context_unique_constraint: dict[ContextUniqueConstraintKey, list[int]],
) -> Iterator[ValidationResult]:
    for unique_key, filenames in find_duplicates(unique_constraint):
        sorted_filenames = sorted(filenames)
        filename = sorted_filenames[0]
        yield build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.UNIQUE,
            reason="DUPLICATE_UNIQUE_FIELD",
            error=f"The field '{unique_key.graphql_field}' is repeated: {', '.join(sorted_filenames)}",
        )

    for context_unique_key, indices in find_duplicates(context_unique_constraint):
        filename = context_unique_key.filename
        duplicates = ", ".join(
            f"{context_unique_key.jsonpath}/{index}" for index in indices
        )
        yield build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.UNIQUE,
            reason="DUPLICATE_CONTEXT_UNIQUE_FIELD",
            error=f"Context uniqueness error, file: {filename}, fields: {context_unique_key.field_names}, duplicates: {duplicates}",
        )


def _validate_datafiles_chunk(
    bundle: Bundle,
    data_items: list[tuple[str, dict[str, Any]]],
    cache: _ValidatorCache,
    *,
    only_errors: bool,
) -> tuple[
    list[ValidationResult],
    list[ValidationResult],
    dict[UniqueConstraintKey, list[str]],
    dict[ContextUniqueConstraintKey, list[int]],
]:
    file_results = [
        res
        for datafile_path, datafile in data_items
        if (
            res := validate_file(
                datafile_path, datafile, cache, only_errors=only_errors
            )
        )
        is not None
    ]

    bundle_data = bundle.data
    resources = bundle.resources
    gql_lookup = bundle.graphql_lookup
    type_by_schema = gql_lookup.type_by_schema
    unique_field_owners = gql_lookup.unique_field_owners

    ref_results: list[ValidationResult] = []
    unique_constraint: defaultdict[UniqueConstraintKey, list[str]] = defaultdict(list)
    context_unique_constraint: defaultdict[ContextUniqueConstraintKey, list[int]] = (
        defaultdict(list)
    )

    def _on_leaf(leaf: LeafView) -> None:
        val = leaf.value
        if type(val) is str and leaf.is_resource_ref() and val not in resources:
            ref_results.append(
                build_error_validation_result(
                    filename=leaf.datafile_path,
                    kind=ValidatedFileKind.REF,
                    reason="RESOURCE_FILE_NOT_FOUND",
                    error=f"Resource file {val} not found in file {leaf.datafile_path}",
                    schema_url=leaf.schema_path,
                )
            )

        if leaf.key == "$ref":
            ref_res = _validate_ref_fast(
                leaf.datafile_path,
                val,
                leaf.schema,
                leaf.schema_path,
                bundle_data,
                cache,
                only_errors=only_errors,
            )
            if ref_res is not None:
                ref_results.append(ref_res)

        if leaf.gql_type is not None and leaf.gql_field is not None:
            gfn = leaf.gql_field["name"]
            owner = unique_field_owners.get((leaf.gql_type.name, gfn))
            if owner is not None:
                unique_constraint[UniqueConstraintKey(owner, gfn, val)].append(
                    leaf.datafile_path
                )

        if leaf.list_index >= 0 and leaf.key is not None:
            if leaf.key == "$ref":
                _record_context_unique_ref(
                    leaf.datafile_path,
                    val,
                    ".".join(leaf.path_parts[:-1]),
                    leaf.list_index,
                    bundle_data,
                    type_by_schema,
                    context_unique_constraint,
                )
            elif leaf.key == "__identifier" and leaf.gql_type is not None:
                ckey = ContextUniqueConstraintKey(
                    filename=leaf.datafile_path,
                    jsonpath=".".join(leaf.path_parts[:-1]),
                    field_names=leaf.gql_type.context_unique_field_names_str,
                    identifier=val,
                )
                context_unique_constraint[ckey].append(leaf.list_index)

    walk_data(data_items, bundle.schemas, gql_lookup, _on_leaf)

    return (
        file_results,
        ref_results,
        dict(unique_constraint),
        dict(context_unique_constraint),
    )


def validate_datafiles(
    bundle: Bundle,
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> Iterator[ValidationResult]:
    file_results, ref_results, unique_constraint, context_unique_constraint = (
        _validate_datafiles_chunk(
            bundle, list(bundle.data.items()), cache, only_errors=only_errors
        )
    )
    yield from file_results
    yield from ref_results
    yield from _iter_unique_errors(unique_constraint, context_unique_constraint)


def validate_file(
    filename: str,
    data: dict[str, Any],
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> ValidationResult | None:
    logger.info("validating file: %s", filename)
    schema_url = data.get("$schema")
    if schema_url is None:
        return build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.FILE,
            reason="MISSING_SCHEMA_URL",
            error=f"Missing schema URL in file {filename}",
        )

    normalized_schema_url = (
        "/" + schema_url
        if not schema_url.startswith("http") and not schema_url.startswith("/")
        else schema_url
    )

    validator = cache.get_validator(normalized_schema_url)
    if validator is None:
        return build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.FILE,
            reason="SCHEMA_NOT_FOUND",
            error=f"Schema {normalized_schema_url} not found in the file {filename}",
            schema_url=normalized_schema_url,
        )

    try:
        validator.validate(data)
    except jsonschema_rs.ValidationError as e:
        return build_error_validation_result(
            filename=filename,
            kind=ValidatedFileKind.FILE,
            reason="VALIDATION_ERROR",
            error=str(e),
            schema_url=schema_url,
        )

    if only_errors:
        return None
    return build_ok_validation_result(
        filename=filename,
        kind=ValidatedFileKind.FILE,
        schema_url=schema_url,
    )


def validate_resources(
    bundle: Bundle,
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> Iterator[ValidationResult]:
    for resource_path, resource in bundle.resources.items():
        res = validate_resource(resource_path, resource, cache, only_errors=only_errors)
        if res is not None:
            yield res


def validate_resource(
    resource_path: str,
    resource: Resource,
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> ValidationResult | None:
    if resource["$schema"] is None:
        if only_errors:
            return None
        return build_ok_validation_result(
            filename=resource_path,
            kind=ValidatedFileKind.FILE,
        )

    try:
        data = load_yaml(resource["content"])
    except YAMLError:
        logger.warning("We can't validate resource with schema %s", resource_path)
        if only_errors:
            return None
        return build_ok_validation_result(
            filename=resource_path,
            kind=ValidatedFileKind.FILE,
        )

    return validate_file(resource_path, data, cache, only_errors=only_errors)


def validate_graphql(
    bundle: Bundle,
    cache: _ValidatorCache,
    *,
    only_errors: bool = False,
) -> Iterator[ValidationResult]:
    if isinstance(bundle.graphql, dict):
        res = validate_file(
            filename=GRAPHQL_FILE_NAME,
            data=bundle.graphql,
            cache=cache,
            only_errors=only_errors,
        )
        if res is not None:
            yield res

    is_unique_fields = (
        (graphql_type_name, graphql_field)
        for graphql_type_name, graphql_type in bundle.graphql_lookup.graphql_types.items()
        for graphql_field in graphql_type.fields.values()
        if "isUnique" in graphql_field
    )
    for graphql_type_name, graphql_field in is_unique_fields:
        if graphql_type_name not in bundle.graphql_lookup.top_level_graphql_type_names:
            yield build_error_validation_result(
                filename=GRAPHQL_FILE_NAME,
                kind=ValidatedFileKind.SCHEMA,
                reason="IS_UNIQUE_ON_NON_TOP_LEVEL_TYPE",
                error=f"isUnique set on {graphql_type_name}.{graphql_field['name']},"
                f" which is not a top-level type, add datafile to {graphql_type_name}"
                " if there is a datafile mapping to it.",
            )
        if graphql_field["type"] in bundle.graphql_lookup.graphql_types:
            yield build_error_validation_result(
                filename=GRAPHQL_FILE_NAME,
                kind=ValidatedFileKind.SCHEMA,
                reason="IS_UNIQUE_ON_COMPLEX_FIELD",
                error=f"isUnique set on {graphql_type_name}.{graphql_field['name']},"
                f" type {graphql_field['type']} is not a simple type",
            )


_PARALLEL_VALIDATE_MIN_FILES = 1000
_MAX_VALIDATE_WORKERS = 6

# Shared read-only state inherited by forked workers via Copy-on-Write so we only
# pass worker index pairs over IPC instead of pickling the full bundle.
_FORK_BUNDLE: Bundle | None = None
_FORK_DATA_ITEMS: list[tuple[str, dict[str, Any]]] = []
_FORK_RES_ITEMS: list[tuple[str, Resource]] = []
_FORK_CACHE: _ValidatorCache | None = None
_FORK_ONLY_ERRORS: bool = False


def _validate_worker_chunk(
    args: tuple[int, int],
) -> tuple[
    list[ValidationResult],
    list[ValidationResult],
    dict[UniqueConstraintKey, list[str]],
    dict[ContextUniqueConstraintKey, list[int]],
    list[ValidationResult],
]:
    worker_idx, nworkers = args
    bundle = _FORK_BUNDLE
    cache = _FORK_CACHE
    assert bundle is not None
    assert cache is not None
    d_size = (len(_FORK_DATA_ITEMS) + nworkers - 1) // nworkers
    r_size = (len(_FORK_RES_ITEMS) + nworkers - 1) // nworkers
    d_chunk = _FORK_DATA_ITEMS[worker_idx * d_size : (worker_idx + 1) * d_size]
    r_chunk = _FORK_RES_ITEMS[worker_idx * r_size : (worker_idx + 1) * r_size]

    f_res, ref_res, uniq, ctx_uniq = _validate_datafiles_chunk(
        bundle, d_chunk, cache, only_errors=_FORK_ONLY_ERRORS
    )
    r_res = [
        rr
        for rp, res in r_chunk
        if (rr := validate_resource(rp, res, cache, only_errors=_FORK_ONLY_ERRORS))
        is not None
    ]
    return f_res, ref_res, uniq, ctx_uniq, r_res


def _validate_datafiles_and_resources_parallel(
    bundle: Bundle,
    cache: _ValidatorCache,
    nworkers: int,
    *,
    only_errors: bool,
) -> Iterator[ValidationResult]:
    global _FORK_BUNDLE, _FORK_CACHE, _FORK_DATA_ITEMS, _FORK_ONLY_ERRORS, _FORK_RES_ITEMS  # ruff: ignore[global-statement]
    # Pre-initialize graphql_lookup before fork so workers inherit it via CoW.
    _ = bundle.graphql_lookup

    _FORK_BUNDLE = bundle
    _FORK_DATA_ITEMS = list(bundle.data.items())
    _FORK_RES_ITEMS = list(bundle.resources.items())
    _FORK_CACHE = cache
    _FORK_ONLY_ERRORS = only_errors
    try:
        with mp.get_context("fork").Pool(nworkers) as pool:
            worker_outputs = pool.map(
                _validate_worker_chunk, [(i, nworkers) for i in range(nworkers)]
            )
    finally:
        _FORK_BUNDLE = None
        _FORK_DATA_ITEMS = []
        _FORK_RES_ITEMS = []
        _FORK_CACHE = None

    all_file_results: list[ValidationResult] = []
    all_ref_results: list[ValidationResult] = []
    all_res_results: list[ValidationResult] = []
    merged_unique: defaultdict[UniqueConstraintKey, list[str]] = defaultdict(list)
    merged_ctx_unique: defaultdict[ContextUniqueConstraintKey, list[int]] = defaultdict(
        list
    )

    for f_res, ref_res, uniq, ctx_uniq, r_res in worker_outputs:
        all_file_results.extend(f_res)
        all_ref_results.extend(ref_res)
        all_res_results.extend(r_res)
        for uk, fns in uniq.items():
            merged_unique[uk].extend(fns)
        for ck, idxs in ctx_uniq.items():
            merged_ctx_unique[ck].extend(idxs)

    yield from all_file_results
    yield from all_ref_results
    yield from _iter_unique_errors(merged_unique, merged_ctx_unique)
    yield from all_res_results


def validate_bundle(
    bundle: Bundle,
    *,
    only_errors: bool = False,
) -> chain[ValidationResult]:
    # Passing only_errors=True skips allocating OK ValidationResult dicts/strings
    # for tens of thousands of valid files and refs when --only-errors is active.
    cache = _ValidatorCache(bundle)
    nworkers = min(get_available_cpus(), _MAX_VALIDATE_WORKERS)
    if (
        nworkers > 1
        and len(bundle.data) >= _PARALLEL_VALIDATE_MIN_FILES
        and "fork" in mp.get_all_start_methods()
    ):
        return chain(
            validate_schemas(bundle, cache, only_errors=only_errors),
            _validate_datafiles_and_resources_parallel(
                bundle, cache, nworkers, only_errors=only_errors
            ),
            validate_graphql(bundle, cache, only_errors=only_errors),
        )
    return chain(
        validate_schemas(bundle, cache, only_errors=only_errors),
        validate_datafiles(bundle, cache, only_errors=only_errors),
        validate_resources(bundle, cache, only_errors=only_errors),
        validate_graphql(bundle, cache, only_errors=only_errors),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate bundle file")
    parser.add_argument("--only-errors", action="store_true", help="Print only errors")
    parser.add_argument("bundlefile", help="Path of bundle file to validate")
    args = parser.parse_args()

    bundlefile = Path(args.bundlefile)
    if not bundlefile.exists():
        parser.error(f"File not found: {bundlefile}")

    with bundlefile.open(mode="rb") as f:
        bundle = load_bundle(f)

    if args.only_errors:
        errors = list(validate_bundle(bundle, only_errors=True))
        json_dump(errors, sys.stdout, indent=2, sort_keys=True)
    else:
        results = validate_bundle(bundle)
        errors = []
        all_results = []
        for r in results:
            if r["result"]["status"] == ValidationStatus.ERROR:
                errors.append(r)
            all_results.append(r)
        json_dump(all_results, sys.stdout, indent=2, sort_keys=True)

    if errors:
        sys.exit(1)
