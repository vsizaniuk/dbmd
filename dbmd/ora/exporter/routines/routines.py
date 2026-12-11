import re
from collections.abc import AsyncGenerator
from typing import NamedTuple

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import MDBaseModel

from dbmd.ora.exporter.routines import sql
from .serializer import Function, Procedure


SIGNATURE_END = re.compile(r'(is|as)\s', re.IGNORECASE)
SIGNATURE_END_IN_COMMENT = re.compile(r'--.*(is|as)\s')


class RoutineSource(NamedTuple):
    signature: str
    definition: str | None


class RoutinesExporter(Exporter):

    def __init__(self, schema: str = None, subdir: str = 'routines'):
        super().__init__(schema, subdir)

    @classmethod
    def parse_signature(cls, lines: list[str]) -> str:
        """Lines before the first line with IS / AS outside a comment, or '' if there is none.

        Same rule as the regexp that used to run in SQL, quirks included (no word boundary,
        comment check is case-sensitive).
        """
        return cls.lines_before_first(
            lines, lambda line: bool(SIGNATURE_END.search(line)) and not SIGNATURE_END_IN_COMMENT.search(line))

    def build_source(self, lines: list[str]) -> RoutineSource:
        """No lines (object dropped meanwhile, null JSON): no definition, so no .sql file is written."""
        if not lines:
            return RoutineSource('', None)
        return RoutineSource(self.parse_signature(lines), ''.join(lines) + '\n/\n')

    def sources_from_rows(self, rows) -> dict[str, RoutineSource]:
        return {name: self.build_source(self.read_clob_json(definition) or [])
                for name, definition in rows}

    async def get_routines_sources(self) -> dict[str, RoutineSource]:

        def bulk(conn):
            return self.sources_from_rows(sql.get_routines_sources(conn, self.schema, self.name))

        def names(conn):
            return sql.get_routines_source_names(conn, self.schema, self.name)

        def single(conn, name):
            return self.sources_from_rows(sql.get_routines_sources(conn, self.schema, name)).get(name)

        def recover(conn, name):
            lines = sql.get_routines_source_lines(conn, self.schema, name)
            return self.build_source(lines) if lines else None

        def placeholder(error):
            return RoutineSource('', self.source_placeholder(error))

        return await self.fetch_sources('routine', bulk, names, single, recover, placeholder)

    async def gather_data(self) -> AsyncGenerator[tuple[MDBaseModel, str | None]]:

        routines = await self.run_query(sql.get_routines, self.schema, self.name)
        sources = await self.get_routines_sources()

        for (routine_name, routine_type, dependencies, params, return_type) in routines:

            params = self.convert_parameters(params)
            dependencies = self.convert_dependencies(dependencies)
            source = sources.get(routine_name)

            common_params = dict(db_schema=self.schema, name=routine_name, parameters=params,
                                 dependencies=dependencies, signature=source.signature if source else '')

            if routine_type == 'FUNCTION':
                routine = Function(
                    **common_params,
                    return_type=return_type
                )
            elif routine_type == 'PROCEDURE':
                routine = Procedure(**common_params)
            else:
                continue

            if source is None or source.definition is None:
                self.warn_no_source('routine', routine_name, 'exported without definition (no rows in all_source: dropped meanwhile?)')

            yield routine, source.definition if source else None
