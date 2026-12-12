import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, Self

from validator.bundle import (
    RESOURCE_REF,
    Bundle,
    GraphqlField,
    GraphqlLookup,
    GraphqlType,
)
from validator.jsonpath import JSONPath, JSONPathField, JSONPathIndex

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class _PlainSchemaEntry(NamedTuple):
    ref_path: str | None
    schema: Any


class _InlineRefOneOfEntry(NamedTuple):
    base_path: str | None
    ref_schema: Any
    inline_path: str | None
    inline_schema: Any


class _EnumOneOfEntry(NamedTuple):
    base_path: str | None
    base_schema: dict[str, Any]
    branches: list[tuple[str | None, Any]]
    enum_maps: dict[str, dict[Any, tuple[str | None, Any]]]


_SchemaEntry = _PlainSchemaEntry | _InlineRefOneOfEntry | _EnumOneOfEntry


class SchemaCache:
    """
    Caches resolved $ref and oneOf lookups keyed by schema dict identity.

    Schemas in a Bundle are immutable during traversal, so caching per id(schema)
    avoids repeating $ref and enum-branch lookups across hundreds of thousands of nodes.
    """

    def __init__(self, schemas: dict[str, dict[str, Any]]) -> None:
        self._schemas = schemas
        self._entries: dict[int, _SchemaEntry] = {}

    def _resolve_ref(self, schema: Any) -> tuple[str | None, Any]:  # ruff: ignore[any-type]
        if (
            schema
            and type(schema) is dict
            and "$schemaRef" not in schema
            and (ref := schema.get("$ref"))
            and (new_schema := self._schemas.get(ref))
        ):
            return ref, new_schema
        return None, schema

    def _build_entry(self, raw_schema: dict[str, Any]) -> _SchemaEntry:
        ref_path, base_schema = self._resolve_ref(raw_schema)
        if (
            base_schema
            and type(base_schema) is dict
            and "$schemaRef" not in base_schema
            and (one_of := base_schema.get("oneOf"))
        ):
            if _is_inline_and_referenced(one_of):
                ref_branch = next(s for s in one_of if "$schemaRef" in s)
                inline_branch = next(s for s in one_of if "$schemaRef" not in s)
                inline_path, inline_schema = self._resolve_ref(inline_branch)
                return _InlineRefOneOfEntry(
                    base_path=ref_path,
                    ref_schema=ref_branch,
                    inline_path=inline_path,
                    inline_schema=inline_schema,
                )
            branches = [self._resolve_ref(s) for s in one_of]
            return _EnumOneOfEntry(
                base_path=ref_path,
                base_schema=base_schema,
                branches=branches,
                enum_maps={},
            )
        return _PlainSchemaEntry(ref_path=ref_path, schema=base_schema)

    @staticmethod
    def _build_enum_map(
        entry: _EnumOneOfEntry,
        field: str,
    ) -> dict[Any, tuple[str | None, Any]]:
        enum_map: dict[Any, tuple[str | None, Any]] = {}
        for b_path, b_schema in entry.branches:
            if not b_schema or type(b_schema) is not dict:
                continue
            props = b_schema.get("properties")
            if props and (f_schema := props.get(field)):
                for val in f_schema.get("enum", ()):
                    with contextlib.suppress(TypeError):
                        enum_map.setdefault(val, (b_path, b_schema))
        return enum_map

    def _resolve_enum_one_of(
        self,
        entry: _EnumOneOfEntry,
        schema_path: str | None,
        data: Any,  # ruff: ignore[any-type]
        graphql_type: GraphqlType | None,
    ) -> tuple[str | None, Any, Any]:
        eff_path = entry.base_path if entry.base_path is not None else schema_path
        if (
            not eff_path
            or graphql_type is None
            or (field := graphql_type.field_map_field) is None
            or type(data) is not dict
            or not (field_value := data.get(field))
        ):
            return eff_path, entry.base_schema, None

        enum_map = entry.enum_maps.get(field)
        if enum_map is None:
            enum_map = self._build_enum_map(entry, field)
            entry.enum_maps[field] = enum_map
        try:
            match = enum_map.get(field_value)
        except TypeError:
            match = None
        if match is not None:
            b_path, b_schema = match
            return (
                b_path if b_path is not None else eff_path,
                b_schema,
                entry.base_schema,
            )
        return eff_path, None, None

    def resolve(
        self,
        schema_path: str | None,
        raw_schema: Any,  # ruff: ignore[any-type]
        data: Any,  # ruff: ignore[any-type]
        graphql_type: GraphqlType | None,
    ) -> tuple[str | None, Any, Any]:
        if not raw_schema or type(raw_schema) is not dict:
            return schema_path, raw_schema, None

        sid = id(raw_schema)
        entry = self._entries.get(sid)
        if entry is None:
            entry = self._build_entry(raw_schema)
            self._entries[sid] = entry

        if isinstance(entry, _PlainSchemaEntry):
            return (
                entry.ref_path if entry.ref_path is not None else schema_path,
                entry.schema,
                None,
            )

        if isinstance(entry, _InlineRefOneOfEntry):
            eff_path = entry.base_path if entry.base_path is not None else schema_path
            if not eff_path:
                return eff_path, raw_schema, None
            if type(data) is dict and "$ref" in data:
                return eff_path, entry.ref_schema, None
            return (
                entry.inline_path if entry.inline_path is not None else eff_path,
                entry.inline_schema,
                None,
            )

        return self._resolve_enum_one_of(entry, schema_path, data, graphql_type)


