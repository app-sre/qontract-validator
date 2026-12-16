from typing import TYPE_CHECKING

import pytest

from validator.postprocess import ContextUniqueNode, postprocess_bundle
from validator.utils import get_checksum

if TYPE_CHECKING:
    from collections.abc import Callable

    from validator.bundle import Bundle


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "unique_ok.yml",
            "unique_ok.expected.yml",
        ),
        (
            "context_unique_ok.yml",
            "context_unique_ok.expected.yml",
        ),
        (
            "context_unique_ref_array_duplicate.yml",
            "context_unique_ref_array_duplicate.expected.yml",
        ),
        (
            "unique_ref_array_duplicate.yml",
            "unique_ref_array_duplicate.expected.yml",
        ),
        (
            "context_unique_crossref_array_duplicate.yml",
            "context_unique_crossref_array_duplicate.expected.yml",
        ),
        (
            "context_unique_crossref_field.yml",
            "context_unique_crossref_field.expected.yml",
        ),
        (
            "context_unique_one_of_array_without_field_map.yml",
            "context_unique_one_of_array_without_field_map.expected.yml",
        ),
        (
            "unique_crossref_array_duplicate.yml",
            "unique_crossref_array_duplicate.expected.yml",
        ),
        (
            "unique_not_in_array.yml",
            "unique_not_in_array.yml",
        ),
        (
            "unique_ref_duplicate.yml",
            "unique_ref_duplicate.yml",
        ),
        (
            "unique_ref_array_duplicate_multiple_files.yml",
            "unique_ref_array_duplicate_multiple_files.expected.yml",
        ),
        (
            "unique_crossref_not_in_array.yml",
            "unique_crossref_not_in_array.yml",
        ),
        (
            "unique_crossref_array_duplicate_multiple_files.yml",
            "unique_crossref_array_duplicate_multiple_files.expected.yml",
        ),
    ],
)
def test_unique(
    bundle_fixture_factory: Callable[[str, str], Bundle],
    fixture: str,
    expected: str,
) -> None:
    bundle = bundle_fixture_factory("unique", fixture)
    expected_bundle = bundle_fixture_factory("unique", expected)

    postprocess_bundle(bundle)

    assert bundle == expected_bundle


def test_non_ascii_identifier() -> None:
    node = ContextUniqueNode({}, None, {"name": "café"}, {"name"}, "/a", "items.[0]")
    assert node.identifier == get_checksum(rb'{"name":"caf\u00e9"}')
