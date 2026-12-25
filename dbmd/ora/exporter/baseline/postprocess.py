"""Rules applied to the fetched statements before anything is written.

Each rule takes the statements and returns new ones (DDLStatement is frozen); every statement
a rule drops or changes is logged. check_no_password_hashes runs last and fails the export
instead of writing a hash.
"""

import logging
import re
from collections import Counter

from .serializer import DDLStatement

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
    # dropped partition -> its table, for the check below
    dropped: dict[str, str] = {}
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
                for name in removed:
                    dropped[name] = stmt.describe()
        result.append(stmt)

    if dropped:
        for stmt in result:
            if id(stmt) in fixed_tables:
                continue
            for name in PARTITION_REFERENCE.findall(stmt.ddl):
                if name in dropped:
                    raise ValueError(f'{stmt.describe()}: names partition {name}, dropped from {dropped[name]}')
    return result


# A query with PL/SQL declarations (CREATE VIEW ... AS WITH FUNCTION f ...): SQL*Plus reads it as a
# PL/SQL block, which ends at a '/' line only. With the ';' DBMS_METADATA ends it with, the statement
# stays open and SQL*Plus sends the following statements with it (ORA-03405).
# (view text is kept as written: comments can sit between the words)
_GAP = r'(?:\s|--[^\n]*\n|/\*.*?\*/)+'
PLSQL_WITH = re.compile(rf'\bAS{_GAP}WITH{_GAP}(?:FUNCTION|PROCEDURE)\b', re.IGNORECASE | re.DOTALL)
PLSQL_WITH_TYPES = {'VIEW', 'MATERIALIZED_VIEW'}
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


def postprocess(statements: list[DDLStatement], oracle_maintained: set[str]) -> list[DDLStatement]:
    statements = drop_object_types(statements, {PROCACT_SYSTEM, PASSWORD_HISTORY})
    statements = users_without_password(statements)
    statements = jobs_disabled(statements)
    statements = db_links_commented(statements)
    statements = default_roles_all(statements)
    statements = interval_partitions_dropped(statements)
    statements = sqlplus_terminators(statements)
    statements = grants_to_known_grantees(statements, known_grantees(statements, oracle_maintained))
    check_no_password_hashes(statements)
    return statements
