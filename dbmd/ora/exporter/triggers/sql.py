from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes


# Triggers in scope: owned by :schema, or on a table of :schema (owned by another schema).
# Module level, not in the Enum: there it would become a member.
_IN_SCOPE = '''
       (select tr.owner, tr.trigger_name
          from all_triggers tr
         where :schema = any(tr.owner, tr.table_owner)
           and (:name is null or tr.trigger_name = :name))
'''


class TriggersSQL(ExporterSQL):

    select_triggers = '''
    select tr.owner as db_schema,
           tr.trigger_name,
           tr.table_name,
           tr.trigger_type,
           tr.triggering_event,
           tr.status,
           json_arrayagg(json_object('type' value lower(dep.referenced_type),
                                     'db_schema' value dep.referenced_owner,
                                     'name' value dep.referenced_name) order by dep.referenced_owner,
                         dep.referenced_name returning clob) as dependencies
    
      from all_triggers tr
      left join all_dependencies dep
        on tr.trigger_name = dep.name
       and tr.owner = dep.owner
       and dep.type = 'TRIGGER'
       and dep.referenced_owner != 'SYS'
    
     where :schema = any(tr.owner, tr.table_owner)
       and (:name is null or tr.trigger_name = :name)
     group by tr.owner,
              tr.trigger_name,
              tr.table_name,
              tr.trigger_type,
              tr.triggering_event,
              tr.status
    '''

    # Can raise ORA-40474 on invalid UTF-8: fetch_sources then falls back to one object at a time.
    # The signature is parsed in Python (TriggersExporter.parse_signature).
    select_triggers_sources = f'''
    select t.owner, t.name,
           json_arrayagg(t.text order by t.line returning clob) as definition
      from all_source t
      join {_IN_SCOPE} tr
        on t.owner = tr.owner
       and t.name = tr.trigger_name
     where t.type = 'TRIGGER'
       and (:owner is null or t.owner = :owner)
     group by t.owner, t.name
    '''

    select_triggers_source_keys = f'''
    select distinct t.owner, t.name
      from all_source t
      join {_IN_SCOPE} tr
        on t.owner = tr.owner
       and t.name = tr.trigger_name
     where t.type = 'TRIGGER'
    '''

    # Recovery path: plain text, no functions on it in Oracle (json_arrayagg, regexp_like, ...
    # can raise on invalid bytes); bad bytes are replaced on the client (replace_bad_bytes).
    select_triggers_source_lines = '''
    select t.text
      from all_source t
     where t.owner = :owner
       and t.name = :name
       and t.type = 'TRIGGER'
     order by t.line
    '''


def get_triggers(conn: Connection, schema: str, name: str | None = None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        TriggersSQL.select_triggers.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_triggers_sources(conn: Connection, schema: str, name: str | None = None, owner: str | None = None):
    """[(owner, name, definition_json)], CLOBs already read into str."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        TriggersSQL.select_triggers_sources.execute(cur, {'schema': schema, 'name': name, 'owner': owner})

        return cur.fetchall()


def get_triggers_source_keys(conn: Connection, schema: str, name: str | None = None):
    """[(owner, name)] of triggers in scope that have source."""

    with conn.cursor() as cur:
        TriggersSQL.select_triggers_source_keys.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_triggers_source_lines(conn: Connection, owner: str, name: str):
    """Source lines of one trigger, undecodable bytes replaced by U+FFFD."""

    with conn.cursor() as cur:
        cur.outputtypehandler = replace_bad_bytes
        TriggersSQL.select_triggers_source_lines.execute(cur, {'owner': owner, 'name': name})

        return [text for (text,) in cur.fetchall()]
