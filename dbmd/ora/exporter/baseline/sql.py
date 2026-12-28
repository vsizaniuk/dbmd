import json
import logging
from collections.abc import Iterator

from oracledb import Connection, DbObject

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str

logger = logging.getLogger(__name__)


class BaselineSQL(ExporterSQL):

    # One SCHEMA_EXPORT handle for all the schemas: every object of them, in the order Data Pump
    # installs them. Object types go across schemas (types of all schemas, then tables of all, ...),
    # so cross-schema dependencies are ordered too: FKs after all tables, code after the objects
    # it depends on, ...
    # :schema_expr is a SQL expression on the schema name, e.g. IN ('APP','CORE'): see schema_expr().
    # Runs from the client (here) or PL/SQL only: inside a SQL query it fails with ORA-31623.
    # The transforms belong to the handle, not the session, so the pooled session is left clean.
    # Type specific transform params need the object type argument, or ORA-31600.
    # Constraints: CREATE TABLE without them (all come as CONSTRAINT / REF_CONSTRAINT objects later;
    # with them, every constraint is created twice). EXPORT (what Data Pump sets) keeps NOT NULL
    # inline, which CONSTRAINTS false alone drops (and SCHEMA_EXPORT has no objects for them);
    # it also writes lengths with their semantics (VARCHAR2(100 BYTE)). IOT primary keys stay inline.
    # EXPORT alone writes virtual columns as placeholders (GENERATED ALWAYS AS (9) VIRTUAL, no type,
    # no NOT NULL: Data Pump fills them in on import): FORCE_VIRTUAL_COLUMNS writes them in full.
    # Storage: the tablespace clauses stay (the tablespaces are created first, see select_tablespaces),
    # the STORAGE(...) sizing of the source goes.
    open_schema_export = '''
    declare
      l_handle    number;
      l_transform number;
    begin
      l_handle := dbms_metadata.open('SCHEMA_EXPORT');
      dbms_metadata.set_filter(l_handle, 'SCHEMA_EXPR', :schema_expr);
      -- the users themselves too: CREATE USER, quotas, system / role grants, default roles, ...
      -- CREATE USER carries the password hash (IDENTIFIED BY VALUES): replaced in post-processing
      dbms_metadata.set_filter(l_handle, 'INCLUDE_USER', true);

      dbms_metadata.set_parse_item(l_handle, 'OBJECT_TYPE');
      dbms_metadata.set_parse_item(l_handle, 'SCHEMA');
      dbms_metadata.set_parse_item(l_handle, 'NAME');
      dbms_metadata.set_parse_item(l_handle, 'BASE_OBJECT_NAME');
      -- grants have no SCHEMA item: they belong to the schema of their object
      -- (comments have neither: see serializer.COMMENT_TARGET)
      dbms_metadata.set_parse_item(l_handle, 'BASE_OBJECT_SCHEMA');

      l_transform := dbms_metadata.add_transform(l_handle, 'DDL');
      dbms_metadata.set_transform_param(l_transform, 'SQLTERMINATOR', true);
      dbms_metadata.set_transform_param(l_transform, 'PRETTY', true);
      dbms_metadata.set_transform_param(l_transform, 'EXPORT', true, 'TABLE');
      dbms_metadata.set_transform_param(l_transform, 'FORCE_VIRTUAL_COLUMNS', true, 'TABLE');
      dbms_metadata.set_transform_param(l_transform, 'CONSTRAINTS', false, 'TABLE');
      dbms_metadata.set_transform_param(l_transform, 'REF_CONSTRAINTS', false, 'TABLE');
      dbms_metadata.set_transform_param(l_transform, 'STORAGE', false, 'TABLE');
      dbms_metadata.set_transform_param(l_transform, 'STORAGE', false, 'INDEX');
      dbms_metadata.set_transform_param(l_transform, 'STORAGE', false, 'CONSTRAINT');
      dbms_metadata.set_transform_param(l_transform, 'STORAGE', false, 'CLUSTER');

      :handle := l_handle;
    end;
    '''

    # The tablespaces the schemas use (users' defaults and quotas, segments, partition defaults),
    # except SYSTEM, SYSAUX and undo. USERS / TEMP are not assumed: a PDB from the seed has no USERS;
    # the DDL creates a tablespace only where missing. Tablespaces are not part of SCHEMA_EXPORT, and their
    # DDL (datafile paths, sizes) is the source's: dbmd writes its own from these attributes.
    # dba_* views: covered by SELECT_CATALOG_ROLE (all_* would show only objects with grants).
    # What tells the source instance apart (its export folder): databases cloned from one another
    # share the name, the host differs; con_name differs from db_name in a pluggable database
    select_instance = '''
    select sys_context('userenv', 'server_host'), sys_context('userenv', 'db_name'), sys_context('userenv', 'con_name')
      from dual
    '''

    select_tablespaces = '''
    with schemas as (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$'))),
    used as (
      select default_tablespace as ts from dba_users where username in (select name from schemas)
      union select temporary_tablespace from dba_users where username in (select name from schemas)
      union select tablespace_name from dba_ts_quotas where username in (select name from schemas)
      union select tablespace_name from dba_tables where owner in (select name from schemas)
      union select tablespace_name from dba_indexes where owner in (select name from schemas)
      union select tablespace_name from dba_lobs where owner in (select name from schemas)
      union select tablespace_name from dba_clusters where owner in (select name from schemas)
      union select tablespace_name from dba_tab_partitions where table_owner in (select name from schemas)
      union select tablespace_name from dba_tab_subpartitions where table_owner in (select name from schemas)
      union select tablespace_name from dba_ind_partitions where index_owner in (select name from schemas)
      union select tablespace_name from dba_ind_subpartitions where index_owner in (select name from schemas)
      union select tablespace_name from dba_lob_partitions where table_owner in (select name from schemas)
      union select tablespace_name from dba_lob_subpartitions where table_owner in (select name from schemas)
      union select def_tablespace_name from dba_part_tables where owner in (select name from schemas)
      union select def_tablespace_name from dba_part_indexes where owner in (select name from schemas)
      union select def_tablespace_name from dba_part_lobs where table_owner in (select name from schemas)
    )
    select t.tablespace_name, t.contents, t.bigfile, t.block_size,
           (select to_number(value) from v$parameter where name = 'db_block_size') as db_block_size,
           t.allocation_type, t.next_extent, t.segment_space_management, t.logging, t.force_logging,
           t.def_tab_compression, t.compress_for, t.encrypted
      from dba_tablespaces t
      join used u on u.ts = t.tablespace_name
     where t.contents != 'UNDO'
       and t.tablespace_name not in ('SYSTEM', 'SYSAUX')
     order by t.tablespace_name
    '''

    # Objects of the schemas that depend on a DB link: invalid after the install, as the links are
    # written commented out (see postprocess.db_links_commented).
    select_link_dependencies = '''
    select d.owner, d.type, d.name, d.referenced_link_name
      from dba_dependencies d
     where d.owner in (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$')))
       and d.referenced_link_name is not null
     group by d.owner, d.type, d.name, d.referenced_link_name
     order by 1, 2, 3, 4
    '''

    # The roles SCHEMA_EXPORT doesn't create but the install needs: roles the schemas' objects are
    # granted to (table and column grants), roles granted to the schemas, and the roles granted to
    # those, all the way down. Oracle-maintained roles exist on every instance and are left out.
    # Only role grantees start the walk: following the users that have grants would bring in their
    # roles too, which the install doesn't need (and their grants are dropped, see postprocess).
    # With how each is identified (the package of an application role). Their grants on objects
    # outside the schemas: select_received_grants.
    select_roles = '''
    with schemas as (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$'))),
    direct as (
      select grantee as role from dba_tab_privs
       where owner in (select name from schemas) and grantee in (select role from dba_roles)
      union select grantee from dba_col_privs
       where owner in (select name from schemas) and grantee in (select role from dba_roles)
      union select granted_role from dba_role_privs where grantee in (select name from schemas)
    ),
    tree (role) as (
      select role from direct
      union all
      select p.granted_role from dba_role_privs p join tree t on p.grantee = t.role
    )
    select r.role, r.authentication_type, a.schema, a.package, r.common
      from dba_roles r
      left join dba_application_roles a on a.role = r.role
     where r.role in (select role from tree)
       and r.oracle_maintained = 'N'
     order by r.role
    '''

    # What the roles get themselves: other roles (ROLE) and system privileges (SYSTEM).
    # Their object grants come with the objects (SCHEMA_EXPORT).
    select_role_privileges = '''
    with roles as (select name from json_table(:roles, '$[*]' columns (name varchar2(128) path '$')))
    select grantee, 'ROLE' as kind, granted_role as privilege, admin_option
      from dba_role_privs
     where grantee in (select name from roles)
    union all
    select grantee, 'SYSTEM', privilege, admin_option
      from dba_sys_privs
     where grantee in (select name from roles)
     order by 1, 2, 3
    '''

    # Grants the schemas and the roles created for them receive on objects of other owners (SYS, ...):
    # SCHEMA_EXPORT writes grants with the object's owner only. Code and views of the schemas need them.
    # Table and column privileges; with the owner's oracle_maintained flag (only those owners exist on
    # every instance).
    select_received_grants = '''
    with grantees as (select name from json_table(:grantees, '$[*]' columns (name varchar2(128) path '$'))),
    schemas as (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$')))
    select p.grantee, p.owner, p.table_name, p.type, p.privilege, null as column_name, p.grantable, p.hierarchy,
           u.oracle_maintained
      from dba_tab_privs p
      left join dba_users u on u.username = p.owner
     where p.grantee in (select name from grantees)
       and p.owner not in (select name from schemas)
    union all
    select p.grantee, p.owner, p.table_name, null, p.privilege, p.column_name, p.grantable, 'NO',
           u.oracle_maintained
      from dba_col_privs p
      left join dba_users u on u.username = p.owner
     where p.grantee in (select name from grantees)
       and p.owner not in (select name from schemas)
     order by 1, 2, 3, 5, 6
    '''

    # Users and roles every instance has (SYS, SYSTEM, CONNECT, DBA, ...): a grant to them can stay
    select_oracle_maintained = '''
    select username from dba_users where oracle_maintained = 'Y'
    union
    select role from dba_roles where oracle_maintained = 'Y'
    '''

    # Queue tables (AQ) of the schemas, with what DBMS_AQADM needs to create them again: SCHEMA_EXPORT
    # writes them as Data Pump imports them, which works only inside an import (see postprocess).
    select_queue_tables = '''
    select q.owner, q.queue_table, q.type, q.object_type, q.sort_order, q.recipients, q.message_grouping,
           q.compatible, q.user_comment, q.secure, t.tablespace_name
      from dba_queue_tables q
      left join dba_tables t on t.owner = q.owner and t.table_name = q.queue_table
     where q.owner in (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$')))
     order by q.owner, q.queue_table
    '''

    # dba_queues pads the enabled flags ('  YES  '): trimmed here
    select_queues = '''
    select owner, queue_table, name, queue_type, max_retries, retry_delay, trim(retention), user_comment,
           trim(enqueue_enabled), trim(dequeue_enabled), sharded
      from dba_queues
     where owner in (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$')))
     order by owner, queue_table, name
    '''

    select_queue_subscribers = '''
    select owner, queue_table, queue_name, consumer_name, address, protocol, transformation, rule,
           delivery_mode, queue_to_queue
      from dba_queue_subscribers
     where owner in (select name from json_table(:schemas, '$[*]' columns (name varchar2(128) path '$')))
     order by owner, queue_table, queue_name, consumer_name
    '''

    close_schema_export = '''
    begin
      dbms_metadata.close(:handle);
    end;
    '''


