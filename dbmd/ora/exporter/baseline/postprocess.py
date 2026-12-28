"""Rules applied to the fetched statements before anything is written.

Each rule takes the statements and returns new ones (DDLStatement is frozen); every statement
a rule drops or changes is logged. check_no_password_hashes runs last and fails the export
instead of writing a hash.
"""

import logging
import re
from collections import Counter

from .serializer import DATABASE_DIR, DDLStatement, QueueTable, sql_literal

logger = logging.getLogger(__name__)

# replication instantiation of the source DB (dbms_logrep_imp.instantiate_schema(... export_db_name=>...)):
# meaningless on a new instance
PROCACT_SYSTEM = 'PROCACT_SYSTEM'
# old password hashes of the users (INCLUDE_USER)
PASSWORD_HISTORY = 'PASSWORD_HISTORY'
USER = 'USER'
# scheduler jobs, programs, schedules, ...
PROCOBJ = 'PROCOBJ'
DB_LINK = 'DB_LINK'
DEFAULT_ROLE = 'DEFAULT_ROLE'
ROLE = 'ROLE'
PUBLIC = 'PUBLIC'
# grants of the stream: on objects (the users' system grants come as OBJECT_GRANT too), of roles,
# of system privileges, on users (GRANT INHERIT PRIVILEGES ON USER "A" TO "B")
GRANT_TYPES = {'OBJECT_GRANT', 'ROLE_GRANT', 'SYSTEM_GRANT', 'ON_USER_GRANT'}
# one grant per statement, the grantee last: TO "X" or TO PUBLIC, then maybe WITH GRANT / ADMIN / HIERARCHY
# OPTION (WITH HIERARCHY OPTION WITH GRANT OPTION has two)
GRANTEE = re.compile(r'\bTO\s+(?:"([^"]+)"|(PUBLIC))(?:\s+WITH\s+\w+\s+OPTION)*\s*;\s*$', re.IGNORECASE)
# proxy users: ALTER USER "A" GRANT CONNECT THROUGH "B" [WITH ROLE ...] [AUTHENTICATION REQUIRED];
# the proxy is the one that must exist. THROUGH ENTERPRISE USERS names no database user.
PROXY = 'PROXY'
PROXY_USER = re.compile(r'\bGRANT\s+CONNECT\s+THROUGH\s+(?:"([^"]+)"|(ENTERPRISE\s+USERS))', re.IGNORECASE)

PASSWORD_HASH = re.compile(r"IDENTIFIED\s+BY\s+VALUES\s+'[^']*'", re.IGNORECASE)
NO_AUTHENTICATION = 'NO AUTHENTICATION'
# DB links come as IDENTIFIED BY VALUES ':1': a bind placeholder, not a hash (commented out by db_links_commented)
HASH_LEFT = re.compile(r"IDENTIFIED\s+BY\s+VALUES\s+'(?!:1')", re.IGNORECASE)


def other_owners_dropped(statements: list[DDLStatement], schemas: list[str]) -> list[DDLStatement]:
    """Drops what users outside the export own: SCHEMA_EXPORT includes objects others created on the
    schemas' tables (an index, a trigger). Their owner isn't created by the install, so neither can they
    be (and the phase would set CURRENT_SCHEMA to a missing user). Export their owner too to keep them."""

    exported = set(schemas) | {DATABASE_DIR}
    kept = []
    for stmt in statements:
        if stmt.schema_dir not in exported:
            on = ''
            if stmt.base_object_name:
                on = f' on {stmt.base_object_schema or stmt.schema_dir}.{stmt.base_object_name}'
            logger.warning(f'{stmt.describe()}{on}: owner not exported, dropped')
            continue
        kept.append(stmt)
    return kept


def drop_object_types(statements: list[DDLStatement], object_types: set[str]) -> list[DDLStatement]:
    kept = []
    for stmt in statements:
        if stmt.object_type in object_types:
            logger.info(f'{stmt.describe()}: dropped')
            continue
        kept.append(stmt)
    return kept


def users_without_password(statements: list[DDLStatement]) -> list[DDLStatement]:
    """CREATE USER ... IDENTIFIED BY VALUES '<hash>' -> CREATE USER ... NO AUTHENTICATION (18c+):
    a schema-only account; whoever sets up the instance gives it a password if it needs to log in."""

    result = []
    for stmt in statements:
        if stmt.object_type == USER and PASSWORD_HASH.search(stmt.ddl):
            stmt = stmt.model_copy(update={'ddl': PASSWORD_HASH.sub(NO_AUTHENTICATION, stmt.ddl)})
            logger.info(f'{stmt.describe()}: password hash replaced by {NO_AUTHENTICATION}')
        result.append(stmt)
    return result