class LeafView:
    """
    Reusable mutable view passed to walk_data callbacks.

    Mutated in place on each leaf to avoid allocating ~500k frozen Node dataclasses
    and copying jsonpaths lists across large bundles like app-interface.
    """

    __slots__ = (
        "datafile_path",
        "datafile_schema",
        "gp_dict",
        "gp_one_of_root",
        "gp_schema",
        "gql_field",
        "gql_type",
        "key",
        "list_index",
        "parent_dict",
        "parent_key",
        "parent_one_of_root",
        "parent_schema",
        "path_parts",
        "schema",
        "schema_path",
        "value",
    )

    def __init__(self) -> None:
        self.datafile_path: str = ""
        self.datafile_schema: str | None = None
        self.key: str | None = None
        self.value: Any = None
        self.schema: Any = None
        self.schema_path: str | None = None
        self.gql_type: GraphqlType | None = None
        self.gql_field: GraphqlField | None = None
        self.path_parts: list[str] = []
        self.list_index: int = -1
        self.parent_dict: dict[str, Any] | None = None
        self.parent_schema: Any = None
        self.parent_one_of_root: Any = None
        self.gp_dict: dict[str, Any] | None = None
        self.gp_schema: Any = None
        self.gp_one_of_root: Any = None
        self.parent_key: str = ""

    def is_resource_ref(self) -> bool:
        return type(self.schema) is dict and self.schema.get("$ref") == RESOURCE_REF


def _resolve_interface_type(
    graphql_types: dict[str, GraphqlType],
    gql_type: GraphqlType | None,
    data: Any,  # ruff: ignore[any-type]
) -> GraphqlType | None:
    if gql_type is None or type(data) is not dict:
        return None
    field_name = gql_type.field_map_field
    if field_name is None:
        return None
    field_value = data.get(field_name)
    fmap = gql_type.field_map
    if field_value and fmap is not None:
        resolved_name = fmap.get(field_value)
        if resolved_name is not None:
            return graphql_types.get(resolved_name)
    return None


def _next_graphql_for_key(
    eff_gql_type: GraphqlType | None,
    gql_type: GraphqlType | None,
    gql_field: GraphqlField | None,
    key: str,
) -> tuple[GraphqlType | None, GraphqlField | None]:
    if eff_gql_type is None:
        return None, None
    if key == "$ref":
        return gql_type, gql_field
    nf = eff_gql_type.fields.get(key)
    if gql_field is None:
        return (eff_gql_type, nf) if nf is not None else (None, None)
    return eff_gql_type, nf


