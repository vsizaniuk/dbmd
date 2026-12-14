from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes


class ViewsSQL(ExporterSQL):

    # Metadata only, no free text (view text and comments are fetched by get_views_texts),
    # so undecodable bytes in one view can't fail this query.
    select_views = '''
    select uv.VIEW_NAME,
           col."columns",
           dep.dependencies
      from all_views uv
      left join (select json_arrayagg(json_object('name' value c.COLUMN_NAME,
                                                  'type' value json_object('name' value c.DATA_TYPE,
                                                                           'length' value c.DATA_LENGTH,
                                                                           'precision' value c.DATA_PRECISION,
                                                                           'scale' value c.DATA_SCALE))
                                      order by c.COLUMN_ID returning clob) as "columns", v.view_name
                   from all_tab_columns c
                   join all_views v
                     on c.OWNER = v.owner
                    and c.TABLE_NAME = v.VIEW_NAME
                  where v.owner = :schema
                    and (:name is null or v.view_name = :name)
                  group by v.view_name
                  ) col
        on col.view_name = uv.view_name
      left join (select json_arrayagg(json_object('type' value lower(ud.REFERENCED_TYPE),
                                                  'db_schema' value ud.REFERENCED_OWNER,
                                                  'name' value ud.REFERENCED_NAME) returning clob) as dependencies, v.view_name
                  from all_dependencies ud
                  join all_views v
                    on ud.owner = v.owner
                   and ud.name = v.view_name
                 where v.owner = :schema
                   and (:name is null or v.view_name = :name)
                 group by v.view_name) dep
       on dep.view_name = uv.view_name
    where uv.owner = :schema
      and (:name is null or uv.VIEW_NAME = :name)
    '''

    # The free-text parts, which can hold undecodable bytes: kept as plain columns,
    # no functions on them in Oracle (json_*, to_clob, ... can raise on invalid bytes).
    # TEXT is a LONG, fetched as is to the client: no size limit (a PL/SQL LONG holds 32760 bytes).
    select_views_texts = '''
    select uv.VIEW_NAME,
           uv.TEXT,
           uvc.COMMENTS
      from all_views uv
      left join all_tab_comments uvc
        on uv.VIEW_NAME = uvc.TABLE_NAME
       and uvc.TABLE_TYPE = 'VIEW'
       and uv.owner = uvc.owner
     where uv.owner = :schema
       and (:name is null or uv.VIEW_NAME = :name)
    '''

    select_views_col_comments = '''
    select c.TABLE_NAME, c.COLUMN_NAME, c.COMMENTS
      from all_col_comments c
     where c.owner = :schema
       and (:name is null or c.TABLE_NAME = :name)
       and c.COMMENTS is not null
       and exists (select 1
                     from all_views v
                    where v.owner = c.owner
                      and v.VIEW_NAME = c.TABLE_NAME)
    '''

    select_view_names = '''
    select uv.VIEW_NAME
      from all_views uv
     where uv.owner = :schema
       and (:name is null or uv.VIEW_NAME = :name)
    '''


def get_views(conn: Connection, schema: str, name: str | None = None):
    """[(name, columns_json, dependencies_json)], CLOBs already read into str."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        ViewsSQL.select_views.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_views_texts(conn: Connection, schema: str, name: str | None = None, lossy: bool = False):
    """([(name, view_sql, comment)], [(name, column, comment)]).

    lossy: undecodable bytes are replaced by U+FFFD instead of raising (recovery path).
    """

    with conn.cursor() as cur:
        if lossy:
            cur.outputtypehandler = replace_bad_bytes
        params = {'schema': schema, 'name': name}

        ViewsSQL.select_views_texts.execute(cur, params)
        texts = cur.fetchall()

        ViewsSQL.select_views_col_comments.execute(cur, params)
        col_comments = cur.fetchall()

        return texts, col_comments


def get_view_names(conn: Connection, schema: str, name: str | None = None):

    with conn.cursor() as cur:
        ViewsSQL.select_view_names.execute(cur, {'schema': schema, 'name': name})

        return [n for (n,) in cur.fetchall()]
