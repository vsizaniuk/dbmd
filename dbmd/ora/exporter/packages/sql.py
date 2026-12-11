from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes


class PackagesSQL(ExporterSQL):

    select_packages = '''
    with dependencies as
         (select t.name,
                 json_objectagg(t.object_type value t.dependencies returning clob) as dependencies
            from (select ud.name,
                         p.object_type,
                         json_arrayagg(json_object('type' value lower(ud.referenced_type),
                                                   'db_schema' value ud.referenced_owner,
                                                   'name' value ud.referenced_name)
                                       returning clob) as dependencies
                    from all_dependencies ud
                    join all_objects p
                      on ud.name = p.object_name
                     and ud.type = p.object_type
                     and ud.owner = p.owner
                     and p.object_type in ('PACKAGE BODY', 'PACKAGE')
        
                   where ud.referenced_owner != 'SYS'
                     and p.owner = :schema
                     and (:name is null or p.object_name = :name)
                   group by ud.name, p.object_type) t
        
           group by t.name),
        public_routines as
         (select t.package_name,
                 json_objectagg(t.object_name || '~' || t.overload value
                                json_object('type' value case
                                              when t.return_type is not null then
                                               'FUNCTION'
                                              else
                                               'PROCEDURE'
                                            end,
                                            'parameters' value t.params,
                                            'return_type' value t.return_type
                                            returning clob) returning clob) as routines
            from (select a.package_name,
                         a.object_name,
                         a.overload,
                         json_arrayagg(case
                                         when a.position > 0 then
                                          json_object('name' value a.argument_name,
                                                      'mode' value a.in_out,
                                                      'type' value a.data_type)
                                       end order by a.position returning clob) as params,
                         max(case
                               when a.position = 0 then
                                a.data_type
                             end) as return_type
        
                    from all_arguments a
        
                   where a.package_name is not null
                     and a.owner = :schema
                     and (:name is null or a.package_name = :name)
                   group by a.package_name, a.object_name, a.overload
        
                  ) t
           group by t.package_name)
        
        select t.object_name as package_name,
               case
                 when pb.object_name is not null then
                  1
                 else
                  0
               end as has_body,
               d.dependencies,
               pr.routines as public_routines
        
          from all_objects t
          left join all_objects pb
            on t.object_name = pb.object_name
           and t.owner = pb.owner
           and pb.object_type = 'PACKAGE BODY'
          left join dependencies d
            on t.object_name = d.name
          left join public_routines pr
            on t.object_name = pr.package_name
        
         where t.object_type = 'PACKAGE'
           and t.owner = :schema
           and (:name is null or t.object_name = :name)
    '''

    # Can raise ORA-40474 on invalid UTF-8: fetch_sources then falls back to one object at a time.
    # One row per spec / body: they are fetched (and fall back) independently.
    select_packages_sources = '''
    select t.name, t.type,
           json_arrayagg(t.text order by t.line returning clob) as definition
      from all_source t
     where t.type in ('PACKAGE BODY', 'PACKAGE')
       and t.owner = :schema
       and (:name is null or t.name = :name)
       and (:type is null or t.type = :type)
     group by t.name, t.type
    '''

    select_packages_source_keys = '''
    select distinct t.name, t.type
      from all_source t
     where t.type in ('PACKAGE BODY', 'PACKAGE')
       and t.owner = :schema
       and (:name is null or t.name = :name)
    '''

    # Recovery path: plain text, no functions on it in Oracle (json_arrayagg, regexp_like, ...
    # can raise on invalid bytes); bad bytes are replaced on the client (replace_bad_bytes).
    select_packages_source_lines = '''
    select t.text
      from all_source t
     where t.owner = :schema
       and t.name = :name
       and t.type = :type
     order by t.line
    '''


def get_packages(conn: Connection, schema: str, name: str | None = None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        PackagesSQL.select_packages.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_packages_sources(conn: Connection, schema: str, name: str | None = None, o_type: str | None = None):
    """[(name, type, definition_json)], CLOBs already read into str."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        PackagesSQL.select_packages_sources.execute(cur, {'schema': schema, 'name': name, 'type': o_type})

        return cur.fetchall()


def get_packages_source_keys(conn: Connection, schema: str, name: str | None = None):
    """[(name, type)] of specs and bodies that have source."""

    with conn.cursor() as cur:
        PackagesSQL.select_packages_source_keys.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_packages_source_lines(conn: Connection, schema: str, name: str, o_type: str):
    """Source lines of one spec / body, undecodable bytes replaced by U+FFFD."""

    with conn.cursor() as cur:
        cur.outputtypehandler = replace_bad_bytes
        PackagesSQL.select_packages_source_lines.execute(cur, {'schema': schema, 'name': name, 'type': o_type})

        return [text for (text,) in cur.fetchall()]
