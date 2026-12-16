from typing import TYPE_CHECKING, Any

import pytest

from validator.bundle import RESOURCE_REF
from validator.jsonpath import (
    build_jsonpath,
    parse_jsonpath,
)
from validator.postprocess import postprocess_bundle
from validator.traverse import Node, traverse_data

if TYPE_CHECKING:
    from collections.abc import Callable

    from validator.bundle import Bundle


def parse_node(node: dict[str, Any], bundle: Bundle) -> Node:
    parent = (
        parse_node(parent_node, bundle) if (parent_node := node.get("parent")) else None
    )
    return Node(
        bundle=bundle,
        data=node.get("data"),
        file_schema_path=node.get("file_schema_path"),
        graphql_field_name=node.get("graphql_field_name"),
        graphql_type_name=node.get("graphql_type_name"),
        jsonpaths=parse_jsonpath(node.get("jsonpath", "")),
        path=node["path"],
        schema=node.get("schema"),
        schema_one_of_root=node.get("schema_one_of_root"),
        schema_path=node.get("schema_path"),
        parent=parent,
    )


@pytest.fixture
def bundle_and_expected_nodes_factory(
    fixture_factory: Callable[[str, str], Any],
    bundle_factory: Callable[[dict[str, Any]], Bundle],
) -> Callable[[str], tuple[Bundle, list[Node]]]:
    def _bundle_and_expected_nodes_factory(fixture: str) -> tuple[Bundle, list[Node]]:
        fxt = fixture_factory("traverse_data", fixture)
        bundle = bundle_factory(fxt)
        expected_nodes = [
            parse_node(node, bundle) for node in fxt.get("expected_nodes", [])
        ]
        return bundle, expected_nodes

    return _bundle_and_expected_nodes_factory


def node_key(node: Node) -> str:
    return f"{node.path}#{build_jsonpath(node.jsonpaths)}"


@pytest.mark.parametrize(
    "fixture",
    [
        "array_field.yml",
        "crossref_field.yml",
        "crossref_interface_schema_field.yml",
        "embedded_schema_ref_field.yml",
        "one_of_crossref_schema_field.yml",
        "one_of_interface_field_map_field.yml",
        "one_of_ref_array_field_map_field.yml",
        "one_of_ref_field_map_field.yml",
        "simple_field.yml",
        "simple_object_field.yml",
        "simple_ref_field.yml",
        "missing_graphql_type_field.yml",
    ],
)
def test_traverse_data(
    bundle_and_expected_nodes_factory: Callable[[str], tuple[Bundle, list[Node]]],
    fixture: str,
) -> None:
    bundle, expected_nodes = bundle_and_expected_nodes_factory(fixture)

    nodes = traverse_data(bundle)

    assert sorted(nodes, key=node_key) == sorted(expected_nodes, key=node_key)


@pytest.mark.parametrize("array", [False, True])
def test_single_ref_selects_interface_branch(
    bundle_factory: Callable[[dict[str, Any]], Bundle], *, array: bool
) -> None:
    ref = {"$ref": "/target"}
    branch = {"properties": {"$ref": {"enum": ["/target"], "$ref": RESOURCE_REF}}}
    choice = {"oneOf": [branch, {"properties": {"$ref": {"enum": ["/other"]}}}]}
    bundle = bundle_factory({
        "schemas": {
            "/s": {"properties": {"link": {"items": choice} if array else choice}}
        },
        "graphql": [
            {
                "name": "Root",
                "datafile": "/s",
                "fields": [{"name": "link", "type": "Link"}],
            },
            {
                "name": "Link",
                "isInterface": True,
                "interfaceResolve": {
                    "strategy": "fieldMap",
                    "field": "$ref",
                    "fieldMap": {"/target": "Target"},
                },
            },
            {"name": "Target", "interface": "Link"},
        ],
        "data": {"/file": {"$schema": "/s", "link": [ref] if array else ref}},
        "resources": {"/target": {"backrefs": []}},
    })
    postprocess_bundle(bundle)
    assert bundle.resources["/target"]["backrefs"] == [
        {
            "path": "/file",
            "datafileSchema": "/s",
            "jsonpath": "link.[0].$ref" if array else "link.$ref",
        }
    ]
