import json
from dataclasses import asdict
from io import StringIO
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from validator.bundler import bundle_graphql, main
from validator.test.conftest import TEST_GIT_COMMIT, TEST_GIT_COMMIT_TIMESTAMP

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from validator.bundle import Bundle


def test_bundler_main(
    tmp_path: Path,
    file_factory: Callable[[str, str], str],
    bundle_fixture_factory: Callable[[str, str], Bundle],
) -> None:
    expected_bundle = bundle_fixture_factory("bundler", "bundle.expected.yml")

    schema_1 = file_factory("bundler", "schema-1.yml")
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir()
    (schema_dir / "schema-1.yml").write_text(schema_1)

    file_1_schema_1 = file_factory("bundler", "file-1-schema-1.yml")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "file-1-schema-1.yml").write_text(file_1_schema_1)

    resource_1 = file_factory("bundler", "resource-1.yml")
    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()
    (resource_dir / "resource-1.yml").write_text(resource_1)

    graphql_schema = file_factory("bundler", "graphql-schema.yml")
    graphql_file = tmp_path / "graphql-schemas" / "schema.yml"
    graphql_file.parent.mkdir()
    graphql_file.write_text(graphql_schema)

    mock_args = [
        "qontract-bundler",
        "--thread-pool-size",
        "5",
        str(schema_dir),
        str(graphql_file),
        str(data_dir),
        str(resource_dir),
        TEST_GIT_COMMIT,
        TEST_GIT_COMMIT_TIMESTAMP,
    ]

    captured_output = StringIO()
    with (
        patch("sys.argv", mock_args),
        patch("sys.stdout", captured_output),
    ):
        main()

    output = captured_output.getvalue()
    assert json.loads(output) == asdict(expected_bundle)


def test_bundle_graphql_sorts_confs_by_name(tmp_path: Path) -> None:
    graphql_schema_file = tmp_path / "schema.yml"
    graphql_schema_file.write_text("""
$schema: "/app-interface/graphql-schemas-1.yml"
confs:
- name: Zeta
- name: Alpha
- name: Mike
""")

    content = bundle_graphql(graphql_schema_file)

    assert [conf["name"] for conf in content["confs"]] == ["Alpha", "Mike", "Zeta"]


def test_bundler_main_validate_error(
    tmp_path: Path,
    file_factory: Callable[[str, str], str],
) -> None:
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir()
    (schema_dir / "schema-1.yml").write_text(file_factory("bundler", "schema-1.yml"))

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "file-1-schema-1.yml").write_text(
        file_factory("bundler", "file-1-schema-1.yml")
    )

    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()

    graphql_file = tmp_path / "graphql-schemas" / "schema.yml"
    graphql_file.parent.mkdir()
    graphql_file.write_text(file_factory("bundler", "graphql-schema.yml"))

    mock_args = [
        "qontract-bundler",
        "--validate",
        str(schema_dir),
        str(graphql_file),
        str(data_dir),
        str(resource_dir),
        TEST_GIT_COMMIT,
        TEST_GIT_COMMIT_TIMESTAMP,
    ]

    captured_out = StringIO()
    captured_err = StringIO()
    with (
        patch("sys.argv", mock_args),
        patch("sys.stdout", captured_out),
        patch("sys.stderr", captured_err),
        pytest.raises(SystemExit) as excinfo,
    ):
        main()

    assert excinfo.value.code == 1
    assert not captured_out.getvalue()
    errors = json.loads(captured_err.getvalue())
    assert len(errors) > 0


def test_bundler_main_validate_ok(
    tmp_path: Path,
    file_factory: Callable[[str, str], str],
) -> None:
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir()
    (schema_dir / "common-1.json").write_text(
        file_factory("validator", "common-1.json")
    )
    (schema_dir / "metaschema-1.json").write_text(
        file_factory("validator", "metaschema-1.json")
    )
    (schema_dir / "app-interface").mkdir()
    (schema_dir / "app-interface" / "graphql-schemas-1.yml").write_text(
        file_factory("validator", "graphql-schemas-1.yml")
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    resource_dir = tmp_path / "resources"
    resource_dir.mkdir()

    graphql_file = tmp_path / "graphql-schemas" / "schema.yml"
    graphql_file.parent.mkdir()
    graphql_file.write_text(
        '$schema: "/app-interface/graphql-schemas-1.yml"\nconfs: []\n'
    )

    mock_args = [
        "qontract-bundler",
        "--validate",
        str(schema_dir),
        str(graphql_file),
        str(data_dir),
        str(resource_dir),
        TEST_GIT_COMMIT,
        TEST_GIT_COMMIT_TIMESTAMP,
    ]

    captured_out = StringIO()
    captured_err = StringIO()
    with (
        patch("sys.argv", mock_args),
        patch("sys.stdout", captured_out),
        patch("sys.stderr", captured_err),
    ):
        main()

    assert not captured_err.getvalue()
    bundle = json.loads(captured_out.getvalue())
    assert bundle["git_commit"] == TEST_GIT_COMMIT
