import multiprocessing as mp
from multiprocessing.pool import Pool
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
    serial = build_bundle(1, *args)
    with (
        patch("validator.bundler.get_available_cpus", return_value=2),
        patch("multiprocessing.pool.Pool", wraps=Pool) as pool,
    ):
        parallel = build_bundle(2, *args)
        expected_pools = 2  # datafiles and resources
        assert pool.call_count == expected_pools
        assert parallel == serial