class _DataWalker:
    def __init__(
        self,
        schemas: dict[str, dict[str, Any]],
        gql_lookup: GraphqlLookup,
        on_leaf: Callable[[LeafView], None],
    ) -> None:
        self.schemas = schemas
        self.graphql_types = gql_lookup.graphql_types
        self.type_by_schema = gql_lookup.type_by_schema
        self.schema_cache = SchemaCache(schemas)
        self.on_leaf = on_leaf
        self.leaf = LeafView()
        self.path_parts = self.leaf.path_parts

    def _descend_dict_child(
        self,
        data: dict[str, Any],
        key: str,
        value: dict[str, Any],
        schema: Any,  # ruff: ignore[any-type]
        schema_path: str | None,
        one_of_root: Any,  # ruff: ignore[any-type]
        raw_cs: Any,  # ruff: ignore[any-type]
        n_gt: GraphqlType | None,
        n_gf: GraphqlField | None,
        list_index: int,
    ) -> None:
        # Short-circuit 1-key {"$ref": str} crossrefs without recursing into walk_dict.
        if (
            len(value) == 1
            and "$ref" in value
            and type(ref_val := value["$ref"]) is str
        ):
            c_sp, c_s, _ = self.schema_cache.resolve(schema_path, raw_cs, value, None)
            leaf = self.leaf
            leaf.key = "$ref"
            leaf.value = ref_val
            leaf.schema = c_s
            leaf.schema_path = c_sp
            leaf.gql_type = n_gt
            leaf.gql_field = n_gf
            leaf.list_index = -1
            leaf.parent_dict = value
            leaf.parent_schema = c_s
            leaf.parent_one_of_root = None
            leaf.gp_dict = data if list_index >= 0 else None
            leaf.gp_schema = schema if list_index >= 0 else None
            leaf.gp_one_of_root = one_of_root if list_index >= 0 else None
            leaf.parent_key = key
            self.path_parts.append(key)
            self.on_leaf(leaf)
            self.path_parts.pop()
            return

        gft = self.graphql_types.get(n_gf["type"]) if n_gf is not None else None
        c_sp, c_s, c_oor = self.schema_cache.resolve(schema_path, raw_cs, value, gft)
        if gft is not None and gft.is_interface:
            resolved_gt = _resolve_interface_type(self.graphql_types, gft, value)
            if resolved_gt is not None:
                n_gt = resolved_gt
                n_gf = None
        self.path_parts.append(key)
        self.walk_dict(
            value,
            c_s,
            c_sp,
            c_oor,
            n_gt,
            n_gf,
            -1,
            data if list_index >= 0 else None,
            schema if list_index >= 0 else None,
            one_of_root if list_index >= 0 else None,
            key,
        )
        self.path_parts.pop()

    def walk_dict(
        self,
        data: dict[str, Any],
        schema: Any,  # ruff: ignore[any-type]
        schema_path: str | None,
        one_of_root: Any,  # ruff: ignore[any-type]
        gql_type: GraphqlType | None,
        gql_field: GraphqlField | None,
        list_index: int,
        gp_dict: dict[str, Any] | None = None,
        gp_schema: Any = None,  # ruff: ignore[any-type]
        gp_one_of_root: Any = None,  # ruff: ignore[any-type]
        parent_key: str = "",
    ) -> None:
        is_dict_schema = type(schema) is dict
        is_crossref_schema = is_dict_schema and "$schemaRef" in schema
        props = (
            None
            if is_crossref_schema
            else (schema.get("properties") if is_dict_schema else None)
        )
        eff_gql_type = (
            gql_type
            if gql_field is None
            else (
                self.graphql_types.get(gql_field["type"])
                if gql_type is not None
                else None
            )
        )
        leaf = self.leaf
        on_leaf = self.on_leaf

        for key, value in data.items():
            if key == "$schema":
                continue
            n_gt, n_gf = _next_graphql_for_key(eff_gql_type, gql_type, gql_field, key)
            raw_cs = (
                schema if is_crossref_schema else (props.get(key) if props else None)
            )
            vtype = type(value)
            if vtype is dict:
                self._descend_dict_child(
                    data,
                    key,
                    value,
                    schema,
                    schema_path,
                    one_of_root,
                    raw_cs,
                    n_gt,
                    n_gf,
                    list_index,
                )
            elif vtype is list:
                gft = self.graphql_types.get(n_gf["type"]) if n_gf is not None else None
                c_sp, c_s, _ = self.schema_cache.resolve(
                    schema_path, raw_cs, value, gft
                )
                self.path_parts.append(key)
                self.walk_list(value, c_s, c_sp, n_gt, n_gf)
                self.path_parts.pop()
            else:
                if (
                    raw_cs is not None
                    and type(raw_cs) is dict
                    and ("$ref" in raw_cs or "oneOf" in raw_cs)
                ):
                    c_sp, c_s, _ = self.schema_cache.resolve(
                        schema_path, raw_cs, value, None
                    )
                else:
                    c_sp = schema_path
                    c_s = raw_cs
                leaf.key = key
                leaf.value = value
                leaf.schema = c_s
                leaf.schema_path = c_sp
                leaf.gql_type = n_gt
                leaf.gql_field = n_gf
                leaf.list_index = list_index
                leaf.parent_dict = data
                leaf.parent_schema = schema
                leaf.parent_one_of_root = one_of_root
                leaf.gp_dict = gp_dict
                leaf.gp_schema = gp_schema
                leaf.gp_one_of_root = gp_one_of_root
                leaf.parent_key = parent_key
                on_leaf(leaf)

    def _emit_list_scalar(
        self,
        index: int,
        value: Any,  # ruff: ignore[any-type]
        raw_item_schema: Any,  # ruff: ignore[any-type]
        schema_path: str | None,
        gql_type: GraphqlType | None,
        gql_field: GraphqlField | None,
    ) -> None:
        c_sp, c_s, _ = (
            self.schema_cache.resolve(schema_path, raw_item_schema, value, None)
            if raw_item_schema is not None
            else (schema_path, None, None)
        )
        leaf = self.leaf
        leaf.key = None
        leaf.value = value
        leaf.schema = c_s
        leaf.schema_path = c_sp
        leaf.gql_type = gql_type
        leaf.gql_field = gql_field
        leaf.list_index = index
        leaf.parent_dict = None
        leaf.parent_schema = None
        leaf.parent_one_of_root = None
        leaf.gp_dict = None
        leaf.gp_schema = None
        leaf.gp_one_of_root = None
        leaf.parent_key = ""
        self.on_leaf(leaf)

    def walk_list(
        self,
        items_data: list[Any],
        schema: Any,  # ruff: ignore[any-type]
        schema_path: str | None,
        gql_type: GraphqlType | None,
        gql_field: GraphqlField | None,
    ) -> None:
        raw_item_schema = schema.get("items") if schema else None
        gft = (
            self.graphql_types.get(gql_field["type"]) if gql_field is not None else None
        )
        gft_is_iface = gft is not None and gft.is_interface
        leaf = self.leaf
        on_leaf = self.on_leaf

        for index, value in enumerate(items_data):
            vtype = type(value)
            if vtype is dict:
                # Short-circuit 1-key {"$ref": str} array items without formatting "[index]".
                if (
                    len(value) == 1
                    and "$ref" in value
                    and type(ref_val := value["$ref"]) is str
                ):
                    c_sp, c_s, _ = self.schema_cache.resolve(
                        schema_path, raw_item_schema, value, None
                    )
                    leaf.key = "$ref"
                    leaf.value = ref_val
                    leaf.schema = c_s
                    leaf.schema_path = c_sp
                    leaf.gql_type = gql_type
                    leaf.gql_field = gql_field
                    leaf.list_index = index
                    leaf.parent_dict = value
                    leaf.parent_schema = c_s
                    leaf.parent_one_of_root = None
                    leaf.gp_dict = None
                    leaf.gp_schema = None
                    leaf.gp_one_of_root = None
                    leaf.parent_key = ""
                    self.path_parts.append("")
                    on_leaf(leaf)
                    self.path_parts.pop()
                    continue
                c_sp, c_s, c_oor = self.schema_cache.resolve(
                    schema_path, raw_item_schema, value, gft
                )
                i_gt = gql_type
                i_gf = gql_field
                if gft_is_iface:
                    resolved_gt = _resolve_interface_type(
                        self.graphql_types, gft, value
                    )
                    if resolved_gt is not None:
                        i_gt = resolved_gt
                        i_gf = None
                self.path_parts.append(f"[{index}]")
                self.walk_dict(value, c_s, c_sp, c_oor, i_gt, i_gf, index)
                self.path_parts.pop()
            elif vtype is list:
                c_sp, c_s, _ = self.schema_cache.resolve(
                    schema_path, raw_item_schema, value, gft
                )
                self.path_parts.append(f"[{index}]")
                self.walk_list(value, c_s, c_sp, gql_type, gql_field)
                self.path_parts.pop()
            else:
                self._emit_list_scalar(
                    index, value, raw_item_schema, schema_path, gql_type, gql_field
                )