DDLS_TYPE = 'SYS.KU$_DDLS'


def _to_row(ddl: DbObject) -> tuple[str, list[tuple[str, str]]]:
    """ddl: a SYS.KU$_DDL object (DDLTEXT clob, PARSEDITEMS collection of (ITEM, VALUE, OBJECT_ROW)).

    Read into plain values here: the clob can only be read while the session is held.
    """

    text = ddl.DDLTEXT.read() if ddl.DDLTEXT is not None else ''
    items = []
    if ddl.PARSEDITEMS is not None:
        items = [(item.ITEM, item.VALUE) for item in ddl.PARSEDITEMS.aslist()]

    return text, items


def get_instance(conn: Connection) -> tuple[str, str, str]:
    """(server host, database name, container name)"""

    with conn.cursor() as cur:
        BaselineSQL.select_instance.execute(cur)
        return cur.fetchone()


def get_tablespaces(conn: Connection, schemas: list[str]) -> list[tuple]:
    """Rows of select_tablespaces, column order as there."""

    with conn.cursor() as cur:
        BaselineSQL.select_tablespaces.execute(cur, {'schemas': json.dumps(schemas)})
        return cur.fetchall()


def get_link_dependencies(conn: Connection, schemas: list[str]) -> list[tuple[str, str, str, str]]:
    """[(owner, type, name, db link)]"""

    with conn.cursor() as cur:
        BaselineSQL.select_link_dependencies.execute(cur, {'schemas': json.dumps(schemas)})
        return cur.fetchall()


