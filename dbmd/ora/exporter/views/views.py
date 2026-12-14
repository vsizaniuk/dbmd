from collections.abc import AsyncGenerator
from typing import NamedTuple

from dbmd.ora.exporter.exporter import Exporter
from dbmd.ora.exporter.serializers import ColumnType

from dbmd.ora.exporter.views import sql
from .serializer import ViewSchema, ViewColumn


class ViewText(NamedTuple):
    """The free-text parts of a view: the ones that can hold undecodable bytes."""
    definition: str
    description: str | None
    column_descriptions: dict[str, str]


class ViewsExporter(Exporter):


    def __init__(self, schema: str = None, subdir: str = 'views'):
        super().__init__(schema, subdir)


    @staticmethod
    def texts_from_rows(texts, col_comments) -> dict[str, ViewText]:
        """A view without a row in texts (dropped meanwhile) is left out."""
        result = {name: ViewText(view_sql or '', comment, {}) for name, view_sql, comment in texts}
        for name, column, comment in col_comments:
            if name in result:
                result[name].column_descriptions[column] = comment
        return result

    async def get_views_texts(self) -> dict[str, ViewText]:
        """View text and comments per view name."""

        def bulk(conn):
            return self.texts_from_rows(*sql.get_views_texts(conn, self.schema, self.name))

        def names(conn):
            return sql.get_view_names(conn, self.schema, self.name)

        def single(conn, name):
            return self.texts_from_rows(*sql.get_views_texts(conn, self.schema, name)).get(name)

        def recover(conn, name):
            return self.texts_from_rows(*sql.get_views_texts(conn, self.schema, name, lossy=True)).get(name)

        def placeholder(error):
            return ViewText(self.source_placeholder(error), None, {})

        return await self.fetch_sources('view', bulk, names, single, recover, placeholder)

    def convert_columns(self, columns, descriptions: dict[str, str]):
        columns = self.read_clob_json(columns) or []

        for col in columns:
            col_type = ColumnType(**col['type'])

            yield ViewColumn(
                name=col['name'],
                type=col_type,
                description=descriptions.get(col['name']))


    @staticmethod
    def _quote(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    def build_ddl(self, view: ViewSchema) -> str | None:
        """CREATE VIEW + comments, assembled from already fetched metadata
        (cheaper than one DBMS_METADATA.GET_DDL call per view)."""
        if not view.definition:
            return None

        if self.is_source_placeholder(view.definition):
            return view.definition

        full_name = f'"{self.schema}"."{view.name}"'
        column_list = ', '.join(f'"{c.name}"' for c in view.columns)
        body = view.definition.strip().rstrip(';').rstrip()

        ddl = f'CREATE OR REPLACE FORCE VIEW {full_name} ({column_list}) AS\n{body};\n'

        if view.description:
            ddl += f'\nCOMMENT ON TABLE {full_name} IS {self._quote(view.description)};\n'
        for col in view.columns:
            if col.description:
                ddl += f'COMMENT ON COLUMN {full_name}."{col.name}" IS {self._quote(col.description)};\n'

        return ddl

    async def gather_data(self) -> AsyncGenerator[tuple[ViewSchema, str | None]]:

        views = await self.run_query(sql.get_views, self.schema, self.name)
        texts = await self.get_views_texts()

        for view_name, columns, dependencies in views:
            text = texts.get(view_name) or ViewText('', None, {})
            if not text.definition:
                self.warn_no_source('view', view_name, 'exported without definition (no text in all_views: dropped meanwhile?)')

            view = ViewSchema(
                db_schema=self.schema,
                name=view_name,
                description=text.description,
                columns=list(self.convert_columns(columns, text.column_descriptions)),
                definition=text.definition,
                dependencies=self.convert_dependencies(dependencies))

            yield view, self.build_ddl(view)