def walk_data(
    data_items: dict[str, dict[str, Any]] | list[tuple[str, dict[str, Any]]],
    schemas: dict[str, dict[str, Any]],
    gql_lookup: GraphqlLookup,
    on_leaf: Callable[[LeafView], None],
) -> None:
    """Fast zero-allocation traversal of datafiles invoking on_leaf for each leaf."""
    walker = _DataWalker(schemas, gql_lookup, on_leaf)
    items = data_items.items() if isinstance(data_items, dict) else data_items
    for datafile_path, datafile in items:
        datafile_schema = datafile.get("$schema")
        walker.leaf.datafile_path = datafile_path
        walker.leaf.datafile_schema = datafile_schema
        if datafile_schema is None:
            r_sp: str | None = None
            r_s: Any = None
            r_oor: Any = None
            r_gt: GraphqlType | None = None
        else:
            raw_s = schemas.get(datafile_schema, {})
            r_gt = walker.type_by_schema.get(datafile_schema)
            r_sp, r_s, r_oor = walker.schema_cache.resolve(
                datafile_schema, raw_s, datafile, r_gt
            )
            if r_gt is not None and r_gt.is_interface:
                resolved_gt = _resolve_interface_type(
                    walker.graphql_types, r_gt, datafile
                )
                if resolved_gt is not None:
                    r_gt = resolved_gt
        walker.walk_dict(datafile, r_s, r_sp, r_oor, r_gt, None, -1)


