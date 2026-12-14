from collections.abc import AsyncGenerator
from typing import NamedTuple

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import MDBaseModel

from dbmd.ora.exporter.routines import sql
from .serializer import Function, Procedure


# ';' ends a body-less declaration: an aggregate function ('... aggregate using t;')
SIGNATURE_END = frozenset({'is', 'as', ';'})
# wrapped source: 'procedure x wrapped' then a line 'a000000'; WRAPPED alone may be an identifier
WRAPPED, WRAPPED_MARKER = 'wrapped', 'a000000'


class RoutineSource(NamedTuple):
    signature: str
    definition: str | None


class RoutinesExporter(Exporter):

    def __init__(self, schema: str = None, subdir: str = 'routines'):
        super().__init__(schema, subdir)

    @classmethod
    def parse_signature(cls, lines: list[str]) -> str:
        """Header up to the IS / AS that starts the body, e.g. 'procedure x(a number)', or '' if none is found."""
        text = ''.join(lines)
        words = list(cls.top_level_words(text))
        for k, (pos, word) in enumerate(words):
            if word in SIGNATURE_END or (
                    word == WRAPPED and k + 1 < len(words) and words[k + 1][1] == WRAPPED_MARKER):
                return text[:pos].rstrip()
        return ''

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
