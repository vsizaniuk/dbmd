from oracledb import Connection

from dbmd.ora.exporter.sql import ExporterSQL, clob_as_str, replace_bad_bytes


class TypesSQL(ExporterSQL):

    select_collection_types = '''
    with dependencies as
         (select ud.name,
                 json_arrayagg(json_object('type' value lower(ud.referenced_type),
                                           'db_schema' value ud.referenced_owner,
                                           'name' value ud.referenced_name)
                               returning clob) as dependencies
            from all_dependencies ud
            join all_types ut
              on ut.type_name = ud.name
             and ud.owner = ut.owner
           where ut.typecode = 'COLLECTION'
             and ud.referenced_owner != 'SYS'
             and ut.owner = :schema
             and (:name is null or ut.type_name = :name)
           group by ud.name)
        select t.type_name,
               decode(c.coll_type, 'VARYING ARRAY', 'VARRAY', c.coll_type) as collection_type,
               d.dependencies
          from all_types t
          join all_coll_types c
            on c.owner = t.owner
           and c.type_name = t.type_name
          left join dependencies d
            on t.type_name = d.name
         where t.typecode = 'COLLECTION'
           and t.owner = :schema
           and (:name is null or t.type_name = :name)
    '''

    select_scalar_types = '''
    select t.type_name
      from all_types t
     where t.typecode != 'COLLECTION'
       and t.owner = :schema
       and (:name is null or t.type_name = :name)
       and not exists
     (select 1 from all_type_attrs a where a.type_name = t.type_name and a.owner = t.owner)
    '''

    select_object_types = '''
    with dependencies as
         (select ud.name,
                 json_arrayagg(json_object('type' value lower(ud.referenced_type),
                                           'db_schema' value ud.referenced_owner,
                                           'name' value ud.referenced_name)
                               returning clob) as dependencies
            from all_dependencies ud
            join all_types ut
              on ut.type_name = ud.name
             and ud.owner = ut.owner
           where ut.typecode = 'OBJECT'
             and ud.referenced_owner != 'SYS'
             and ut.owner = :schema
             and (:name is null or ut.type_name = :name)
           group by ud.name),
        attribs as
         (select t.type_name,
                 json_arrayagg(json_object('name' value t.attr_name,
                                           'inherited' value t.inherited,
                                           'type' value json_object('name' value t.attr_type_name,
                                                                    'length' value t.length,
                                                                    'precision' value t.precision,
                                                                    'scale' value t.scale)) 
                                order by t.attr_no returning clob) as "attributes"
        
            from all_type_attrs t
           where t.owner = :schema
             and (:name is null or t.type_name = :name)
           group by t.type_name),
        methods as
         (select t.type_name,
                 json_arrayagg(json_object('name' value t.method_name,
                                           'type' value t.method_type,
                                           'parameters_cnt' value t.parameters,
                                           'is_function' value t.results,
                                           'is_final' value t.final,
                                           'is_instantiable' value t.instantiable,
                                           'is_overriding' value t.overriding,
                                           'is_inherited' value t.inherited) order by
                               t.method_no returning clob) as methods
        
            from all_type_methods t
           where t.owner = :schema
             and (:name is null or t.type_name = :name)
           group by t.type_name)
        
        select json_object('super_owner' value t.supertype_owner,
                           'super_name' value t.supertype_name,
                           'name' value t.type_name,
                           'attributes_cnt' value t.attributes,
                           'methods_cnt' value t.methods,
                           -- all_types has no body flag: same check as has_body in packages
                           'has_body' value case
                                              when exists (select 1
                                                             from all_objects b
                                                            where b.owner = t.owner
                                                              and b.object_name = t.type_name
                                                              and b.object_type = 'TYPE BODY') then
                                               1
                                              else
                                               0
                                            end) as "object_type",
               d.dependencies,
               a."attributes",
               m.methods
        
          from all_types t
          left join attribs a
            on t.type_name = a.type_name
          left join dependencies d
            on t.type_name = d.name
          left join methods m
            on t.type_name = m.type_name
        
         where t.typecode = 'OBJECT'
           and t.owner = :schema
           and (:name is null or t.type_name = :name)
           and exists
         (select 1 from all_type_attrs a where a.type_name = t.type_name and a.owner = t.owner)
    '''

    # Can raise ORA-40474 on invalid UTF-8: fetch_sources then falls back to one object at a time.
    # Spec and body of every type (collection, scalar, object), fetched and falling back independently.
    select_types_sources = '''
    select t.name, t.type,
           json_arrayagg(t.text order by t.line returning clob) as definition
      from all_source t
     where t.type in ('TYPE BODY', 'TYPE')
       and t.owner = :schema
       and (:name is null or t.name = :name)
       and (:type is null or t.type = :type)
     group by t.name, t.type
    '''

    select_types_source_keys = '''
    select distinct t.name, t.type
      from all_source t
     where t.type in ('TYPE BODY', 'TYPE')
       and t.owner = :schema
       and (:name is null or t.name = :name)
    '''

    # Recovery path: plain text, no functions on it in Oracle (json_arrayagg, regexp_like, ...
    # can raise on invalid bytes); bad bytes are replaced on the client (replace_bad_bytes).
    select_types_source_lines = '''
    select t.text
      from all_source t
     where t.owner = :schema
       and t.name = :name
       and t.type = :type
     order by t.line
    '''


def get_collection_types(conn: Connection, schema: str, name: str | None = None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        TypesSQL.select_collection_types.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_scalar_types(conn: Connection, schema: str, name: str | None = None):

    with conn.cursor() as cur:
        TypesSQL.select_scalar_types.execute(cur, {'schema': schema, 'name': name})

        return [type_name for (type_name,) in cur.fetchall()]


def get_object_types(conn: Connection, schema: str, name: str | None = None):
    """CLOBs already read into str: the connection goes back to the pool right after."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        TypesSQL.select_object_types.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_types_sources(conn: Connection, schema: str, name: str | None = None, o_type: str | None = None):
    """[(name, type, definition_json)], CLOBs already read into str."""

    with conn.cursor() as cur:
        cur.outputtypehandler = clob_as_str
        TypesSQL.select_types_sources.execute(cur, {'schema': schema, 'name': name, 'type': o_type})

        return cur.fetchall()


def get_types_source_keys(conn: Connection, schema: str, name: str | None = None):
    """[(name, type)] of type specs and bodies that have source."""

    with conn.cursor() as cur:
        TypesSQL.select_types_source_keys.execute(cur, {'schema': schema, 'name': name})

        return cur.fetchall()


def get_types_source_lines(conn: Connection, schema: str, name: str, o_type: str):
    """Source lines of one type spec / body, undecodable bytes replaced by U+FFFD."""

    with conn.cursor() as cur:
        cur.outputtypehandler = replace_bad_bytes
        TypesSQL.select_types_source_lines.execute(cur, {'schema': schema, 'name': name, 'type': o_type})

        return [text for (text,) in cur.fetchall()]