def get_roles(conn: Connection, schemas: list[str]) -> list[tuple[str, str, str | None, str | None, str]]:
    """[(role, authentication type, package schema, package, common YES / NO)]"""
    with conn.cursor() as cur:
        BaselineSQL.select_roles.execute(cur, {'schemas': json.dumps(schemas)})
        return cur.fetchall()


def get_role_privileges(conn: Connection, roles: list[str]) -> list[tuple[str, str, str, str]]:
    """[(role, 'ROLE' | 'SYSTEM', granted role or system privilege, admin option YES / NO)]"""
    if not roles:
        return []
    with conn.cursor() as cur:
        BaselineSQL.select_role_privileges.execute(cur, {'roles': json.dumps(roles)})
        return cur.fetchall()


def get_received_grants(conn: Connection, grantees: list[str], schemas: list[str]) -> list[tuple]:
    """Rows of select_received_grants, column order as there."""
    with conn.cursor() as cur:
        BaselineSQL.select_received_grants.execute(cur, {'grantees': json.dumps(grantees), 'schemas': json.dumps(schemas)})
        return cur.fetchall()


def get_oracle_maintained(conn: Connection) -> set[str]:
    """Names of the Oracle-maintained users and roles."""
    with conn.cursor() as cur:
        BaselineSQL.select_oracle_maintained.execute(cur, {})
        return {name for (name,) in cur.fetchall()}