# Jobs come as create_job(... enabled=>FALSE ...), then dbms_scheduler.enable(...) when enabled in the source
JOB_ENABLE = re.compile(r'^[ \t]*(sys\.)?dbms_scheduler\.enable\([^;]*\);[ \t]*\n?', re.IGNORECASE | re.MULTILINE)


def jobs_disabled(statements: list[DDLStatement]) -> list[DDLStatement]:
    """Jobs are created disabled: a baseline instance must not run the source's jobs."""

    result = []
    for stmt in statements:
        if stmt.object_type == PROCOBJ and JOB_ENABLE.search(stmt.ddl):
            stmt = stmt.model_copy(update={'ddl': JOB_ENABLE.sub('', stmt.ddl)})
            logger.info(f'{stmt.describe()}: created disabled')
        result.append(stmt)
    return result


def db_links_commented(statements: list[DDLStatement]) -> list[DDLStatement]:
    """DB links are written commented out: their password can't be exported, and the target they
    connect to is the source's. Created by hand where needed (code using a link stays invalid
    until then: the exporter warns about such code)."""

    result = []
    for stmt in statements:
        if stmt.object_type == DB_LINK:
            lines = ['-- not created: the password can\'t be exported; create by hand if needed']
            lines += [f'-- {line}'.rstrip() for line in stmt.ddl.splitlines()]
            stmt = stmt.model_copy(update={'ddl': '\n'.join(lines)})
            logger.info(f'{stmt.describe()}: commented out')
        result.append(stmt)
    return result


# DBMS_METADATA can write DEFAULT ROLE ALL EXCEPT NONE (seen for users once set to ALL EXCEPT <role>
# whose role was revoked later). EXCEPT takes a role list, so NONE is read as a role name and the
# statement fails; the dictionary has every granted role as a default role, i.e. ALL.
# A real ALL EXCEPT <roles> list is left as it is.
DEFAULT_ROLE_ALL_EXCEPT_NONE = re.compile(r'DEFAULT\s+ROLE\s+ALL\s+EXCEPT\s+NONE\b', re.IGNORECASE)


def default_roles_all(statements: list[DDLStatement]) -> list[DDLStatement]:
    """ALTER USER ... DEFAULT ROLE ALL EXCEPT NONE -> ALTER USER ... DEFAULT ROLE ALL"""

    result = []
    for stmt in statements:
        if stmt.object_type == DEFAULT_ROLE and DEFAULT_ROLE_ALL_EXCEPT_NONE.search(stmt.ddl):
            stmt = stmt.model_copy(update={'ddl': DEFAULT_ROLE_ALL_EXCEPT_NONE.sub('DEFAULT ROLE ALL', stmt.ddl)})
            logger.info(f'{stmt.describe()}: DEFAULT ROLE ALL EXCEPT NONE -> DEFAULT ROLE ALL')
        result.append(stmt)
    return result


def grantee(stmt: DDLStatement) -> str | None:
    """The user or role a grant (or proxy grant) needs, None when it needs none (THROUGH ENTERPRISE USERS)."""

    if stmt.object_type == PROXY:
        match = PROXY_USER.search(stmt.ddl)
        if not match:
            raise ValueError(f'{stmt.describe()}: proxy user not found in: {stmt.ddl}')
        return match.group(1)

    match = GRANTEE.search(stmt.ddl)
    if not match:
        raise ValueError(f'{stmt.describe()}: grantee not found in: {stmt.ddl}')
    return match.group(1) or PUBLIC


def grants_to_known_grantees(statements: list[DDLStatement], grantees: set[str]) -> list[DDLStatement]:
    """Drops the grants to users and roles the install doesn't create (their grant would stop it).

    grantees: the ones the target has after the install. A grant whose grantee can't be read fails
    the export rather than letting an unknown grantee through.
    """

    kept = []
    dropped: Counter = Counter()
    for stmt in statements:
        if stmt.object_type in GRANT_TYPES or stmt.object_type == PROXY:
            name = grantee(stmt)
            if name is not None and name not in grantees:
                dropped[name] += 1
                logger.debug(f'{stmt.describe()}: dropped, grantee {name} is not created: {stmt.ddl}')
                continue
        kept.append(stmt)

    for name, count in sorted(dropped.items()):
        logger.warning(f'grants to {name} dropped: {count}, not created by the install')
    return kept


