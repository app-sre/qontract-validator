import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from validator.benchmark import generate_synthetic_dataset
from validator.bundler import build_bundle
from validator.test.conftest import TEST_GIT_COMMIT, TEST_GIT_COMMIT_TIMESTAMP

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.skipif("fork" not in mp.get_all_start_methods(), reason="requires fork")
def test_parallel_bundle_matches_serial(tmp_path: Path) -> None:
    inputs = generate_synthetic_dataset(
        tmp_path, num_datafiles=1000, num_resources=1000
    )
    args = (*inputs, TEST_GIT_COMMIT, TEST_GIT_COMMIT_TIMESTAMP)
    workers = 5
    with patch(
        "validator.bundler.ProcessPoolExecutor", wraps=ProcessPoolExecutor
    ) as pool:
        serial = build_bundle(1, *args)
        pool.assert_not_called()
        parallel = build_bundle(workers, *args)
        expected_pools = 2  # datafiles and resources
        assert pool.call_count == expected_pools
        assert all(c.kwargs["max_workers"] == workers for c in pool.call_args_list)
        assert parallel == serial


def test_no_fork_uses_threads(tmp_path: Path) -> None:
    inputs = generate_synthetic_dataset(tmp_path, num_datafiles=1000, num_resources=1)
    args = (*inputs, TEST_GIT_COMMIT, TEST_GIT_COMMIT_TIMESTAMP)
    serial = build_bundle(1, *args)
    with (
        patch("validator.bundler.mp.get_all_start_methods", return_value=["spawn"]),
        patch("validator.bundler.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool,
    ):
        assert build_bundle(2, *args) == serial
        pool.assert_called_once_with(max_workers=2)
