from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes

class RoutinesSQL(ExporterSQL):

    # Metadata only: never reads all_source.text, so it can't fail on encoding.
    select_routines = '''
    with params_data as (
        select a.object_name,
               json_arrayagg(case when a.position > 0 then
                                  json_object('name' value a.argument_name,
                                              'mode' value a.in_out,
                                              'type' value a.data_type) end
                             order by a.position
                                              returning clob) as "parameters",
               max(case when a.position = 0 then a.data_type end) as return_type
          from all_arguments a
          join all_procedures up
            on a.object_name = up.object_name
           and a.owner = up.owner
         where up.object_type in ('PROCEDURE', 'FUNCTION')
           and :schema = all(a.owner, up.owner)
           and (:name is null or a.object_name = :name)
         group by a.object_name
        ), dependencies as (
        select ud.name,
               json_arrayagg(json_object('type' value lower(ud.referenced_type),
                                         'db_schema' value ud.referenced_owner,
                                         'name' value ud.referenced_name) returning clob) as dependencies
          from all_dependencies ud
          join all_procedures up
            on up.object_name = ud.name
         where up.object_type in ('PROCEDURE', 'FUNCTION')
           and ud.referenced_owner != 'SYS'
           and :schema = all(ud.owner, up.owner)
           and (:name is null or ud.name = :name)
         group by ud.name
        )
        select t.object_name,
               t.object_type,
               ud.dependencies,
               a."parameters",
               a.return_type

          from all_procedures t
          left join dependencies ud
            on t.object_name = ud.name
          left join params_data a
            on t.object_name = a.object_name

         where t.object_type in ('PROCEDURE', 'FUNCTION')
           and t.owner = :schema
           and (:name is null or t.object_name = :name)
    '''

    # Can raise ORA-40474 on invalid UTF-8: fetch_sources then falls back to one object at a time.
    # The signature is parsed in Python (RoutinesExporter.parse_signature).
    select_routines_sources = '''
    select t.name,
           json_arrayagg(t.text order by t.line returning clob) as definition
      from all_source t
     where t.type in ('PROCEDURE', 'FUNCTION')
       and t.owner = :schema
       and (:name is null or t.name = :name)
     group by t.name
    '''

    select_routines_source_names = '''
    select distinct t.name
      from all_source t
     where t.type in ('PROCEDURE', 'FUNCTION')
       and t.owner = :schema
       and (:name is null or t.name = :name)
    '''

    # Recovery path: plain text, no functions on it in Oracle (json_arrayagg, regexp_like, ...
    # can raise on invalid bytes); bad bytes are replaced on the client (replace_bad_bytes).
    select_routines_source_lines = '''
    select t.text
      from all_source t
     where t.type in ('PROCEDURE', 'FUNCTION')
       and t.owner = :schema
       and t.name = :name
     order by t.line
    '''


def get_routines(conn: Connection, schema: str, name: str | None = None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        RoutinesSQL.select_routines.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_routines_sources(conn: Connection, schema: str, name: str | None = None):
    """[(name, definition_json)], CLOBs already read into str."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        RoutinesSQL.select_routines_sources.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_routines_source_names(conn: Connection, schema: str, name: str | None = None):

    with conn.cursor() as cur:
        RoutinesSQL.select_routines_source_names.execute(cur, {'schema': schema, 'name': name})

        return [n for (n,) in cur.fetchall()]


def get_routines_source_lines(conn: Connection, schema: str, name: str):
    """Source lines of one routine, undecodable bytes replaced by U+FFFD."""

    with conn.cursor() as cur:
        cur.outputtypehandler = replace_bad_bytes
        RoutinesSQL.select_routines_source_lines.execute(cur, {'schema': schema, 'name': name})

        return [text for (text,) in cur.fetchall()]
