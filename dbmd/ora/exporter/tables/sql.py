import logging

from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes

logger = logging.getLogger(__name__)


class TablesSQL(ExporterSQL):

    # Metadata only, no free text (comments and defaults are fetched by get_tables_texts),
    # so undecodable bytes in one table can't fail this query.
    select_tables = '''
    select t.table_name,
           col."columns",
           t.num_rows as row_count
      from all_tables t
      left join (select c.table_name,
                        json_arrayagg(json_object('name' value c.column_name,
                                                  'type' value json_object('name' value c.data_type,
                                                                           'length' value c.data_length,
                                                                           'precision' value c.data_precision,
                                                                           'scale' value c.data_scale),
                                                  'nullable' value c.nullable)
                                      order by c.column_id returning clob) as "columns"
                   from all_tab_columns c
                  where c.owner = :schema
                    and (:name is null or c.table_name = :name)
                  group by c.table_name) col
        on col.table_name = t.table_name
     where t.owner = :schema
       and (:name is null or t.table_name = :name)
     order by t.table_name
    '''

    select_table_names = '''
    select t.table_name
      from all_tables t
     where t.owner = :schema
       and (:name is null or t.table_name = :name)
    '''

    # The free-text parts, which can hold undecodable bytes: kept as plain columns,
    # no functions on them in Oracle (json_*, substr, ... can raise on invalid bytes).
    # data_default and column_expression are LONGs, fetched as is to the client.
    select_tables_comments = '''
    select t.table_name, tc.comments
      from all_tables t
      left join all_tab_comments tc
        on tc.owner = t.owner
       and tc.table_name = t.table_name
       and tc.table_type = 'TABLE'
     where t.owner = :schema
       and (:name is null or t.table_name = :name)
    '''

    select_tables_col_comments = '''
    select c.table_name, c.column_name, c.comments
      from all_col_comments c
     where c.owner = :schema
       and (:name is null or c.table_name = :name)
       and c.comments is not null
       and exists (select 1
                     from all_tables t
                    where t.owner = c.owner
                      and t.table_name = c.table_name)
    '''

    select_tables_col_defaults = '''
    select c.table_name, c.column_name, c.data_default
      from all_tab_columns c
     where c.owner = :schema
       and (:name is null or c.table_name = :name)
       and c.default_length > 0
       and exists (select 1
                     from all_tables t
                    where t.owner = c.owner
                      and t.table_name = c.table_name)
    '''

    select_tables_ind_expressions = '''
    select e.table_name, e.index_owner, e.index_name, e.column_expression
      from all_ind_expressions e
     where e.table_owner = :schema
       and (:name is null or e.table_name = :name)
     order by e.table_name, e.index_owner, e.index_name, e.column_position
    '''

    select_table_constraints = '''
    select t.table_name,
           json_arrayagg (
               json_object(
                  'schema' value t.owner,
                  'constraint_type' value t.constraint_type,
                  'constraint_name' value t.constraint_name,
                  'delete_rule' value t.delete_rule,
                  'constrained_columns' value t.constrained_columns,
                  'ref_constraint' value t.ref_constraint
               ) returning clob) as "constraints"
      from (
    select cons.owner,
           cons.table_name,
           cons.constraint_type,
           cons.constraint_name,
           cons.delete_rule,
           json_arrayagg(cons_c.column_name order by cons_c.position)
               as constrained_columns,
           case when cons.constraint_type = 'R' then
           json_object(
             'schema'  value cons.r_owner,
             'table'   value ref_cons.table_name,
             'columns' value json_arrayagg(ref_c.column_name order by ref_c.position)
           ) end as ref_constraint

    from all_constraints cons

    join all_cons_columns cons_c
      on cons.constraint_name = cons_c.constraint_name
     and cons.owner = cons_c.owner

    left join all_constraints ref_cons
      on cons.r_owner = ref_cons.owner
     and cons.r_constraint_name = ref_cons.constraint_name

    left join all_cons_columns ref_c
      on ref_cons.constraint_name = ref_c.constraint_name
     and ref_cons.owner = ref_c.owner
     and ref_c.position = cons_c.position

    where cons.constraint_type in ('U', 'R', 'P')
      and cons.owner = :schema
      and (:name is null or cons.table_name = :name)

    group by cons.owner,
             cons.table_name,
             cons.constraint_type,
             cons.constraint_name,
             cons.delete_rule,
             cons.r_owner,
             ref_cons.table_name) t

    group by t.table_name
    '''

    select_table_triggers = '''
    select tr.table_name,
           json_arrayagg(
             json_object(
             'db_schema' value tr.owner,
             'name' value tr.trigger_name,
             'type' value tr.trigger_type,
             'event' value tr.triggering_event,
             'status' value tr.status
             )) as "triggers"
      from all_triggers tr
     where tr.table_owner = :schema
       and tr.base_object_type = 'TABLE'
       and (:name is null or tr.table_name = :name)
    group by tr.table_name
    order by tr.table_name
    '''

    # Expressions of function-based indexes are fetched by get_tables_texts (free text).
    select_table_indexes = '''
    select table_name,
           json_arrayagg("index" returning clob) as "indexes"
      from (
    select i.table_name,
           json_object(
           'db_schema' value i.owner,
           'name' value i.index_name,
           'type' value i.index_type,
           'columns' value json_arrayagg(ic.column_name order by ic.column_position)
           ) as "index"

      from all_indexes i
      join all_ind_columns ic
        on i.index_name = ic.index_name
       and i.table_name = ic.table_name
       and i.owner = ic.index_owner

     where i.index_type != 'LOB'
       and i.table_owner = :schema
       and (:name is null or i.table_name = :name)
     group by i.owner,
           i.table_name,
           i.index_name,
           i.index_type
     order by i.table_name) t
    group by table_name
    '''


    select_table_partitions = '''
    select pt.table_name,
           pt.partitioning_type,
           pt.partition_count,
           case pt.subpartitioning_type when 'NONE' then null else pt.subpartitioning_type end
               as subpartitioning_type,
           case pt.subpartitioning_type when 'NONE' then null else pt.def_subpartition_count end
               as subpartitions_per_partition,
           (select json_arrayagg(c.column_name order by c.column_position returning clob)
              from all_part_key_columns c
             where c.owner = pt.owner
               and c.name  = pt.table_name) as partition_key,
           case pt.subpartitioning_type
             when 'NONE' then null
             else (select json_arrayagg(c.column_name order by c.column_position returning clob)
                     from all_subpart_key_columns c
                    where c.owner = pt.owner
                      and c.name  = pt.table_name)
           end as subpartition_key
      from all_part_tables pt
     where pt.owner = :schema
       and (:name is null or pt.table_name = :name)
    '''

    # GET_DDL reads session-level transforms only. The session is pooled: the transforms are
    # set right before select_table_ddls and reset right after, so no other query inherits them.
    set_ddl_transform_params = '''
    begin
      dbms_metadata.set_transform_param(dbms_metadata.session_transform, 'SEGMENT_ATTRIBUTES', false);
      dbms_metadata.set_transform_param(dbms_metadata.session_transform, 'SQLTERMINATOR', true);
      dbms_metadata.set_transform_param(dbms_metadata.session_transform, 'PRETTY', true);
    end;
    '''

    reset_ddl_transform_params = '''
    begin
      dbms_metadata.set_transform_param(dbms_metadata.session_transform, 'DEFAULT');
    end;
    '''

    # CREATE TABLE (with constraints) + standalone indexes + comments.
    # Indexes backing PK/UK constraints are skipped: they are created by the constraint itself.
    # A table GET_DDL cannot find (ORA-31603: SYS_IOT_OVER_* overflow segments, a table dropped
    # meanwhile) yields null; an index dropped meanwhile is left out. Any other error is raised,
    # so it reaches fetch_sources: an encoding error (client-side decoding, or ORA-29275 from
    # GET_DDL itself) falls back to one table at a time, anything else fails the export.
    select_table_ddls = '''
    with
      function table_ddl(p_owner varchar2, p_table varchar2) return clob is
        l_ddl clob;
        e_not_found exception;
        pragma exception_init(e_not_found, -31603);
        e_no_dependent exception;
        pragma exception_init(e_no_dependent, -31608);
      begin
        begin
          l_ddl := dbms_metadata.get_ddl('TABLE', p_table, p_owner);
        exception
          when e_not_found then
            return null;
        end;

        for i in (select ix.owner, ix.index_name
                    from all_indexes ix
                   where ix.table_owner = p_owner
                     and ix.table_name  = p_table
                     and ix.index_type not in ('LOB', 'IOT - TOP')
                     and not exists (select 1
                                       from all_constraints c
                                      where c.owner      = ix.table_owner
                                        and c.table_name = ix.table_name
                                        and c.index_name = ix.index_name)
                   order by ix.index_name)
        loop
          begin
            l_ddl := l_ddl || dbms_metadata.get_ddl('INDEX', i.index_name, i.owner);
          exception
            when e_not_found then
              null;  -- dropped meanwhile
          end;
        end loop;

        begin
          l_ddl := l_ddl || dbms_metadata.get_dependent_ddl('COMMENT', p_table, p_owner);
        exception
          when e_no_dependent then
            null;  -- table has no comments
        end;

        return l_ddl;
      end;

    select t.table_name,
           table_ddl(t.owner, t.table_name) as ddl
      from all_tables t
     where t.owner = :schema
       and (:name is null or t.table_name = :name)
    '''


