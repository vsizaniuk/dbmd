import re
from collections.abc import AsyncGenerator
from typing import NamedTuple

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import MDBaseModel

from dbmd.ora.exporter.triggers import sql
from .serializer import TriggerDetails


# Oracle [[:alpha:]] = letters only: DECLARE / BEGIN not preceded or followed by a letter.
SIGNATURE_END = re.compile(r'(?<![^\W\d_])(declare|begin)(?![^\W\d_])', re.IGNORECASE)


class TriggerSource(NamedTuple):
    signature: str
    definition: str | None


class TriggersExporter(Exporter):

    def __init__(self, schema: str = None, subdir: str = 'triggers'):
        super().__init__(schema, subdir)

    @staticmethod
    def source_key(owner: str, name: str) -> str:
        # quoted like Oracle does: identifiers can't contain '"', so different (owner, name) never collide
        return f'"{owner}"."{name}"'

    @classmethod
    def parse_signature(cls, lines: list[str]) -> str:
        """Lines before the first line with DECLARE / BEGIN, or '' if there is none (e.g. a CALL trigger).

        Same rule as the regexp that used to run in SQL.
        """
        return cls.lines_before_first(lines, lambda line: bool(SIGNATURE_END.search(line)))

    def build_source(self, lines: list[str]) -> TriggerSource:
        """No lines (object dropped meanwhile, null JSON): no definition, so no .sql file is written."""
        if not lines:
            return TriggerSource('', None)
        return TriggerSource(self.parse_signature(lines), ''.join(lines) + '\n/\n')

    async def get_triggers_sources(self) -> dict[str, TriggerSource]:
        """Sources keyed by source_key(owner, name): triggers of other owners on our tables are in scope too."""

        def from_rows(rows):
            return {self.source_key(owner, name): self.build_source(self.read_clob_json(definition) or [])
                    for owner, name, definition in rows}

        def bulk(conn):
            return from_rows(sql.get_triggers_sources(conn, self.schema, self.name))

        # key -> (owner, name): keys are never parsed back
        owner_names = {}

        def keys(conn):
            for owner, name in sql.get_triggers_source_keys(conn, self.schema, self.name):
                owner_names[self.source_key(owner, name)] = (owner, name)
            return list(owner_names)

        def single(conn, key):
            owner, name = owner_names[key]
            return from_rows(sql.get_triggers_sources(conn, self.schema, name, owner)).get(key)

        def recover(conn, key):
            owner, name = owner_names[key]
            lines = sql.get_triggers_source_lines(conn, owner, name)
            return self.build_source(lines) if lines else None

        def placeholder(error):
            return TriggerSource('', self.source_placeholder(error))

        return await self.fetch_sources('trigger', bulk, keys, single, recover, placeholder)

    async def gather_data(self) -> AsyncGenerator[tuple[MDBaseModel, str | None]]:

        triggers = await self.run_query(sql.get_triggers, self.schema, self.name)
        sources = await self.get_triggers_sources()

        for (db_schema, trigger_name, table_name,
             trigger_type, triggering_event, status, dependencies) in triggers:

            source = sources.get(self.source_key(db_schema, trigger_name))
            if source is None or source.definition is None:
                self.warn_no_source('trigger', self.source_key(db_schema, trigger_name),
                                    'exported without definition (not visible in all_source: missing privileges, or dropped meanwhile?)')

            trigger = TriggerDetails(db_schema=db_schema,
                                     name=trigger_name,
                                     status=status,
                                     trigger_type=trigger_type,
                                     event=triggering_event,
                                     table_name=table_name,
                                     dependencies=self.convert_dependencies(dependencies),
                                     signature=source.signature if source else '')

            yield trigger, source.definition if source else None