# Interval partitioned tables, as Data Pump imports them (EXPORT transform): PARTITION BY RANGE (...)
# INTERVAL (...) TRANSITION ("X") (...every partition...). TRANSITION is import only (ORA-00922 in a
# plain CREATE TABLE), and the partitions after X are the ones the database created for the rows
# (SYS_P...): created again when rows arrive. The LOCAL indexes list the partitions up to X only.
TRANSITION = re.compile(r'(?<!")\s*\bTRANSITION\s*\(\s*"([^"]+)"\s*\)', re.IGNORECASE)
PARTITION_NAME = re.compile(r'\s*PARTITION\s+"([^"]+)"', re.IGNORECASE)
TABLE = 'TABLE'
# the stream's object types are spelled with spaces here (PACKAGE BODY too)
MATERIALIZED_VIEW = 'MATERIALIZED VIEW'
MATERIALIZED_VIEW_LOG = 'MATERIALIZED VIEW LOG'


def closing_paren(text: str, open_at: int) -> int:
    """Index of the ')' matching the '(' at open_at; quoted text is skipped."""

    depth = 0
    quote = None
    for i in range(open_at, len(text)):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                return i
    raise ValueError(f'no closing parenthesis for the one at {open_at}')


def split_top_level(body: str) -> list[str]:
    """Splits on the commas outside quotes and nested parentheses (subpartition lists, values)."""

    parts = []
    depth = 0
    quote = None
    start = 0
    for i, ch in enumerate(body):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        elif ch == ',' and depth == 0:
            parts.append(body[start:i])
            start = i + 1
    parts.append(body[start:])
    return parts


