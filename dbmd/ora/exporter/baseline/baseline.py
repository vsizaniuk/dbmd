import asyncio
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field

from dbmd.ora.exporter.sql import connect

from . import sql
from .postprocess import USER, postprocess
from .serializer import DDLStatement, DATABASE_DIR, QueueTable, ReceivedGrant, Role, Tablespace

logger = logging.getLogger(__name__)

DEFAULT_OUT = os.path.join('.', 'baseline')
# characters kept in an instance folder name, the rest become '_'
UNSAFE_IN_NAME = re.compile(r'[^A-Za-z0-9_.-]+')
INSTALL_FILE = 'install.sql'
# files this exporter writes into a schema dir: only these are removed before a new run
# (numbered from 001; past 999 the number gets a 4th digit)
PHASE_FILE = re.compile(r'^\d{3,}_[a-z0-9_]+\.sql$')
# install.sql prints this before each phase file it runs, so a failing file is named in the output
PROGRESS = 'prompt == '


@dataclass
class Phase:
    """A run of statements of one object type and one schema in Oracle's stream.

    A new phase starts wherever the object type or the schema changes, so installing the phases
    in order is exactly Oracle's order, across schemas too (a type of one schema can sit between
    two types of another that depend on it).
    """
    number: int
    object_type: str
    schema: str
    statements: list[DDLStatement] = field(default_factory=list)

    @classmethod
    def split(cls, statements: list[DDLStatement]) -> list['Phase']:
        phases: list[Phase] = []
        for stmt in statements:
            last = phases[-1] if phases else None
            if last is None or (last.object_type, last.schema) != (stmt.object_type, stmt.schema_dir):
                phases.append(cls(number=len(phases) + 1, object_type=stmt.object_type, schema=stmt.schema_dir))
            phases[-1].statements.append(stmt)
        return phases

    def file_name(self) -> str:
        slug = re.sub(r'[^a-z0-9]+', '_', self.object_type.lower()).strip('_') or 'unknown'
        return f'{self.number:03d}_{slug}.sql'

    def path(self) -> str:
        """Relative to the output dir: <SCHEMA>/<NNN>_<object type>.sql"""
        return f'{self.schema}/{self.file_name()}'

    def render(self) -> str:
        """A header, then the statements separated by a blank line.

        A schema's phase starts by making that schema the current one: scheduler and queue calls
        (create_job('"JOB"', ...), IMPORT_QUEUE_TABLE('TAB', ...)) name their objects without a schema,
        as Data Pump import sets the current schema. Without it, they'd be created in the installing
        user's schema. Database level phases (DATABASE_DIR) name everything themselves.
        """

        header = f'-- {self.schema}: {self.object_type} (phase {self.number:03d})\n'
        if self.schema != DATABASE_DIR:
            header += f'\nALTER SESSION SET CURRENT_SCHEMA = "{self.schema}";\n'
        body = '\n\n'.join(stmt.ddl for stmt in self.statements)
        return f'{header}\n{body}\n'


