from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from validator.bundle import Backref, Bundle, GraphqlType
from validator.traverse import LeafView, walk_data
from validator.utils import get_checksum, json_dumps

CHECKSUM_FIELD_SCHEMA = {
    "type": "string",
    "description": "sha256sum of the datafile",
}
IDENTIFIER_FIELD_NAME = "__identifier"
IDENTIFIER_SCHEMA = {
    IDENTIFIER_FIELD_NAME: {
        "type": "string",
    }
}


@dataclass(frozen=True)
class ContextUniqueNode:
    schema: dict[str, Any]
    schema_one_of_root: Any
    data: dict[str, Any]
    props: set[str]
    path: str
    jsonpath: str

    @property
    def identifier(self) -> str | None:
        data = {k: v for k, v in self.data.items() if k in self.props}
        if not data:
            return None
        json_string = json_dumps(data, compact=True, sort_keys=True)
        return get_checksum(json_string.encode("utf-8"))


def _add_context_unique(
    context_unique_nodes: dict[tuple[str, str], ContextUniqueNode],
    schema: Any,  # ruff: ignore[any-type]
    one_of_root: Any,  # ruff: ignore[any-type]
    data: dict[str, Any],
    props: set[str],
    path: str,
    jsonpath: str,
) -> None:
    key = (path, jsonpath)
    existing = context_unique_nodes.get(key)
    if existing is not None:
        existing.props.update(props)
    else:
        context_unique_nodes[key] = ContextUniqueNode(
            schema=schema,
            schema_one_of_root=one_of_root,
            data=data,
            props=props,
            path=path,
            jsonpath=jsonpath,
        )


def _walk_postprocess(
    bundle: Bundle,
) -> tuple[
    dict[str, list[Backref]],
    dict[tuple[str, str], ContextUniqueNode],
    set[str],
]:
    """Collect resource backrefs, local context-unique nodes, and array crossref targets in one pass."""
    backrefs: defaultdict[str, list[Backref]] = defaultdict(list)
    context_unique_nodes: dict[tuple[str, str], ContextUniqueNode] = {}
    crossref_targets: set[str] = set()

    def _on_leaf(leaf: LeafView) -> None:
        if leaf.is_resource_ref() and leaf.value and leaf.datafile_schema:
            tail = leaf.key if leaf.key is not None else f"[{leaf.list_index}]"
            jp = ".".join((*leaf.path_parts, tail)) if leaf.path_parts else tail
            backrefs[leaf.value].append(
                Backref(
                    path=leaf.datafile_path,
                    datafileSchema=leaf.datafile_schema,
                    jsonpath=jp,
                )
            )
        if leaf.key is None:
            return
        if leaf.list_index >= 0:
            # Direct field of an array item: either a whole-object crossref ($ref)
            # or a context-unique scalar field on the item itself.
            if leaf.key == "$ref":
                if leaf.value and type(leaf.value) is str:
                    crossref_targets.add(leaf.value)
            elif (
                leaf.parent_dict is not None
                and leaf.gql_field is not None
                and GraphqlType.is_context_unique_field(leaf.gql_field)
            ):
                _add_context_unique(
                    context_unique_nodes,
                    leaf.parent_schema,
                    leaf.parent_one_of_root,
                    leaf.parent_dict,
                    {leaf.key},
                    leaf.datafile_path,
                    ".".join(leaf.path_parts),
                )
        elif (
            # Field inside an array item whose value is itself a {"$ref": ...} object.
            leaf.gp_dict is not None
            and leaf.key == "$ref"
            and leaf.gql_field is not None
            and GraphqlType.is_context_unique_field(leaf.gql_field)
        ):
            _add_context_unique(
                context_unique_nodes,
                leaf.gp_schema,
                leaf.gp_one_of_root,
                leaf.gp_dict,
                {leaf.parent_key},
                leaf.datafile_path,
                ".".join(leaf.path_parts[:-1]),
            )

    walk_data(bundle.data, bundle.schemas, bundle.graphql_lookup, _on_leaf)
    return dict(backrefs), context_unique_nodes, crossref_targets


def _collect_crossref_unique_nodes(
    bundle: Bundle,
    crossref_targets: set[str],
    context_unique_nodes: dict[tuple[str, str], ContextUniqueNode],
) -> None:
    type_by_schema = bundle.graphql_lookup.type_by_schema
    for ref_path in crossref_targets:
        if (
            (ref_data := bundle.data.get(ref_path))
            and (ref_sp := ref_data.get("$schema"))
            and (ref_gt := type_by_schema.get(ref_sp))
            and (ref_schema := bundle.schemas.get(ref_sp))
            and (ref_props := ref_gt.context_unique_fields)
        ):
            _add_context_unique(
                context_unique_nodes,
                ref_schema,
                None,
                ref_data,
                set(ref_props),
                ref_path,
                "",
            )


def postprocess_bundle(
    bundle: Bundle,
    checksum_field_name: str | None = None,
) -> None:
    if checksum_field_name:
        patch_schema_checksum_field(bundle, checksum_field_name)

    backrefs, context_unique_nodes, crossref_targets = _walk_postprocess(bundle)
    for resource_path, resource in bundle.resources.items():
        resource["backrefs"] = backrefs.get(resource_path, [])

    _collect_crossref_unique_nodes(bundle, crossref_targets, context_unique_nodes)

    for context_unique_node in context_unique_nodes.values():
        patch_context_unique_schema_and_data(context_unique_node)


def patch_context_unique_schema_and_data(
    context_unique_node: ContextUniqueNode,
) -> None:
    """
    Patch the schema and data of a context unique node to include an identifier field.

    When schema has properties, `__identifier` schema is added to properties.
    When schema_one_of_root exists, `__identifier` schema is added to the oneOf root level properties.
    When schema has oneOf, which means we don't know which schema is matched,
    `__identifier` schema is added to each oneOf schema's `properties`.
    """
    identifier = context_unique_node.identifier
    if identifier is None:
        return

    if (properties := context_unique_node.schema.get("properties")) and isinstance(
        properties, dict
    ):
        properties.update(IDENTIFIER_SCHEMA)

    if (
        (one_of_root := context_unique_node.schema_one_of_root)
        and isinstance(one_of_root, dict)
        and (properties := one_of_root.get("properties"))
        and isinstance(properties, dict)
    ):
        properties.update(IDENTIFIER_SCHEMA)

    if "oneOf" in context_unique_node.schema:
        for one in context_unique_node.schema["oneOf"] or []:
            if (
                isinstance(one, dict)
                and (properties := one.get("properties"))
                and isinstance(properties, dict)
            ):
                properties.update(IDENTIFIER_SCHEMA)

    context_unique_node.data[IDENTIFIER_FIELD_NAME] = identifier


def patch_schema_checksum_field(
    bundle: Bundle,
    checksum_field_name: str,
) -> None:
    for s in bundle.schemas.values():
        if s["$schema"] == "/metaschema-1.json":
            s["properties"][checksum_field_name] = CHECKSUM_FIELD_SCHEMA