def get_queue_tables(conn: Connection, schemas: list[str]) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """(queue table rows, queue rows, subscriber rows), column order as in the queries."""
    with conn.cursor() as cur:
        # dba_queue_subscribers.rule is a CLOB
        cur.outputtypehandler = clob_as_str
        binds = {'schemas': json.dumps(schemas)}
        BaselineSQL.select_queue_tables.execute(cur, binds)
        queue_tables = cur.fetchall()
        BaselineSQL.select_queues.execute(cur, binds)
        queues = cur.fetchall()
        BaselineSQL.select_queue_subscribers.execute(cur, binds)
        subscribers = cur.fetchall()
        return queue_tables, queues, subscribers


def schema_expr(schemas: list[str]) -> str:
    """IN ('A','B'): the SCHEMA_EXPR filter. Names go in as string literals, quotes doubled."""

    if not schemas:
        raise ValueError('no schemas given')

    literals = ','.join("'" + schema.replace("'", "''") + "'" for schema in schemas)
    return f'IN ({literals})'


def fetch_schemas(conn: Connection, schemas: list[str]) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """(ddl text, [(parse item, value)]) for every DDL statement of the schemas, in install order.

    The handle lives in the session: conn must stay acquired until the iterator is exhausted
    or closed (the handle is closed then, in finally).
    """

    ddls_type = conn.gettype(DDLS_TYPE)

    with conn.cursor() as cur:
        handle_var = cur.var(int)
        BaselineSQL.open_schema_export.execute(cur, {'schema_expr': schema_expr(schemas), 'handle': handle_var})
        handle = handle_var.getvalue()

        fetched = False
        try:
            while True:
                ddls = cur.callfunc('dbms_metadata.fetch_ddl', ddls_type, [handle])
                if ddls is None:  # all objects fetched
                    break
                # an object can produce no DDL: an empty collection, nothing to yield
                for ddl in ddls.aslist():
                    yield _to_row(ddl)
            fetched = True
        finally:
            try:
                BaselineSQL.close_schema_export.execute(cur, {'handle': handle})
            except Exception as close_error:
                if fetched:
                    raise
                # The fetch error (or GeneratorExit, when the caller stops early) is what counts:
                # a close failing on top of it is not raised.
                logger.debug(f'closing DBMS_METADATA handle failed: {close_error}')