def partition_list(ddl: str, start: int) -> tuple[int, int]:
    """(open, close) of the partition list: the first top-level parenthesis after start whose content
    starts with PARTITION "...". Skips what can come before it: STORE IN (...), SUBPARTITION BY ... (...),
    SUBPARTITION TEMPLATE (...)."""

    quote = None
    i = start
    while i < len(ddl):
        ch = ddl[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == '(':
            close_at = closing_paren(ddl, i)
            if PARTITION_NAME.match(ddl, i + 1):
                return i, close_at
            i = close_at
        i += 1
    raise ValueError('no partition list after TRANSITION')


def without_interval_partitions(ddl: str) -> tuple[str, str, list[str], list[str]] | None:
    """(new ddl, transition partition, partitions kept, partitions dropped) for a TRANSITION table, else None."""

    match = TRANSITION.search(ddl)
    if not match:
        return None
    transition = match.group(1)
    ddl = ddl[:match.start()] + ' ' + ddl[match.end():]

    open_at, close_at = partition_list(ddl, match.start())
    entries = split_top_level(ddl[open_at + 1:close_at])

    names = []
    for entry in entries:
        name = PARTITION_NAME.match(entry)
        if not name:
            raise ValueError(f'not a partition in the list after TRANSITION ("{transition}"): {entry.strip()[:80]}')
        names.append(name.group(1))
    if transition not in names:
        raise ValueError(f'transition partition {transition} not in the partition list')

    keep = names.index(transition) + 1
    ddl = ddl[:open_at + 1] + ','.join(entries[:keep]).rstrip() + ' ' + ddl[close_at:]
    return ddl, transition, names[:keep], names[keep:]


# a partition named in a statement: LOCAL (PARTITION "X"), MODIFY PARTITION "X", a reference partitioned child's list
PARTITION_REFERENCE = re.compile(r'\bPARTITION\s+"([^"]+)"', re.IGNORECASE)
# names the database gives the partitions it creates
SYSTEM_PARTITION = re.compile(r'^SYS_P\d+$')


def interval_partitions_dropped(statements: list[DDLStatement]) -> list[DDLStatement]:
    """Interval partitioned tables without TRANSITION and without the partitions created after it.

    Fails the export when a table's partition list can't be read, or when another statement names a
    dropped partition (a LOCAL index, a reference partitioned child, a partition level ALTER): it
    would fail the install. A dropped partition with a name of its own (renamed after the database
    created it) is warned about: the database creates it again under a system name.
    """

    result = []
    # (schema, table) -> its dropped partitions, for the check below
    dropped: dict[tuple[str, str], set[str]] = {}
    fixed_tables = set()
    for stmt in statements:
        if stmt.object_type == TABLE:
            try:
                fixed = without_interval_partitions(stmt.ddl)
            except ValueError as e:
                raise ValueError(f'{stmt.describe()}: {e}') from e
            if fixed:
                ddl, transition, kept, removed = fixed
                stmt = stmt.model_copy(update={'ddl': ddl})
                fixed_tables.add(id(stmt))
                logger.info(f'{stmt.describe()}: transition {transition}, kept {len(kept)} of '
                            f'{len(kept) + len(removed)} partitions')
                named = [name for name in removed if not SYSTEM_PARTITION.match(name)]
                if named:
                    logger.warning(f'{stmt.describe()}: interval partitions with their own names dropped: '
                                   f'{", ".join(named)}')
                if removed:
                    dropped[(stmt.schema_dir, stmt.name)] = set(removed)
        result.append(stmt)

    if dropped:
        # (schema, table) -> its indexes: an ALTER INDEX names the index, not the table
        indexes: dict[tuple[str, str], set[str]] = {}
        for stmt in result:
            if stmt.object_type == 'INDEX' and stmt.base_object_name and stmt.name:
                indexes.setdefault((stmt.schema_dir, stmt.base_object_name), set()).add(stmt.name)
        for stmt in result:
            if id(stmt) in fixed_tables:
                continue
            for (schema, table), names in dropped.items():
                if not about_table(stmt, schema, table, indexes.get((schema, table), set())):
                    continue
                for name in PARTITION_REFERENCE.findall(stmt.ddl):
                    if name in names:
                        raise ValueError(f'{stmt.describe()}: names partition {name}, dropped from {schema}.{table}')
    return result


REFERENCE_PARTITIONED = re.compile(r'\bPARTITION\s+BY\s+REFERENCE\b', re.IGNORECASE)


def about_table(stmt: DDLStatement, schema: str, table: str, indexes: set[str]) -> bool:
    """Whether a statement can name the table's partitions: it's on the table or one of its indexes
    (base object or name, or the object named in its text), or it's a reference partitioned table."""

    for name in [table] + sorted(indexes):
        if stmt.schema_dir == schema and name in (stmt.base_object_name, stmt.name):
            return True
        if f'"{schema}"."{name}"' in stmt.ddl:
            return True
    return stmt.object_type == TABLE and bool(REFERENCE_PARTITIONED.search(stmt.ddl))


# A query with PL/SQL declarations (CREATE VIEW ... AS WITH FUNCTION f ...): SQL*Plus reads it as a
# PL/SQL block, which ends at a '/' line only. With the ';' DBMS_METADATA ends it with, the statement
# stays open and SQL*Plus sends the following statements with it (ORA-03405).
# (view text is kept as written: comments can sit between the words)
_GAP = r'(?:\s|--[^\n]*\n|/\*.*?\*/)+'
PLSQL_WITH = re.compile(rf'\bAS{_GAP}WITH{_GAP}(?:FUNCTION|PROCEDURE)\b', re.IGNORECASE | re.DOTALL)
PLSQL_WITH_TYPES = {'VIEW', MATERIALIZED_VIEW}
# the statement's own terminator: '/' on a line by itself, at column 1 (some come indented: '  /')
LAST_LINE_SLASH = re.compile(r'\n[ \t]*/[ \t]*$')
# a ';' before that '/': in PL/SQL mode SQL*Plus sends it to the server, which rejects it in a query
SEMICOLON_THEN_SLASH = re.compile(r';\s*\n[ \t]*/[ \t]*$')


def sqlplus_terminators(statements: list[DDLStatement]) -> list[DDLStatement]:
    """Every statement ends the way SQL*Plus needs: a query with PL/SQL declarations with a '/' line
    instead of ';', a '/' terminator at column 1."""

    result = []
    for stmt in statements:
        ddl = stmt.ddl
        if stmt.object_type in PLSQL_WITH_TYPES and PLSQL_WITH.search(ddl):
            if SEMICOLON_THEN_SLASH.search(ddl):
                ddl = SEMICOLON_THEN_SLASH.sub('\n/', ddl)
                logger.info(f'{stmt.describe()}: PL/SQL declarations, ";" before "/" removed')
            elif not LAST_LINE_SLASH.search(ddl):
                if not ddl.endswith(';'):
                    raise ValueError(f'{stmt.describe()}: PL/SQL declarations, but no ";" at the end to replace')
                ddl = ddl[:-1].rstrip() + '\n/'
                logger.info(f'{stmt.describe()}: PL/SQL declarations, ends with "/"')
        ddl = LAST_LINE_SLASH.sub('\n/', ddl)
        if ddl != stmt.ddl:
            stmt = stmt.model_copy(update={'ddl': ddl})
        result.append(stmt)
    return result


# Queue tables: Data Pump's way (DDL on the AQ$ objects, then DBMS_AQ_IMP_INTERNAL / dbms_rule_imp_obj
# calls) works only inside an import (ORA-24005). Dropped, and the queue table is created with DBMS_AQADM
# (serializer.QueueTable) where its CREATE TABLE was: after its payload type, before code and grants.
AQ_IMPORT = re.compile(r'\bDBMS_AQ_IMP_INTERNAL\b', re.IGNORECASE)
RULE_IMPORT = re.compile(r'\bDBMS_RULE_IMP_OBJ\b', re.IGNORECASE)
PROCEDURAL_TYPES = {'PROCACT_INSTANCE', 'PROCDEPOBJ', 'PROCOBJ', 'PROCACT_SCHEMA'}
# grants on the queue table's objects are kept: create_queue_table creates the objects they name
KEPT_ON_AQ_OBJECTS = {'OBJECT_GRANT'}
# what create_queue_table makes on its objects besides the named ones: system named constraints, comments
SYSTEM_CONSTRAINT = re.compile(r'^SYS_C\d+$')
IDENTIFIER = re.compile(r'[A-Z0-9_$#]+', re.IGNORECASE)


def aq_names(queue_table: QueueTable) -> re.Pattern:
    """The names of the objects a queue table brings: QT, AQ$QT, AQ$QT_S, AQ$_QT_E, ... Exact, so a
    queue table named QT2 isn't taken for QT."""
    name = re.escape(queue_table.name)
    return re.compile(rf'^(?:{name}|AQ\$_?{name}(?:_[A-Z0-9]+)?)$')


def queue_names(queue_table: QueueTable) -> re.Pattern:
    """Its queues and their rule sets (<queue>_N, <queue>_R): named in import calls only."""
    names = [rf'{re.escape(queue.name)}(?:_[NR])?' for queue in queue_table.queues] or ['(?!)']
    return re.compile(rf'^(?:{"|".join(names)})$')


def made_by_aq(stmt: DDLStatement, objects: re.Pattern) -> bool:
    """Whether DBMS_AQADM creates it with the queue table: its AQ$ objects (by name), their system named
    constraints, comments, the import calls."""

    if stmt.object_type in PROCEDURAL_TYPES or stmt.object_type == 'COMMENT':
        return True
    if stmt.name and objects.match(stmt.name):
        return True
    return stmt.object_type == 'CONSTRAINT' and bool(stmt.name and SYSTEM_CONSTRAINT.match(stmt.name))


def queue_tables_created(statements: list[DDLStatement], queue_tables: list[QueueTable]) -> list[DDLStatement]:
    """Statements of the queue tables' import dropped, each queue table created by its DBMS_AQADM block.

    Fails the export when a queue table can't be created as in the source (QueueTable.problems), when
    its CREATE TABLE isn't in the stream, or when a queue / rule import call names no known queue table.
    What else is on the queue table's objects (a trigger, an index of the user's own) is dropped with a warning.
    """

    problems = []
    for queue_table in queue_tables:
        for problem in queue_table.problems():
            problems.append(f'{queue_table.owner}.{queue_table.name}: {problem}')
    if problems:
        raise ValueError(f'queue tables not handled: {"; ".join(problems)}')

    patterns = [(queue_table, aq_names(queue_table), queue_names(queue_table)) for queue_table in queue_tables]

    def owner_of(stmt: DDLStatement) -> QueueTable | None:
        """The queue table a statement is about: by its name or base object (parse items), and for an
        import call also by the names in its text."""
        procedural = stmt.object_type in PROCEDURAL_TYPES
        for queue_table, objects, queues in patterns:
            if stmt.schema_dir != queue_table.owner:
                continue
            for name in (stmt.name, stmt.base_object_name):
                if name and (objects.match(name) or (procedural and queues.match(name))):
                    return queue_table
        if procedural:
            words = {word.upper() for word in IDENTIFIER.findall(stmt.ddl)}
            for queue_table, objects, queues in patterns:
                if any(objects.match(word) or queues.match(word) for word in words):
                    return queue_table
        return None

    result = []
    dropped: Counter = Counter()
    created = set()
    for stmt in statements:
        procedural = stmt.object_type in PROCEDURAL_TYPES
        if procedural and not (AQ_IMPORT.search(stmt.ddl) or RULE_IMPORT.search(stmt.ddl)):
            result.append(stmt)
            continue
        queue_table = owner_of(stmt)
        if queue_table is None:
            if procedural:
                # both run only inside an import: kept, it would stop the install
                raise ValueError(f'{stmt.describe()}: queue / rule import call for no known queue table')
            result.append(stmt)
            continue

        key = (queue_table.owner, queue_table.name)
        if stmt.object_type == TABLE and stmt.name == queue_table.name:
            result.append(queue_table.to_statement())
            created.add(key)
        elif stmt.object_type in KEPT_ON_AQ_OBJECTS:
            result.append(stmt)
        else:
            if not made_by_aq(stmt, aq_names(queue_table)):
                # a trigger, an index, ... of the user's own: DDL on the AQ objects can't run outside an import
                logger.warning(f'{stmt.describe()}: on queue table {queue_table.name}, not created by DBMS_AQADM: dropped')
            dropped[key] += 1
            logger.debug(f'{stmt.describe()}: dropped, part of queue table {queue_table.name}')

    for queue_table in queue_tables:
        key = (queue_table.owner, queue_table.name)
        if key not in created:
            raise ValueError(f'queue table {queue_table.owner}.{queue_table.name}: no CREATE TABLE in the stream')
        logger.info(f'queue table {queue_table.owner}.{queue_table.name}: created with DBMS_AQADM '
                    f'({len(queue_table.queues)} queues, {len(queue_table.subscribers)} subscribers), '
                    f'{dropped[key]} statements of its import dropped')
    return result


# A GRANT on a view compiles it, and a view (created FORCE) can't compile yet when its owner still
# lacks a grant on another schema's view that comes later in the stream (ORA-04063). Such a grant is
# deferred: it doesn't stop the install, and VIEW_GRANT_RETRY, the stream's last statement (before the
# recompile, which then sees every grant), grants every view grant again until nothing changes. A view
# still invalid then (it uses a skipped grant, a database link not created) is reported, not granted;
# any other error fails the install.
VIEW_GRANT_RETRY = 'VIEW_GRANT_RETRY'


def deferred_grant(grant: str) -> str:
    """A grant on a view: skipped on ORA-04063 (view has errors) with a message, anything else stops the install."""
    return ("begin\n"
            f"  execute immediate {sql_literal(grant)};\n"
            "exception\n"
            "  when others then\n"
            "    if sqlcode = -4063 then\n"
            f"      dbms_output.put_line({sql_literal('deferred: ' + grant)});\n"
            "    else\n"
            "      raise;\n"
            "    end if;\n"
            "end;\n"
            "/")


def view_grant_retry(grants: list[str]) -> str:
    """Grants every view grant in passes until a pass grants nothing new (GRANT is idempotent).
    What's left on ORA-04063 (the view has errors) is printed as not granted; anything else raises."""

    items = ',\n    '.join(sql_literal(grant) for grant in grants)
    return ("declare\n"
            "  type t_grants is table of varchar2(4000);\n"
            f"  l_grants  t_grants := t_grants(\n    {items});\n"
            "  l_granted pls_integer;\n"
            "  l_left    pls_integer;\n"
            "  l_failed  pls_integer;\n"
            "  l_invalid varchar2(32767);\n"
            "  l_errors  varchar2(32767);\n"
            "begin\n"
            "  loop\n"
            "    l_granted := 0;\n"
            "    l_left := 0;\n"
            "    l_failed := 0;\n"
            "    l_invalid := null;\n"
            "    l_errors := null;\n"
            "    for i in 1 .. l_grants.count loop\n"
            "      if l_grants(i) is not null then\n"
            "        begin\n"
            "          execute immediate l_grants(i);\n"
            "          l_grants(i) := null;\n"
            "          l_granted := l_granted + 1;\n"
            "        exception\n"
            "          when others then\n"
            "            l_left := l_left + 1;\n"
            "            if sqlcode = -4063 then\n"
            "              l_invalid := substr(l_invalid || chr(10) || '  ' || l_grants(i), 1, 32000);\n"
            "            else\n"
            "              l_failed := l_failed + 1;\n"
            "              l_errors := substr(l_errors || chr(10) || l_grants(i) || ': ' || sqlerrm, 1, 32000);\n"
            "            end if;\n"
            "        end;\n"
            "      end if;\n"
            "    end loop;\n"
            "    dbms_output.put_line('view grants: ' || l_granted || ' granted, ' || l_left || ' left');\n"
            "    exit when l_left = 0 or l_granted = 0;\n"
            "  end loop;\n"
            "  if l_invalid is not null then\n"
            "    dbms_output.put_line('not granted, view invalid:' || l_invalid);\n"
            "  end if;\n"
            "  if l_failed > 0 then\n"
            "    dbms_output.put_line('view grants failed:' || l_errors);\n"
            "    raise_application_error(-20001, l_failed || ' view grants failed:' || substr(l_errors, 1, 1900));\n"
            "  end if;\n"
            "end;\n"
            "/")


def view_grants_deferred(statements: list[DDLStatement]) -> list[DDLStatement]:
    """Grants on the stream's views deferred, and the retry of all of them as the last statement.
    Views are known from the stream's own CREATE VIEW statements."""

    views = set()
    for stmt in statements:
        if stmt.object_type == 'VIEW':
            views.add((stmt.schema_dir, stmt.name))

    result = []
    grants = []
    for stmt in statements:
        if stmt.object_type == 'OBJECT_GRANT' and (stmt.base_object_schema, stmt.base_object_name) in views:
            grant = stmt.ddl.strip().rstrip(';').rstrip()
            grants.append(grant)
            stmt = stmt.model_copy(update={'ddl': deferred_grant(grant)})
        result.append(stmt)

    if grants:
        result.append(DDLStatement(object_type=VIEW_GRANT_RETRY, name='VIEWS', ddl=view_grant_retry(grants)))
        logger.info(f'grants on views: {len(grants)}, retried after the recompile')
    return result


PREBUILT = re.compile(r'\bON\s+PREBUILT\s+TABLE\b', re.IGNORECASE)
BUILD = re.compile(r'(?<!")\bBUILD\s+(?:IMMEDIATE|DEFERRED)\b', re.IGNORECASE)
REFRESH_CLAUSE = re.compile(r'(?<!")\b(?:NEVER\s+REFRESH|REFRESH)\b', re.IGNORECASE)
OBJECT_MVIEW = re.compile(r'\s*OF\b', re.IGNORECASE)
DEFAULT_COLLATION = re.compile(r'(?<!")\bDEFAULT\s+COLLATION\s+(?:"[^"]+"|\w+)', re.IGNORECASE)
# the query starts at the first AS after the refresh clause
QUERY_START = re.compile(r'(?<!")\bAS\b', re.IGNORECASE)
WITH_ROWID = re.compile(r'\bWITH\s+ROWID\b', re.IGNORECASE)
LOG_ON = re.compile(r'^\s*CREATE\s+MATERIALIZED\s+VIEW\s+LOG\s+ON\s+"([^"]+)"\."([^"]+)"', re.IGNORECASE)


def on_prebuilt_table(stmt: DDLStatement) -> str:
    """The mview attached to its container table instead of creating it: the physical attributes,
    BUILD and USING INDEX (between the column list and the refresh clause) become ON PREBUILT TABLE.
    The refresh, query rewrite clauses and the query stay."""

    header = re.compile(rf'^\s*CREATE\s+MATERIALIZED\s+VIEW\s+"{re.escape(stmt.schema_dir)}"\."{re.escape(stmt.name)}"',
                        re.IGNORECASE)
    match = header.match(stmt.ddl)
    if not match:
        raise ValueError(f'{stmt.describe()}: unexpected start of the statement')
    end = match.end()
    if OBJECT_MVIEW.match(stmt.ddl, end):
        raise ValueError(f'{stmt.describe()}: object materialized views (OF <type>) are not handled')
    gap = len(stmt.ddl[end:]) - len(stmt.ddl[end:].lstrip())
    if stmt.ddl[end + gap:end + gap + 1] == '(':
        end = closing_paren(stmt.ddl, end + gap) + 1

    build = BUILD.search(stmt.ddl, end)
    if not build:
        raise ValueError(f'{stmt.describe()}: no BUILD clause')
    refresh = REFRESH_CLAUSE.search(stmt.ddl, build.end())
    if not refresh:
        raise ValueError(f'{stmt.describe()}: no refresh clause after BUILD')
    query = QUERY_START.search(stmt.ddl, refresh.start())
    refresh_clause = stmt.ddl[refresh.start():query.start() if query else len(stmt.ddl)]
    # its container has the hidden M_ROW$$ column, which the query doesn't produce: not checked yet
    # whether ON PREBUILT TABLE takes it
    if WITH_ROWID.search(refresh_clause):
        raise ValueError(f'{stmt.describe()}: ROWID materialized views are not handled')

    # the collation goes before ON PREBUILT TABLE, like on the source; the rest of the cut text is physical
    collation = DEFAULT_COLLATION.search(stmt.ddl[end:refresh.start()])
    kept = f'\n  {collation.group(0)}' if collation else ''
    return stmt.ddl[:end] + kept + '\n  ON PREBUILT TABLE WITHOUT REDUCED PRECISION\n  ' + stmt.ddl[refresh.start():]


def mviews_prebuilt(statements: list[DDLStatement]) -> list[DDLStatement]:
    """SCHEMA_EXPORT writes an mview's container as a TABLE (with its indexes, grants and comments)
    and the mview as BUILD IMMEDIATE, which would create the container again (ORA-00955): the mview
    is written ON PREBUILT TABLE instead. Its logs go right before the first mview: a fast refresh
    needs them when the mview is created (ORA-23413), and they only need their base tables."""

    first_mview = None
    for i, stmt in enumerate(statements):
        if stmt.object_type == MATERIALIZED_VIEW:
            first_mview = i
            break
    if first_mview is None:
        return statements

    # the logs from the first mview on move before it; the ones before it stay
    before = statements[:first_mview]
    logs = []
    rest = []
    for stmt in statements[first_mview:]:
        if stmt.object_type == MATERIALIZED_VIEW_LOG:
            logs.append(stmt)
        else:
            rest.append(stmt)

    tables = set()
    for stmt in before:
        if stmt.object_type == TABLE:
            tables.add((stmt.schema_dir, stmt.name))
    for log in logs:
        match = LOG_ON.match(log.ddl)
        if not match:
            raise ValueError(f'{log.describe()}: unexpected start of the statement')
        if (match.group(1), match.group(2)) not in tables:
            raise ValueError(f'{log.describe()}: its table {match.group(1)}.{match.group(2)} comes after the first '
                             f'materialized view, the log can\'t move before it')

    result = before + logs
    for stmt in rest:
        if stmt.object_type == TABLE:
            tables.add((stmt.schema_dir, stmt.name))
        elif stmt.object_type == MATERIALIZED_VIEW:
            if (stmt.schema_dir, stmt.name) not in tables:
                raise ValueError(f'{stmt.describe()}: no container table before it')
            if not PREBUILT.search(stmt.ddl):
                stmt = stmt.model_copy(update={'ddl': on_prebuilt_table(stmt)})
                logger.info(f'{stmt.describe()}: on prebuilt table')
        result.append(stmt)
    return result


def check_no_password_hashes(statements: list[DDLStatement]):
    """Safety net: a hash in a statement no rule handles fails the export, nothing is written."""

    leaks = [stmt.describe() for stmt in statements if HASH_LEFT.search(stmt.ddl)]
    if leaks:
        raise ValueError(f'password hash left in: {", ".join(leaks)}')


def known_grantees(statements: list[DDLStatement], oracle_maintained: set[str]) -> set[str]:
    """Who exists after the install: the users and roles it creates, PUBLIC, Oracle's own users and roles."""

    grantees = {PUBLIC} | oracle_maintained
    for stmt in statements:
        if stmt.object_type in (USER, ROLE):
            grantees.add(stmt.name)
    return grantees


def postprocess(statements: list[DDLStatement], schemas: list[str], oracle_maintained: set[str],
                queue_tables: list[QueueTable] | None = None) -> list[DDLStatement]:
    # first: PROCACT_SYSTEM has no schema, other_owners_dropped would warn about it
    statements = drop_object_types(statements, {PROCACT_SYSTEM, PASSWORD_HISTORY})
    statements = other_owners_dropped(statements, schemas)
    statements = users_without_password(statements)
    statements = jobs_disabled(statements)
    statements = db_links_commented(statements)
    statements = default_roles_all(statements)
    statements = interval_partitions_dropped(statements)
    statements = queue_tables_created(statements, queue_tables or [])
    statements = mviews_prebuilt(statements)
    statements = sqlplus_terminators(statements)
    statements = grants_to_known_grantees(statements, known_grantees(statements, oracle_maintained))
    # last: the grants it wraps must be plain GRANTs for the rules above
    statements = view_grants_deferred(statements)
    check_no_password_hashes(statements)
    return statements
