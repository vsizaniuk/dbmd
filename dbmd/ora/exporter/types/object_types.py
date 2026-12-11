from collections.abc import AsyncGenerator

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import ColumnType, MDBaseModel

from dbmd.ora.exporter.types import sql
from .serializer import OTAttribute, OTMethod, ObjectTypeDetails, CollectionTypeDetails, CollectionTypes, ScalarType


class TypesExporter(Exporter):

    def __init__(self, schema: str = None, subdir: str = 'types'):
        super().__init__(schema, subdir)


    @staticmethod
    def source_key(name: str, o_type: str) -> str:
        return f'{name}~{o_type}'

    async def get_types_sources(self) -> dict[str, str]:
        """Source text per type spec / body (collection, scalar and object types), keyed by source_key(name, type)."""

        def from_rows(rows):
            return {self.source_key(name, o_type): ''.join(self.read_clob_json(definition) or [])
                    for name, o_type, definition in rows}

        def bulk(conn):
            return from_rows(sql.get_types_sources(conn, self.schema, self.name))

        def keys(conn):
            return [self.source_key(name, o_type)
                    for name, o_type in sql.get_types_source_keys(conn, self.schema, self.name)]

        def single(conn, key):
            name, o_type = key.rsplit('~', 1)
            return from_rows(sql.get_types_sources(conn, self.schema, name, o_type)).get(key)

        def recover(conn, key):
            name, o_type = key.rsplit('~', 1)
            lines = sql.get_types_source_lines(conn, self.schema, name, o_type)
            return ''.join(lines) if lines else None

        return await self.fetch_sources('type', bulk, keys, single, recover, self.source_placeholder)

    def type_spec(self, sources: dict[str, str], type_name: str, kind: str) -> str:
        """Spec source of a collection / scalar type, warned when missing (it is rendered into the .md)."""
        spec = sources.get(self.source_key(type_name, 'TYPE'), '')
        if not spec:
            self.warn_no_source(kind, type_name, 'exported without definition (no rows in all_source: dropped meanwhile?)')
        return spec

    def convert_ot_attributes(self, attributes):

        attributes = self.read_clob_json(attributes) or []

        res = [OTAttribute(name=attr['name'],
                           datatype=ColumnType(**attr['type']),
                           inherited=self.yes_no(attr['inherited']))
               for attr in attributes]

        return res


    def convert_ot_methods(self, methods):

        methods = self.read_clob_json(methods) or []

        res = [OTMethod(name=m['name'],
                        parameters_cnt=m['parameters_cnt'],
                        type=m['type'],
                        is_function=bool(m['is_function']),  # RESULTS: number of return values
                        final=self.yes_no(m['is_final']),
                        instantiable=self.yes_no(m['is_instantiable']),
                        is_overriding=self.yes_no(m['is_overriding']),
                        is_inherited=self.yes_no(m['is_inherited']))
               for m in methods]

        return res


    async def gather_data(self) -> AsyncGenerator[tuple[MDBaseModel, str | None]]:

        collection_types = await self.run_query(sql.get_collection_types, self.schema, self.name)
        scalar_types = await self.run_query(sql.get_scalar_types, self.schema, self.name)
        object_types = await self.run_query(sql.get_object_types, self.schema, self.name)
        sources = await self.get_types_sources()

        for type_name, col_type_type, dependencies in collection_types:

            collection_type = CollectionTypeDetails(db_schema=self.schema,
                                                    collection_type=CollectionTypes[col_type_type],
                                                    name=type_name,
                                                    dependencies=self.convert_dependencies(dependencies),
                                                    definition=self.type_spec(sources, type_name, 'collection type'))

            yield collection_type, None

        for type_name in scalar_types:

            scalar_type = ScalarType(db_schema=self.schema,
                                     name=type_name,
                                     definition=self.type_spec(sources, type_name, 'scalar type'))

            yield scalar_type, None

        for object_type, dependencies, attributes, methods in object_types:
            object_type = self.read_clob_json(object_type) or dict()
            dependencies = self.convert_dependencies(dependencies)
            attributes = self.convert_ot_attributes(attributes)
            methods = self.convert_ot_methods(methods)

            ot_name = object_type['name']

            ot = ObjectTypeDetails(db_schema=self.schema,
                                   name=ot_name,
                                   has_methods=object_type['methods_cnt'] > 0,
                                   attributes=attributes,
                                   methods=methods,
                                   dependencies=dependencies)

            spec_definition = sources.get(self.source_key(ot_name, 'TYPE'))
            body_definition = sources.get(self.source_key(ot_name, 'TYPE BODY'), '')

            if not spec_definition:
                self.warn_no_source('object type', ot_name, 'exported without definition (no spec rows in all_source: dropped meanwhile?)')
                definition = None
            else:
                if object_type['has_body'] and not body_definition:
                    self.warn_no_source('object type body', ot_name,
                                        'spec exported without body (no body rows in all_source: dropped meanwhile?)')
                # spec and body each closed with '/' (not after a placeholder), as in packages
                definition = self.close_unit(spec_definition)
                if body_definition:
                    definition += self.close_unit(body_definition)

            yield ot, definition