class BaselineExporter:
    """Install scripts for the schemas, from one DBMS_METADATA SCHEMA_EXPORT handle.

    Output (out defaults to ./baseline), one folder per source instance:
      <out>/<instance>/<SCHEMA>/<NNN>_<object type>.sql   one file per schema per phase
      <out>/<instance>/install.sql                        runs them in Oracle's order
    instance: given, or <host>_<database>[_<container>] of the source (see instance_name).
    Everything is fetched before anything is written: a failed fetch leaves the previous output as it is.
    """

    def __init__(self, schemas: list[str], out: str = DEFAULT_OUT, instance: str | None = None):
        if not schemas:
            raise ValueError('no schemas given')
        self.schemas = schemas
        self.out = out
        # the folder under out; read from the source by fetch when not given
        self.instance = self.folder_name(instance) if instance is not None else None
        self.pool = connect()
        # the CLI exits non-zero when this is not empty (see cli.run)
        self.failed: list[str] = []
        # Oracle's own users and roles on the source, read by fetch: grants to them are kept
        self.oracle_maintained: set[str] = set()
        # the schemas' queue tables, read by fetch: created with DBMS_AQADM (see postprocess)
        self.queue_tables: list[QueueTable] = []

    def fetch(self) -> list[DDLStatement]:
        """The tablespaces the schemas use, the roles they need, then the SCHEMA_EXPORT stream.

        The connection is held for the whole fetch: the DBMS_METADATA handle lives in its session.

        After an error it is dropped, not released: the fetch may have stopped mid way, and the handle
        may be left open if closing it failed too.
        """

        conn = self.pool.acquire()
        try:
            if self.instance is None:
                self.instance = self.instance_name(*sql.get_instance(conn))
            tablespaces = [Tablespace.from_row(row) for row in sql.get_tablespaces(conn, self.schemas)]
            role_rows = sql.get_roles(conn, self.schemas)
            role_privileges = sql.get_role_privileges(conn, [row[0] for row in role_rows])
            received_rows = sql.get_received_grants(conn, self.schemas + [row[0] for row in role_rows], self.schemas)
            link_dependencies = sql.get_link_dependencies(conn, self.schemas)
            self.oracle_maintained = sql.get_oracle_maintained(conn)
            self.queue_tables = QueueTable.from_rows(*sql.get_queue_tables(conn, self.schemas))
            statements = [DDLStatement.from_row(row) for row in sql.fetch_schemas(conn, self.schemas)]
        except Exception:
            self.pool.drop(conn)
            raise
        self.pool.release(conn)

        for owner, object_type, name, db_link in link_dependencies:
            # code / views: invalid after the install; a materialized view fails, which stops the install
            logger.warning(f'{owner} {object_type} {name}: uses DB link {db_link}, which is not created: '
                           f'{"fails the install" if object_type == "MATERIALIZED VIEW" else "invalid after the install"}')

        for tablespace in tablespaces:
            for warning in tablespace.warnings():
                logger.warning(f'tablespace {tablespace.name}: {warning}')

        roles = Role.from_rows(role_rows, role_privileges)
        protected = [role.name for role in roles if role.password_protected]
        if protected:
            # created without its password, the role would be enabled for whoever is granted it
            raise ValueError(f'password protected roles, their password can\'t be exported: {", ".join(protected)}')
        common = [role.name for role in roles if role.common]
        if common:
            # CREATE ROLE C##... fails in a PDB (ORA-65096): they're created in the CDB root, by its DBA
            raise ValueError(f'common roles, not created by a PDB install: {", ".join(common)}')
        logger.info(f'roles: {len(roles)}')
        received = self.received_grants(received_rows)

        # tablespaces first: users, quotas and segments need them
        result = [tablespace.to_statement() for tablespace in tablespaces]
        # then the roles, before any grant to them: every CREATE ROLE, then what the roles get
        # (a role can be granted another one created here)
        for role in roles:
            result.append(role.create_statement())
        for role in roles:
            result += role.role_grant_statements()
        for role in roles:
            result += role.system_grant_statements()

        if not received:
            return result + statements
        at = self.after_users(statements)
        return result + statements[:at] + received + statements[at:]

    @staticmethod
    def after_users(statements: list[DDLStatement]) -> int:
        """Where the grants on other owners' objects go: after the stream's last CREATE USER (their
        grantees exist), before any schema object (which may need them). Fails the export when a schema
        object comes before a CREATE USER: there's no such place then."""

        last_user = -1
        first_schema = len(statements)
        for i, stmt in enumerate(statements):
            if stmt.object_type == 'USER':
                last_user = i
            elif stmt.schema_dir != DATABASE_DIR and first_schema == len(statements):
                first_schema = i
        if last_user > first_schema:
            raise ValueError(f'{statements[first_schema].describe()} comes before {statements[last_user].describe()}: '
                             f'no place for the grants on other owners\' objects')
        # the users' own DATABASE_DIR statements (grants, default roles, quotas) stay right after them
        return first_schema

    @staticmethod
    def received_grants(rows: list[tuple]) -> list[DDLStatement]:
        """The grants on other owners' objects to write; the ones skipped are logged per grantee and reason."""

        written = []
        skipped: Counter = Counter()
        for row in rows:
            grant = ReceivedGrant.from_row(row)
            reason = grant.skip_reason()
            if reason:
                skipped[(grant.grantee, reason)] += 1
                logger.debug(f'received grant {grant.describe()}: skipped, {reason}')
                continue
            written.append(grant.to_statement())

        for (grantee, reason), count in sorted(skipped.items()):
            logger.warning(f'{grantee}: {count} grants on objects of other owners skipped: {reason}')
        logger.info(f'grants on objects of other owners: {len(written)}')
        return written

    def log_counts(self, statements: list[DDLStatement]) -> list[str]:
        """Logs the statements per schema and object type; returns the schemas asked for that have none.

        A user without objects (a grantee, an application account) is not empty: its own statements
        (CREATE USER, its grants, default role, quotas) have no schema and go to DATABASE_DIR, but its
        CREATE USER names it.
        """

        # schema -> object type -> number of statements
        counts: dict[str, Counter] = {schema: Counter() for schema in self.schemas}
        users = set()
        for stmt in statements:
            counts.setdefault(stmt.schema_dir, Counter())[stmt.object_type] += 1
            if stmt.object_type == USER:
                users.add(stmt.name)

        for schema, type_counts in counts.items():
            if schema not in self.schemas and schema != DATABASE_DIR:
                logger.warning(f'{schema}: statements of a schema not asked for')

            if not type_counts:
                if schema in users:
                    logger.info(f'{schema}: user only, no objects')
                else:
                    logger.warning(f'{schema}: nothing fetched (schema missing, or not visible to this user?)')
                continue

            summary = ', '.join(f'{object_type} {count}' for object_type, count in sorted(type_counts.items()))
            logger.info(f'{schema}: {type_counts.total()} statements: {summary}')

        return [schema for schema in self.schemas if not counts[schema] and schema not in users]

    def check_phase_schemas(self, phases: list[Phase]):
        """Every phase is of an exported schema or DATABASE_DIR: install.sql never makes a user it
        doesn't create the current schema (postprocess.other_owners_dropped sees to it)."""

        unknown = sorted({phase.schema for phase in phases} - set(self.schemas) - {DATABASE_DIR})
        if unknown:
            raise ValueError(f'phases of schemas not exported: {", ".join(unknown)}')

    @staticmethod
    def folder_name(name: str) -> str:
        """name as one folder right under out: no separators, never out itself or its parent."""

        folder = UNSAFE_IN_NAME.sub('_', name.strip())
        if folder in ('', '.', '..'):
            raise ValueError(f'not usable as the instance folder: "{name}", pass --instance')
        return folder

    @classmethod
    def instance_name(cls, host: str | None, db_name: str | None, con_name: str | None) -> str:
        """<host>_<database>, plus _<container> when it differs (a pluggable database).
        On RAC or after a Data Guard switchover the host is the node that served the session:
        pass --instance there to keep one folder per database."""

        parts = [host, db_name]
        if con_name and con_name != db_name:
            parts.append(con_name)
        return cls.folder_name('_'.join(part for part in parts if part))

    @property
    def target(self) -> str:
        """The folder written: out/instance (instance set by fetch, if not given)."""
        return os.path.join(self.out, self.instance)

    def clear(self, schema_dirs: set[str]):
        """Removes what a previous run wrote: install.sql and the phase files, nothing else."""

        install = os.path.join(self.target, INSTALL_FILE)
        if os.path.isfile(install):
            os.remove(install)

        for schema in schema_dirs:
            path = os.path.join(self.target, schema)
            if not os.path.isdir(path):
                continue
            for name in os.listdir(path):
                if PHASE_FILE.match(name):
                    os.remove(os.path.join(path, name))

    def render_install(self, phases: list[Phase]) -> str:
        """install.sql: the phase files in Oracle's order, then the recompile."""

        lines = [
            '-- Installs the baseline: the phase files in Oracle\'s order, then recompiles invalid code.',
            f'-- Schemas: {", ".join(self.schemas)}',
            '',
            'set define off',
            # messages of the guarded statements (grants on objects the target may not have)
            'set serveroutput on',
            # a blank line inside a statement (view text, comments) must not end it
            'set sqlblanklines on',
            # a line holding only '.' inside a statement (PL/SQL, view text) must not end it
            'set blockterminator off',
            'whenever sqlerror exit failure rollback',
            '',
        ]
        for phase in phases:
            lines.append(f'{PROGRESS}{phase.path()}')
            lines.append(f'@@{phase.path()}')
        lines += [
            '',
            f'{PROGRESS}recompile',
            # views (FORCE) and PL/SQL can be created invalid when what they use comes later
            'whenever sqlerror continue',
        ]
        # only the schemas with objects: a user without any has nothing to compile
        schemas_with_phases = {phase.schema for phase in phases}
        for schema in self.schemas:
            if schema in schemas_with_phases:
                lines.append(f"exec dbms_utility.compile_schema(schema => '{schema}', compile_all => false)")
        # a log that doesn't end with it: the install stopped early
        lines.append(f'{PROGRESS}done')

        return '\n'.join(lines) + '\n'

    def write(self, phases: list[Phase]):
        schema_dirs = set(self.schemas) | {phase.schema for phase in phases}
        self.clear(schema_dirs)

        for phase in phases:
            os.makedirs(os.path.join(self.target, phase.schema), exist_ok=True)
            with open(os.path.join(self.target, phase.path()), 'w', encoding='utf-8', newline='\n') as f:
                f.write(phase.render())

        os.makedirs(self.target, exist_ok=True)
        with open(os.path.join(self.target, INSTALL_FILE), 'w', encoding='utf-8', newline='\n') as f:
            f.write(self.render_install(phases))

    async def export(self):
        """A failure is logged and remembered (self.failed), not raised: same contract as the md orchestrator."""

        logger.info(f'Starting baseline export for schemas: {", ".join(self.schemas)}')
        try:
            statements = await asyncio.to_thread(self.fetch)
            empty = self.log_counts(statements)  # as fetched, before the rules drop anything
            if empty:
                # a typo, a lowercase name, or no privileges: not a baseline to write
                raise ValueError(f'nothing fetched for: {", ".join(empty)}')
            statements = postprocess(statements, self.schemas, self.oracle_maintained, self.queue_tables)
            phases = Phase.split(statements)
            self.check_phase_schemas(phases)
            await asyncio.to_thread(self.write, phases)
        except Exception as e:
            logger.error(f'Baseline export failed: {e}', exc_info=True)
            self.failed.append('baseline')
            return

        logger.info(f'Baseline export complete: {len(statements)} statements, {len(phases)} phases, '
                    f'written to {self.target}')
