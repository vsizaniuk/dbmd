from collections.abc import AsyncGenerator

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import MDBaseModel, ObjectTypes

from dbmd.ora.exporter.packages import sql
from .serializer import PackagePublicRoutine, Package


class PackagesExporter(Exporter):

    def __init__(self, schema: str = None, subdir: str = 'packages'):
        super().__init__(schema, subdir)


    @staticmethod
    def source_key(name: str, o_type: str) -> str:
        return f'{name}~{o_type}'

    async def get_packages_sources(self) -> dict[str, str]:
        """Source text per spec / body, keyed by source_key(name, type)."""

        def from_rows(rows):
            return {self.source_key(name, o_type): ''.join(self.read_clob_json(definition) or [])
                    for name, o_type, definition in rows}

        def bulk(conn):
            return from_rows(sql.get_packages_sources(conn, self.schema, self.name))

        def keys(conn):
            return [self.source_key(name, o_type)
                    for name, o_type in sql.get_packages_source_keys(conn, self.schema, self.name)]

        def single(conn, key):
            name, o_type = key.rsplit('~', 1)
            return from_rows(sql.get_packages_sources(conn, self.schema, name, o_type)).get(key)

        def recover(conn, key):
            name, o_type = key.rsplit('~', 1)
            lines = sql.get_packages_source_lines(conn, self.schema, name, o_type)
            return ''.join(lines) if lines else None

        return await self.fetch_sources('package', bulk, keys, single, recover, self.source_placeholder)

    def convert_public_routine(self, routines):

        routines = self.read_clob_json(routines) or dict()
        res = []

        for routine_name, definition in routines.items():
            routine_name, overload_num = routine_name.split(sep='~')

            routine_type = ObjectTypes[definition['type']]
            params = self.convert_parameters(definition['parameters'])

            res.append(PackagePublicRoutine(name=routine_name,
                                            type=routine_type,
                                            overload=int(overload_num or 0),
                                            parameters=params,
                                            return_type=definition['return_type']))

        return res



    async def gather_data(self) -> AsyncGenerator[tuple[MDBaseModel, str | None]]:

        packages = await self.run_query(sql.get_packages, self.schema, self.name)
        sources = await self.get_packages_sources()

        for (package_name, has_body, dependencies, public_routines) in packages:

            dependencies = self.read_clob_json(dependencies) or dict()

            spec_deps = self.convert_dependencies(dependencies.get('PACKAGE'))
            body_deps = self.convert_dependencies(dependencies.get('PACKAGE BODY'))
            public_routines = self.convert_public_routine(public_routines)

            package = Package(db_schema=self.schema,
                              name=package_name,
                              spec_dependencies=spec_deps,
                              body_dependencies=body_deps,
                              has_body=bool(has_body),
                              public_routines=public_routines)

            spec_definition = sources.get(self.source_key(package_name, 'PACKAGE'))
            body_definition = sources.get(self.source_key(package_name, 'PACKAGE BODY'), '')

            if spec_definition:
                # each unit closed with '/', as in routines, so the file runs as a script;
                # not after a placeholder: '/' after a comment re-runs the buffer (the spec) in SQL*Plus
                definition = spec_definition + '\n/\n'
                if body_definition:
                    definition += body_definition
                    if not self.is_source_placeholder(body_definition):
                        definition += '\n/\n'
            else:
                definition = None

            yield package, definition
