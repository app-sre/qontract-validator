from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from validator.utils import _read_cgroup_cpu_limit, get_available_cpus

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("200000 100000\n", 2),
        ("150000 100000\n", 2),
        ("50000 100000\n", 1),
        ("max 100000\n", None),
        ("invalid\n", None),
    ],
)
def test_read_cgroup_v2_cpu_limit(
    tmp_path: Path,
    content: str,
    expected: int | None,
) -> None:
    cpu_max = tmp_path / "cpu.max"
    cpu_max.write_text(content, encoding="utf-8")
    missing = tmp_path / "missing"
    assert _read_cgroup_cpu_limit(cpu_max, missing, missing) == expected


@pytest.mark.parametrize(
    ("quota", "period", "expected"),
    [
        ("200000", "100000", 2),
        ("-1", "100000", None),
        ("50000", "100000", 1),
    ],
)
def test_read_cgroup_v1_cpu_limit(
    tmp_path: Path,
    quota: str,
    period: str,
    expected: int | None,
) -> None:
    missing = tmp_path / "missing"
    q_file = tmp_path / "cpu.cfs_quota_us"
    p_file = tmp_path / "cpu.cfs_period_us"
    q_file.write_text(quota, encoding="utf-8")
    p_file.write_text(period, encoding="utf-8")
    assert _read_cgroup_cpu_limit(missing, q_file, p_file) == expected


def test_get_available_cpus_caps_to_cgroup_limit() -> None:
    expected_cpus = 2
    with (
        patch("validator.utils._read_cgroup_cpu_limit", return_value=expected_cpus),
        patch(
            "validator.utils.os.sched_getaffinity",
            return_value=set(range(16)),
            create=True,
        ),
    ):
        assert get_available_cpus() == expected_cpus


def test_get_available_cpus_respects_smaller_affinity() -> None:
    with (
        patch("validator.utils._read_cgroup_cpu_limit", return_value=4),
        patch("validator.utils.os.sched_getaffinity", return_value={0}, create=True),
    ):
        assert get_available_cpus() == 1
