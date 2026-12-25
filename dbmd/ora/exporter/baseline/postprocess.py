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
    statements = grants_to_known_grantees(statements, known_grantees(statements, oracle_maintained))
    check_no_password_hashes(statements)
    return statements