@dataclass(frozen=True)
class Node:
    bundle: Bundle
    data: Any
    file_schema_path: str | None
    graphql_field_name: str | None
    graphql_type_name: str | None
    jsonpaths: list[JSONPath]
    path: str
    schema: Any
    schema_one_of_root: Any
    schema_path: str | None
    parent: Self | None

    @property
    def graphql_type(self) -> GraphqlType | None:
        if self.graphql_type_name:
            return self.bundle.graphql_lookup.get_by_type_name(self.graphql_type_name)
        return None

    @property
    def graphql_field(self) -> GraphqlField | None:
        if self.graphql_field_name is None:
            return None
        if graphql_type := self.graphql_type:
            return graphql_type.get_field(self.graphql_field_name)
        return None

    def is_resource_ref(self) -> bool:
        return (
            self.schema is not None
            and isinstance(self.schema, dict)
            and self.schema.get("$ref") == RESOURCE_REF
        )

    def resolve_ref(self) -> dict[str, Any] | None:
        if self.data and isinstance(self.data, str):
            return self.bundle.data.get(self.data)
        return None


def _make_node(
    bundle: Bundle,
    schema_cache: SchemaCache,
    graphql_types: dict[str, GraphqlType],
    parent: Node,
    raw_schema: Any,  # ruff: ignore[any-type]
    data: Any,  # ruff: ignore[any-type]
    jsonpaths: list[JSONPath],
    gql_type: GraphqlType | None,
    gql_field: GraphqlField | None,
) -> Node:
    gft = graphql_types.get(gql_field["type"]) if gql_field is not None else None
    sp, s, oor = schema_cache.resolve(parent.schema_path, raw_schema, data, gft)
    if gft is not None and gft.is_interface:
        resolved_gt = _resolve_interface_type(graphql_types, gft, data)
        if resolved_gt is not None:
            return Node(
                bundle=bundle,
                data=data,
                file_schema_path=parent.file_schema_path,
                graphql_field_name=None,
                graphql_type_name=resolved_gt.name,
                jsonpaths=jsonpaths,
                path=parent.path,
                schema=s,
                schema_one_of_root=oor,
                schema_path=sp,
                parent=parent,
            )
    return Node(
        bundle=bundle,
        data=data,
        file_schema_path=parent.file_schema_path,
        graphql_field_name=gql_field.get("name") if gql_field else None,
        graphql_type_name=gql_type.name if gql_type else None,
        jsonpaths=jsonpaths,
        path=parent.path,
        schema=s,
        schema_one_of_root=oor,
        schema_path=sp,
        parent=parent,
    )