def _fetch_all(conn: Connection, query: TablesSQL, schema: str, name: str | None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        query.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_tables(conn: Connection, schema: str, name: str | None = None):
    """[(name, columns_json, row_count)]."""
    return _fetch_all(conn, TablesSQL.select_tables, schema, name)


def get_table_constraints(conn: Connection, schema: str, name: str | None = None):
    return _fetch_all(conn, TablesSQL.select_table_constraints, schema, name)


def get_table_triggers(conn: Connection, schema: str, name: str | None = None):
    return _fetch_all(conn, TablesSQL.select_table_triggers, schema, name)


def get_table_indexes(conn: Connection, schema: str, name: str | None = None):
    return _fetch_all(conn, TablesSQL.select_table_indexes, schema, name)


def get_table_partitions(conn: Connection, schema: str, name: str | None = None):
    return _fetch_all(conn, TablesSQL.select_table_partitions, schema, name)


def get_table_names(conn: Connection, schema: str, name: str | None = None):

    with conn.cursor() as cur:
        TablesSQL.select_table_names.execute(cur, {'schema': schema, 'name': name})

        return [n for (n,) in cur.fetchall()]


def get_tables_texts(conn: Connection, schema: str, name: str | None = None, lossy: bool = False):
    """(comments, col_comments, col_defaults, ind_expressions) rows: see the select_tables_* queries.

    lossy: undecodable bytes are replaced by U+FFFD instead of raising (recovery path).
    """

    with conn.cursor() as cur:
        if lossy:
            cur.outputtypehandler = replace_bad_bytes
        params = {'schema': schema, 'name': name}

        result = []
        for query in (TablesSQL.select_tables_comments, TablesSQL.select_tables_col_comments,
                      TablesSQL.select_tables_col_defaults, TablesSQL.select_tables_ind_expressions):
            query.execute(cur, params)
            result.append(cur.fetchall())

        return tuple(result)


def _reset_ddl_transform_params(conn: Connection):
    # a cursor of its own: the query's cursor may have stopped mid fetch
    with conn.cursor() as cur:
        TablesSQL.reset_ddl_transform_params.execute(cur)


def get_table_ddls(conn: Connection, schema: str, name: str | None = None, lossy: bool = False) -> dict[str, str]:
    """{table: ddl}; tables GET_DDL cannot produce are left out.

    lossy: undecodable bytes are replaced by U+FFFD instead of raising (recovery path).
    """

    with conn.cursor() as cur:
        cur.outputtypehandler = replace_bad_bytes if lossy else clob_as_str
        TablesSQL.set_ddl_transform_params.execute(cur)
        try:
            TablesSQL.select_table_ddls.execute(cur, {'schema': schema, 'name': name})
            rows = cur.fetchall()
        except Exception:
            # The query's error is what counts (fetch_sources tells encoding errors by it):
            # a reset failing on top of it is not raised. After an encoding error the connection
            # is dropped from the pool anyway.
            try:
                _reset_ddl_transform_params(conn)
            except Exception as reset_error:
                logger.debug(f'resetting DBMS_METADATA transforms failed: {reset_error}')
            raise

    _reset_ddl_transform_params(conn)
    return {table: ddl.strip() + '\n' for table, ddl in rows if ddl is not None}
