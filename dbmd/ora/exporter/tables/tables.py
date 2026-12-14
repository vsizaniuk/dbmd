import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import ColumnType

from dbmd.ora.exporter.tables import sql
from .serializer import (TableSchema, UniqueConstraint, ForeignKeyReference,
                         ForeignKey, TableTrigger, Index, Column, Partitioning)

logger = logging.getLogger(__name__)

# Overflow segment of an index-organized table: created with its IOT, GET_DDL has no DDL of its own
IOT_OVERFLOW_PREFIX = 'SYS_IOT_OVER_'


@dataclass
class TableText:
    """The free-text parts of a table: the ones that can hold undecodable bytes."""
    description: str | None = None
    column_descriptions: dict[str, str] = field(default_factory=dict)
    column_defaults: dict[str, str] = field(default_factory=dict)
    # (index owner, index name) -> expressions of its columns, joined with ':'
    index_expressions: dict[tuple[str, str], str] = field(default_factory=dict)


class TablesExporter(Exporter):


    def __init__(self, schema: str = None, subdir: str = 'tables'):
        super().__init__(schema, subdir)

    @staticmethod
    def texts_from_rows(comments, col_comments, col_defaults, ind_expressions) -> dict[str, TableText]:
        """A table without a row in comments (dropped meanwhile) is left out."""
        result = {table: TableText(description=comment) for table, comment in comments}

        for table, column, comment in col_comments:
            if table in result:
                result[table].column_descriptions[column] = comment

        for table, column, default in col_defaults:
            if table in result:
                result[table].column_defaults[column] = default

        # rows come ordered by column position
        for table, index_owner, index_name, expression in ind_expressions:
            if table in result and expression:
                expressions = result[table].index_expressions
                key = (index_owner, index_name)
                expressions[key] = f'{expressions[key]}:{expression}' if key in expressions else expression

        return result

    async def get_tables_texts(self) -> dict[str, TableText]:
        """Comments, column defaults and index expressions per table name."""

        def bulk(conn):
            return self.texts_from_rows(*sql.get_tables_texts(conn, self.schema, self.name))

        def names(conn):
            return sql.get_table_names(conn, self.schema, self.name)

        def single(conn, name):
            return self.texts_from_rows(*sql.get_tables_texts(conn, self.schema, name)).get(name)

        def recover(conn, name):
            return self.texts_from_rows(*sql.get_tables_texts(conn, self.schema, name, lossy=True)).get(name)

        def placeholder(error):
            # no source file to put a placeholder in: the table goes out without comments,
            # defaults and index expressions (fetch_sources logs the warning)
            return TableText()

        return await self.fetch_sources('table texts', bulk, names, single, recover, placeholder)

    async def get_ddls(self) -> dict[str, str]:

        def bulk(conn):
            return sql.get_table_ddls(conn, self.schema, self.name)

        def names(conn):
            return sql.get_table_names(conn, self.schema, self.name)

        def single(conn, name):
            return sql.get_table_ddls(conn, self.schema, name).get(name)

        def recover(conn, name):
            return sql.get_table_ddls(conn, self.schema, name, lossy=True).get(name)

        return await self.fetch_sources('table ddl', bulk, names, single, recover, self.source_placeholder)

    def convert_columns(self, columns, text: TableText):
        columns = self.read_clob_json(columns) or []

        for col in columns:

            col_type = ColumnType(**col['type'])

            yield Column(
                name=col['name'],
                type=col_type,
                nullable=col['nullable'].upper() == 'Y',
                default=text.column_defaults.get(col['name']),
                description=text.column_descriptions.get(col['name']))

    def convert_constraints(self, constraints):

        constraints = self.read_clob_json(constraints) or []

        for cons in constraints:
            c_type = cons['constraint_type']
            c_name = cons['constraint_name']
            c_columns = cons['constrained_columns']

            if c_type in ('U', 'P'):
                uk = UniqueConstraint(name=c_name,columns=c_columns)
                yield c_type, uk
            elif c_type == 'R':
                reference = cons['ref_constraint']
                reference = ForeignKeyReference(db_schema=self.schema,
                                                context_schema=reference['schema'],
                                                table=reference['table'],
                                                columns=reference['columns'])

                fk = ForeignKey(name=c_name, columns=c_columns, references=reference, on_delete=cons['delete_rule'])
                yield c_type, fk

    def convert_triggers(self, triggers):

        triggers = self.read_clob_json(triggers) or []

        for trigger in triggers:

            yield TableTrigger(db_schema=trigger['db_schema'],
                               name=trigger['name'],
                               type=trigger['type'],
                               timing=trigger['event'],
                               status=trigger['status'])

    def convert_partitioning(self, data: list | None) -> Partitioning | None:
        if data is None:
            return None
        partitioning_type, partition_count, subpartitioning_type, subpartitions_per_partition, partition_key, subpartition_key = data

        if partition_key:
            cols = self.read_clob_json(partition_key)
            partition_key = f'({", ".join(cols)})'

        sub_key = None
        if subpartition_key:
            cols = self.read_clob_json(subpartition_key)
            sub_key = f'({", ".join(cols)})'

        return Partitioning(
            strategy=partitioning_type,
            partition_key=partition_key,
            partition_count=partition_count,
            subpartition_strategy=subpartitioning_type,
            subpartition_key=sub_key,
            subpartitions_per_partition=subpartitions_per_partition
        )

    def convert_indexes(self, indexes, text: TableText):

        indexes = self.read_clob_json(indexes) or []

        for index in indexes:

            yield Index(name=index['name'],
                        type=index['type'],
                        columns=index['columns'],
                        expression=text.index_expressions.get((index['db_schema'], index['name'])))

    async def gather_data(self) -> AsyncGenerator[tuple[TableSchema, str | None]]:

        tables = await self.run_query(sql.get_tables, self.schema, self.name)
        constraints = {tab: constraints for tab, constraints in await self.run_query(sql.get_table_constraints, self.schema, self.name)}
        triggers = {tab: triggers for tab, triggers in await self.run_query(sql.get_table_triggers, self.schema, self.name)}
        indexes = {tab: indexes for tab, indexes in await self.run_query(sql.get_table_indexes, self.schema, self.name)}
        partitions = {tab: data for tab, *data in await self.run_query(sql.get_table_partitions, self.schema, self.name)}
        texts = await self.get_tables_texts()
        ddls = await self.get_ddls()

        for table_name, table_columns, row_count in tables:

            text = texts.get(table_name) or TableText()

            table = TableSchema(db_schema=self.schema,
                                name=table_name,
                                description=text.description,
                                columns=list(self.convert_columns(table_columns, text)),
                                row_count=row_count)

            table.triggers = list(self.convert_triggers(triggers.get(table_name)))
            table.indexes = list(self.convert_indexes(indexes.get(table_name), text))
            table.partitioning = self.convert_partitioning(partitions.get(table_name))

            for c_type, cons in self.convert_constraints(constraints.get(table_name)):
                if c_type == 'P':
                    table.primary_key = cons
                elif c_type == 'U':
                    table.unique_constraints.append(cons)
                elif c_type == 'R':
                    table.foreign_keys.append(cons)

            ddl = ddls.get(table_name)
            if ddl is None:
                if table_name.startswith(IOT_OVERFLOW_PREFIX):
                    logger.info(f'{self.schema} table {table_name}: no DDL, IOT overflow segment (created with its IOT)')
                else:
                    self.warn_no_source('table', table_name,
                                        'exported without definition (GET_DDL: not found: dropped meanwhile, or not visible?)')

            yield table, ddl