def _traverse_node(
    bundle: Bundle,
    schema_cache: SchemaCache,
    graphql_types: dict[str, GraphqlType],
    node: Node,
) -> Iterator[Node]:
    if isinstance(node.data, dict):
        gql_type = node.graphql_type
        gql_field = node.graphql_field
        eff_gql_type = (
            gql_type
            if gql_field is None
            else (
                graphql_types.get(gql_field["type"]) if gql_type is not None else None
            )
        )
        is_crossref = isinstance(node.schema, dict) and "$schemaRef" in node.schema
        props = (
            None
            if is_crossref
            else (
                node.schema.get("properties") if isinstance(node.schema, dict) else None
            )
        )
        for key, value in node.data.items():
            if key == "$schema":
                continue
            n_gt, n_gf = _next_graphql_for_key(eff_gql_type, gql_type, gql_field, key)
            raw_s = node.schema if is_crossref else (props.get(key) if props else None)
            child = _make_node(
                bundle,
                schema_cache,
                graphql_types,
                node,
                raw_s,
                value,
                [*node.jsonpaths, JSONPathField(key)],
                n_gt,
                n_gf,
            )
            yield from _traverse_node(bundle, schema_cache, graphql_types, child)
    elif isinstance(node.data, list):
        item_schema = node.schema.get("items") if node.schema else None
        for index, value in enumerate(node.data):
            child = _make_node(
                bundle,
                schema_cache,
                graphql_types,
                node,
                item_schema,
                value,
                [*node.jsonpaths, JSONPathIndex(index)],
                node.graphql_type,
                node.graphql_field,
            )
            yield from _traverse_node(bundle, schema_cache, graphql_types, child)
    else:
        yield node


def traverse_data(bundle: Bundle) -> Iterator[Node]:
    """
    Traverse the data files in the bundle and yield nodes representing each data item.

    Each node contains information about the data, its schema, GraphQL type, and JSON paths.
    """
    schema_cache = SchemaCache(bundle.schemas)
    graphql_types = bundle.graphql_lookup.graphql_types

    for datafile_path, datafile in bundle.data.items():
        datafile_schema = datafile.get("$schema")
        if datafile_schema is None:
            sp, s, oor, gql_type_name = None, None, None, None
        else:
            raw_s = bundle.schemas.get(datafile_schema, {})
            gql_type = bundle.graphql_lookup.get_by_schema(datafile_schema)
            sp, s, oor = schema_cache.resolve(
                datafile_schema, raw_s, datafile, gql_type
            )
            resolved_gt = _resolve_interface_type(graphql_types, gql_type, datafile)
            gql_type_name = (
                resolved_gt.name
                if resolved_gt is not None
                else (gql_type.name if gql_type is not None else None)
            )
        root = Node(
            bundle=bundle,
            data=datafile,
            file_schema_path=datafile_schema,
            graphql_field_name=None,
            graphql_type_name=gql_type_name,
            jsonpaths=[],
            path=datafile_path,
            schema=s,
            schema_one_of_root=oor,
            schema_path=sp,
            parent=None,
        )
        yield from _traverse_node(bundle, schema_cache, graphql_types, root)


def _is_inline_and_referenced(schemas: list[dict[str, Any]]) -> bool:
    inline_count = sum("$schemaRef" not in schema for schema in schemas)
    referenced_count = sum("$schemaRef" in schema for schema in schemas)
    return inline_count == 1 and referenced_count == 1
