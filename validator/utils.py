import hashlib
import json
import math
import os
from enum import StrEnum
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

import orjson
import yaml

if TYPE_CHECKING:
    from pathlib import PurePath

JSON_COMPACT_SEPARATORS = (",", ":")
_ORJSON_INDENT = 2
_CGROUP_V2_CPU_MAX = Path("/sys/fs/cgroup/cpu.max")
_CGROUP_V1_QUOTA = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
_CGROUP_V1_PERIOD = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")


def _read_cgroup_cpu_limit(
    v2_path: Path = _CGROUP_V2_CPU_MAX,
    v1_quota_path: Path = _CGROUP_V1_QUOTA,
    v1_period_path: Path = _CGROUP_V1_PERIOD,
) -> int | None:
    """Return effective CPU count from cgroup v2 or v1 quota, or None if unlimited/unavailable."""
    try:
        parts = v2_path.read_text(encoding="utf-8").split()
        if len(parts) == 2 and parts[0] != "max":  # ruff: ignore[magic-value-comparison]
            quota, period = int(parts[0]), int(parts[1])
            if quota > 0 and period > 0:
                return max(1, math.ceil(quota / period))
    except OSError, ValueError:
        pass

    try:
        quota = int(v1_quota_path.read_text(encoding="utf-8").strip())
        period = int(v1_period_path.read_text(encoding="utf-8").strip())
        if quota > 0 and period > 0:
            return max(1, math.ceil(quota / period))
    except OSError, ValueError:
        pass

    return None


def get_available_cpus() -> int:
    """Return usable CPU count, honoring Linux process affinity and cgroup CPU quotas."""
    if hasattr(os, "sched_getaffinity"):
        host_cpus = len(os.sched_getaffinity(0))
    else:
        host_cpus = os.cpu_count() or 1
    cgroup_cpus = _read_cgroup_cpu_limit()
    if cgroup_cpus is not None:
        return min(host_cpus, cgroup_cpus)
    return max(1, host_cpus)


class FileType(StrEnum):
    YAML = "yaml"
    JSON = "json"


SUPPORTED_EXTENSIONS = {
    ".yaml": FileType.YAML,
    ".yml": FileType.YAML,
    ".json": FileType.JSON,
}


def get_file_type(path: PurePath) -> FileType | None:
    return SUPPORTED_EXTENSIONS.get(path.suffix)


def get_checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_yaml(data: str | bytes) -> dict:
    if hasattr(yaml, "CSafeLoader"):
        return yaml.load(data, Loader=yaml.CSafeLoader)
    return yaml.load(data, Loader=yaml.SafeLoader)


def _orjson_dumps_bytes(
    data: Any,  # ruff: ignore[any-type]
    *,
    compact: bool = False,
    indent: int | None = None,
    sort_keys: bool = False,
) -> bytes | None:
    if (indent is None and not compact) or indent not in {None, _ORJSON_INDENT}:
        return None
    option = 0
    if sort_keys:
        option |= orjson.OPT_SORT_KEYS
    if indent == _ORJSON_INDENT:
        option |= orjson.OPT_INDENT_2
    try:
        return orjson.dumps(data, option=option)
    except TypeError:
        return None


def json_dumps(
    data: Any,  # ruff: ignore[any-type]
    *,
    compact: bool = False,
    indent: int | None = None,
    sort_keys: bool = False,
) -> str:
    if (
        raw := _orjson_dumps_bytes(
            data, compact=compact, indent=indent, sort_keys=sort_keys
        )
    ) is not None:
        return raw.decode("utf-8")
    separators = JSON_COMPACT_SEPARATORS if compact else None
    return json.dumps(
        data,
        indent=indent,
        separators=separators,
        sort_keys=sort_keys,
    )


def json_dump(
    data: Any,  # ruff: ignore[any-type]
    out: IO,
    *,
    compact: bool = False,
    indent: int | None = None,
    sort_keys: bool = False,
) -> None:
    if (
        raw := _orjson_dumps_bytes(
            data, compact=compact, indent=indent, sort_keys=sort_keys
        )
    ) is not None:
        buf = getattr(out, "buffer", None)
        if buf is not None:
            out.flush()
            buf.write(raw)
            buf.write(b"\n")
            return
        out.write(raw.decode("utf-8"))
        out.write("\n")
        return
    separators = JSON_COMPACT_SEPARATORS if compact else None
    json.dump(
        data,
        out,
        indent=indent,
        separators=separators,
        sort_keys=sort_keys,
    )
    out.write("\n")


def parse_anymarkup_file(
    path: Path,
    checksum_field_name: str | None = None,
) -> tuple[dict, str | None]:
    match get_file_type(path):
        case FileType.YAML:
            content = path.read_bytes()
            res = load_yaml(content)
        case FileType.JSON:
            content = path.read_bytes()
            res = orjson.loads(content)
        case _:
            msg = f"markup parsing for extension {path.suffix} is not implemented"
            raise NotImplementedError(msg)
    checksum = get_checksum(content) if checksum_field_name else None
    return res, checksum
