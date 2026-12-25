import re
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

# database level statements (tablespaces, users, system / role grants, quotas): no schema of their own
DATABASE_DIR = '_DATABASE'

# Statements SCHEMA_EXPORT sends without SCHEMA / BASE_OBJECT_* parse items (none for comments,
# even when asked for them by type): the names come from the start of the statement instead.
# COMMENT ON COLUMN "S"."T"."C" / COMMENT ON TABLE "S"."T": the object is the table / view.
COMMENT_TARGET = re.compile(r'^COMMENT\s+ON\s+(?:TABLE|COLUMN|MATERIALIZED\s+VIEW|OPERATOR|INDEXTYPE|MINING\s+MODEL)'
                            r'\s+"([^"]+)"\."([^"]+)"', re.IGNORECASE)
# ALTER INDEX "S"."I" RENAME TO ...: the index itself
ALTER_INDEX = re.compile(r'^ALTER\s+INDEX\s+"([^"]+)"\."([^"]+)"', re.IGNORECASE)


class DDLStatement(BaseModel):
    """One DDL statement of the schema, with its parse items."""

    model_config = ConfigDict(frozen=True)

    object_type: str                       # TABLE, INDEX, CONSTRAINT, OBJECT_GRANT, PROCACT_SYSTEM, ...
    db_schema: str | None = None
    name: str | None = None
    base_object_name: str | None = None    # the owner object (the table of an index, constraint, comment, ...)
    base_object_schema: str | None = None
    ddl: str

    @property
    def schema_dir(self) -> str:
        """The output dir of the statement: its schema, else its object's schema (grants; comments, see from_row),
        else DATABASE_DIR (users, system grants, quotas, tablespaces)."""
        return self.db_schema or self.base_object_schema or DATABASE_DIR

    def describe(self) -> str:
        """For logs: schema dir, object type and name, e.g. 'APP CONSTRAINT FK_ORDER'."""
        return f'{self.schema_dir} {self.object_type} {self.name or ""}'.rstrip()

    @classmethod
    def from_row(cls, row: tuple[str, list[tuple[str, str]]]) -> 'DDLStatement':
        """row: (ddl text, [(parse item, value)]) as sql.fetch_schema yields it."""

        text, parsed_items = row
        items = dict(parsed_items)
        ddl = text.strip()

        db_schema, name = items.get('SCHEMA'), items.get('NAME')
        base_object_schema, base_object_name = items.get('BASE_OBJECT_SCHEMA'), items.get('BASE_OBJECT_NAME')

        if not (db_schema or base_object_schema):
            if comment_target := COMMENT_TARGET.match(ddl):
                base_object_schema, base_object_name = comment_target.groups()
            elif alter_index := ALTER_INDEX.match(ddl):
                db_schema, name = alter_index.groups()

        return cls(object_type=items.get('OBJECT_TYPE', ''),
                   db_schema=db_schema,
                   name=name,
                   base_object_name=base_object_name,
                   base_object_schema=base_object_schema,
                   ddl=ddl)


class Tablespace(BaseModel):
    """A tablespace the schemas use, with the settings that can be copied to another instance.

    Created only where missing on the target (see render). Not copied: datafiles (paths and sizes
    are the source's: Oracle-managed files instead, so the target needs db_create_file_dest), encryption (needs a keystore on the target), compression
    other than BASIC / ADVANCED (Exadata only).
    """

    model_config = ConfigDict(frozen=True)

    name: str
    contents: str                    # PERMANENT, TEMPORARY (UNDO ones are not exported)
    bigfile: bool
    block_size: int
    db_block_size: int
    uniform_size: int | None = None  # UNIFORM extents of this size, else AUTOALLOCATE
    segment_space_auto: bool = True
    logging: bool = True
    force_logging: bool = False
    compress_for: str | None = None  # BASIC, ADVANCED, ... when default table compression is enabled
    encrypted: bool = False

    # datafiles: small, growing as needed
    FILE_SIZE: ClassVar[str] = 'SIZE 100M AUTOEXTEND ON NEXT 100M MAXSIZE UNLIMITED'
    COMPRESSION: ClassVar[dict[str, str]] = {'BASIC': 'ROW STORE COMPRESS BASIC',
                                             'ADVANCED': 'ROW STORE COMPRESS ADVANCED',
                                             'OLTP': 'ROW STORE COMPRESS ADVANCED'}

    @classmethod
    def from_row(cls, row: tuple) -> 'Tablespace':
        """row: as sql.get_tablespaces returns it."""

        (name, contents, bigfile, block_size, db_block_size, allocation_type, next_extent,
         segment_space_management, logging, force_logging, def_tab_compression, compress_for, encrypted) = row

        return cls(name=name,
                   contents=contents,
                   bigfile=bigfile == 'YES',
                   block_size=block_size,
                   db_block_size=db_block_size,
                   uniform_size=next_extent if allocation_type == 'UNIFORM' else None,
                   segment_space_auto=segment_space_management == 'AUTO',
                   logging=logging == 'LOGGING',
                   force_logging=force_logging == 'YES',
                   compress_for=compress_for if def_tab_compression == 'ENABLED' else None,
                   encrypted=encrypted == 'YES')

    @property
    def temporary(self) -> bool:
        return self.contents == 'TEMPORARY'

    def warnings(self) -> list[str]:
        """Source settings the DDL leaves out, or that need setup on the target."""

        notes = []
        if self.block_size != self.db_block_size:
            notes.append(f'block size {self.block_size} (needs db_{self.block_size // 1024}k_cache_size on the target)')
        if self.encrypted:
            notes.append('encryption (needs a keystore on the target)')
        if self.compress_for and self.compress_for not in self.COMPRESSION:
            notes.append(f'default compression {self.compress_for}')
        return notes

    def create_ddl(self) -> str:
        """CREATE TABLESPACE, without the terminator."""

        size = 'BIGFILE' if self.bigfile else 'SMALLFILE'
        extents = f'UNIFORM SIZE {self.uniform_size}' if self.uniform_size else 'AUTOALLOCATE'

        if self.temporary:
            return (f'CREATE {size} TEMPORARY TABLESPACE "{self.name}"\n'
                    f'  TEMPFILE {self.FILE_SIZE}\n'
                    f'  EXTENT MANAGEMENT LOCAL {extents}')

        lines = [f'CREATE {size} TABLESPACE "{self.name}"',
                 f'  DATAFILE {self.FILE_SIZE}',
                 '  LOGGING' if self.logging else '  NOLOGGING']
        if self.force_logging:
            lines.append('  FORCE LOGGING')
        if self.block_size != self.db_block_size:
            lines.append(f'  BLOCKSIZE {self.block_size}')  # see warnings()
        if self.compress_for in self.COMPRESSION:
            lines.append(f'  DEFAULT {self.COMPRESSION[self.compress_for]}')
        lines.append(f'  EXTENT MANAGEMENT LOCAL {extents}')
        lines.append(f'  SEGMENT SPACE MANAGEMENT {"AUTO" if self.segment_space_auto else "MANUAL"}')

        return '\n'.join(lines)

    def render(self) -> str:
        """create_ddl guarded: skipped where the tablespace exists (USERS, TEMP on most instances),
        a clear error where it doesn't and the target has no db_create_file_dest (Oracle-managed files)."""

        ddl = self.create_ddl().replace("'", "''")
        return (f"declare\n"
                f"  l_count number;\n"
                f"  l_omf   varchar2(512);\n"
                f"begin\n"
                f"  select count(*) into l_count from dba_tablespaces where tablespace_name = '{self.name}';\n"
                f"  if l_count > 0 then\n"
                f"    return;\n"
                f"  end if;\n"
                f"\n"
                f"  select value into l_omf from v$parameter where name = 'db_create_file_dest';\n"
                f"  if l_omf is null then\n"
                f"    raise_application_error(-20001, 'tablespace {self.name}: db_create_file_dest is not set, "
                f"its datafile is Oracle-managed');\n"
                f"  end if;\n"
                f"\n"
                f"  execute immediate '\n{ddl}';\n"
                f"end;\n"
                f"/")

    def to_statement(self) -> DDLStatement:
        return DDLStatement(object_type='TABLESPACE', name=self.name, ddl=self.render())


class Role(BaseModel):
    """A role the install needs: SCHEMA_EXPORT creates none, but grants objects to them and
    grants them to users.

    Written from the dictionary: CREATE ROLE, identified as in the source (by a package, externally,
    globally), then the roles and system privileges it has. A password protected role can't be
    copied: its password can't be exported (see password_protected).
    """

    model_config = ConfigDict(frozen=True)

    name: str
    authentication_type: str = 'NONE'  # NONE, APPLICATION, EXTERNAL, GLOBAL, PASSWORD
    # the package that enables an APPLICATION role: (schema, package)
    package: tuple[str, str] | None = None
    # a common role (C##...) of a CDB: defined in the root, can't be created in a PDB
    common: bool = False
    # (granted role, with admin option)
    roles: list[tuple[str, bool]] = []
    # (system privilege, with admin option)
    system_privileges: list[tuple[str, bool]] = []

    @classmethod
    def from_rows(cls, roles: list[tuple], privileges: list[tuple[str, str, str, str]]) -> list['Role']:
        """roles, privileges: as sql.get_roles / sql.get_role_privileges return them."""

        granted: dict[str, list[tuple[str, bool]]] = {}
        system: dict[str, list[tuple[str, bool]]] = {}
        for grantee, kind, privilege, admin_option in privileges:
            target = granted if kind == 'ROLE' else system
            target.setdefault(grantee, []).append((privilege, admin_option == 'YES'))

        result = []
        for name, authentication_type, package_schema, package, common in roles:
            result.append(cls(name=name,
                              authentication_type=authentication_type,
                              package=(package_schema, package) if package else None,
                              common=common == 'YES',
                              roles=granted.get(name, []),
                              system_privileges=system.get(name, [])))
        return result

    @property
    def password_protected(self) -> bool:
        return self.authentication_type == 'PASSWORD'

    def identified(self) -> str:
        """The IDENTIFIED clause of CREATE ROLE, '' for a role with none."""

        if self.authentication_type == 'NONE':
            return ''
        if self.authentication_type == 'APPLICATION' and self.package:
            schema, package = self.package
            # the package itself is created later, with the schema's code: it's needed only when the role is enabled
            return f' IDENTIFIED USING "{schema}"."{package}"'
        if self.authentication_type == 'EXTERNAL':
            return ' IDENTIFIED EXTERNALLY'
        if self.authentication_type == 'GLOBAL':
            return ' IDENTIFIED GLOBALLY'
        raise ValueError(f'role {self.name}: authentication {self.authentication_type} can\'t be copied')

    @staticmethod
    def _grant(privilege: str, grantee: str, admin: bool) -> str:
        return f'GRANT {privilege} TO "{grantee}"{" WITH ADMIN OPTION" if admin else ""};'

    def create_statement(self) -> DDLStatement:
        return DDLStatement(object_type='ROLE', name=self.name, ddl=f'CREATE ROLE "{self.name}"{self.identified()};')

    def role_grant_statements(self) -> list[DDLStatement]:
        statements = []
        for role, admin in self.roles:
            ddl = self._grant(f'"{role}"', self.name, admin)
            statements.append(DDLStatement(object_type='ROLE_GRANT', name=self.name, ddl=ddl))
        return statements

    def system_grant_statements(self) -> list[DDLStatement]:
        statements = []
        for privilege, admin in self.system_privileges:
            ddl = self._grant(privilege, self.name, admin)
            statements.append(DDLStatement(object_type='SYSTEM_GRANT', name=self.name, ddl=ddl))
        return statements


def sql_literal(value: str | None) -> str:
    """A PL/SQL string literal, null for None."""
    if value is None:
        return 'null'
    return "'" + value.replace("'", "''") + "'"


# a name DBMS_AQADM takes as it is (unquoted): anything else isn't handled
PLAIN_NAME = re.compile(r'^[A-Z][A-Z0-9_$#]*$')
RETENTION = re.compile(r'^\d+(\.\d+)?$')


class Queue(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    queue_type: str                   # NORMAL_QUEUE, EXCEPTION_QUEUE
    # unscaled NUMBERs: a fraction is possible
    max_retries: int | float | None = None
    retry_delay: int | float | None = None
    retention: str | None = None      # seconds, or FOREVER
    comment: str | None = None
    enqueue: bool = False
    dequeue: bool = False
    sharded: bool = False


class Subscriber(BaseModel):
    model_config = ConfigDict(frozen=True)

    queue_name: str
    name: str | None
    address: str | None = None
    protocol: int | None = None
    transformation: str | None = None
    rule: str | None = None
    delivery_mode: str = 'PERSISTENT'  # PERSISTENT, BUFFERED, PERSISTENT_OR_BUFFERED
    queue_to_queue: bool = False


class QueueTable(BaseModel):
    """A queue table (AQ) with its queues and subscribers, created with DBMS_AQADM.

    SCHEMA_EXPORT writes a queue table the way Data Pump imports it (plain DDL on its AQ$ objects,
    then DBMS_AQ_IMP_INTERNAL calls), which only an import may run (ORA-24005). DBMS_AQADM creates
    the queue table with all its AQ$ objects, the default exception queue included.

    Not handled (see problems): sharded queues / transactional event queues, payloads other than an
    object type or RAW, subscriber transformations, names that need quoting.
    """

    model_config = ConfigDict(frozen=True)

    owner: str
    name: str
    payload_kind: str                  # OBJECT, RAW, ...
    payload_type: str | None = None    # OWNER.TYPE for OBJECT
    sort_order: str | None = None      # e.g. COMMIT_TIME, PRIORITY, ENQUEUE_TIME
    multiple_consumers: bool = False
    transactional: bool = False        # message grouping
    compatible: str | None = None
    comment: str | None = None
    secure: bool = False
    tablespace: str | None = None
    queues: list[Queue] = []
    subscribers: list[Subscriber] = []

    DELIVERY_MODES: ClassVar[dict[str, str]] = {'PERSISTENT': 'dbms_aqadm.persistent',
                                                'BUFFERED': 'dbms_aqadm.buffered',
                                                'PERSISTENT_OR_BUFFERED': 'dbms_aqadm.persistent_or_buffered'}
    QUEUE_TYPES: ClassVar[dict[str, str]] = {'NORMAL_QUEUE': 'dbms_aqadm.normal_queue',
                                             'EXCEPTION_QUEUE': 'dbms_aqadm.exception_queue'}
    # dba_queue_tables.sort_order -> create_queue_table(sort_list => ...)
    SORT_KEYS: ClassVar[dict[str, str]] = {'ENQUEUE_TIME': 'ENQ_TIME', 'ENQ_TIME': 'ENQ_TIME',
                                           'PRIORITY': 'PRIORITY', 'COMMIT_TIME': 'COMMIT_TIME'}

    @classmethod
    def from_rows(cls, queue_tables: list[tuple], queues: list[tuple], subscribers: list[tuple]) -> list['QueueTable']:
        """Rows as sql.get_queue_tables returns them."""

        queues_of: dict[tuple[str, str], list[Queue]] = {}
        for (owner, queue_table, name, queue_type, max_retries, retry_delay, retention, comment,
             enqueue, dequeue, sharded) in queues:
            queue = Queue(name=name, queue_type=queue_type, max_retries=max_retries, retry_delay=retry_delay,
                          retention=retention, comment=comment, enqueue=enqueue == 'YES', dequeue=dequeue == 'YES',
                          sharded=sharded == 'TRUE')
            queues_of.setdefault((owner, queue_table), []).append(queue)

        subscribers_of: dict[tuple[str, str], list[Subscriber]] = {}
        for (owner, queue_table, queue_name, name, address, protocol, transformation, rule,
             delivery_mode, queue_to_queue) in subscribers:
            subscriber = Subscriber(queue_name=queue_name, name=name, address=address, protocol=protocol,
                                    transformation=transformation, rule=rule,
                                    delivery_mode=delivery_mode or 'PERSISTENT', queue_to_queue=queue_to_queue == 'TRUE')
            subscribers_of.setdefault((owner, queue_table), []).append(subscriber)

        result = []
        for (owner, name, payload_kind, payload_type, sort_order, recipients, message_grouping,
             compatible, comment, secure, tablespace) in queue_tables:
            result.append(cls(owner=owner, name=name, payload_kind=payload_kind, payload_type=payload_type,
                              sort_order=sort_order, multiple_consumers=recipients == 'MULTIPLE',
                              transactional=message_grouping == 'TRANSACTIONAL', compatible=compatible,
                              comment=comment, secure=secure == 'YES', tablespace=tablespace,
                              queues=queues_of.get((owner, name), []),
                              subscribers=subscribers_of.get((owner, name), [])))
        return result

    @property
    def default_exception_queue(self) -> str:
        """Created by create_queue_table itself."""
        return f'AQ$_{self.name}_E'

    def qualified(self, name: str) -> str:
        return f'{self.owner}.{name}'

    def sort_list(self) -> str | None:
        if not self.sort_order:
            return None
        keys = []
        for key in self.sort_order.split(','):
            keys.append(self.SORT_KEYS[key.strip().upper()])
        return ','.join(keys)

    def problems(self) -> list[str]:
        """What render can't create as in the source: the export fails on any."""

        found = []
        for name in [self.owner, self.name] + [queue.name for queue in self.queues]:
            if not PLAIN_NAME.match(name):
                found.append(f'name {name} needs quoting')
        if self.payload_kind == 'OBJECT' and not self.payload_type:
            found.append('object payload without its type')
        elif self.payload_kind not in ('OBJECT', 'RAW'):
            found.append(f'payload {self.payload_kind}')
        if self.sort_order:
            for key in self.sort_order.split(','):
                if key.strip().upper() not in self.SORT_KEYS:
                    found.append(f'sort order {self.sort_order}')
                    break
        for queue in self.queues:
            if queue.sharded:
                found.append(f'queue {queue.name}: sharded / transactional event queue')
            if queue.queue_type not in self.QUEUE_TYPES:
                found.append(f'queue {queue.name}: type {queue.queue_type}')
            # written into the block as it is
            if queue.retention and queue.retention != 'FOREVER' and not RETENTION.match(queue.retention):
                found.append(f'queue {queue.name}: retention {queue.retention}')
        for subscriber in self.subscribers:
            if subscriber.transformation:
                found.append(f'subscriber {subscriber.name}: transformation {subscriber.transformation}')
            if subscriber.delivery_mode not in self.DELIVERY_MODES:
                found.append(f'subscriber {subscriber.name}: delivery mode {subscriber.delivery_mode}')
        return found

    def render(self) -> str:
        """One PL/SQL block: the queue table, its queues (started as in the source), its subscribers."""

        payload = self.payload_type if self.payload_kind == 'OBJECT' else self.payload_kind
        args = [f'queue_table        => {sql_literal(self.qualified(self.name))}',
                f'queue_payload_type => {sql_literal(payload)}']
        if self.tablespace:
            storage = 'TABLESPACE "' + self.tablespace + '"'
            args.append(f'storage_clause     => {sql_literal(storage)}')
        if self.sort_list():
            args.append(f'sort_list          => {sql_literal(self.sort_list())}')
        if self.multiple_consumers:
            args.append('multiple_consumers => true')
        if self.transactional:
            args.append('message_grouping   => dbms_aqadm.transactional')
        if self.comment:
            args.append(f'comment            => {sql_literal(self.comment)}')
        if self.compatible:
            args.append(f'compatible         => {sql_literal(self.compatible)}')
        if self.secure:
            args.append('secure             => true')
        lines = ['begin', '  dbms_aqadm.create_queue_table(', '    ' + ',\n    '.join(args) + ');']

        for queue in self.queues:
            if queue.name == self.default_exception_queue:
                continue
            args = [f'queue_name     => {sql_literal(self.qualified(queue.name))}',
                    f'queue_table    => {sql_literal(self.qualified(self.name))}',
                    f'queue_type     => {self.QUEUE_TYPES[queue.queue_type]}']
            if queue.max_retries is not None:
                args.append(f'max_retries    => {queue.max_retries}')
            if queue.retry_delay is not None:
                args.append(f'retry_delay    => {queue.retry_delay}')
            if queue.retention:
                retention = 'dbms_aqadm.infinite' if queue.retention == 'FOREVER' else queue.retention
                args.append(f'retention_time => {retention}')
            if queue.comment:
                args.append(f'comment        => {sql_literal(queue.comment)}')
            lines += ['  dbms_aqadm.create_queue(', '    ' + ',\n    '.join(args) + ');']

        for queue in self.queues:
            if queue.enqueue or queue.dequeue:
                lines.append(f'  dbms_aqadm.start_queue(queue_name => {sql_literal(self.qualified(queue.name))}, '
                             f'enqueue => {str(queue.enqueue).lower()}, dequeue => {str(queue.dequeue).lower()});')

        for subscriber in self.subscribers:
            protocol = 'null' if subscriber.protocol is None else str(subscriber.protocol)
            agent = f'sys.aq$_agent({sql_literal(subscriber.name)}, {sql_literal(subscriber.address)}, {protocol})'
            lines.append(f'  dbms_aqadm.add_subscriber(queue_name => {sql_literal(self.qualified(subscriber.queue_name))}, '
                         f'subscriber => {agent}, rule => {sql_literal(subscriber.rule)}, '
                         f'queue_to_queue => {str(subscriber.queue_to_queue).lower()}, '
                         f'delivery_mode => {self.DELIVERY_MODES[subscriber.delivery_mode]});')

        lines += ['end;', '/']
        return '\n'.join(lines)

    def to_statement(self) -> DDLStatement:
        return DDLStatement(object_type='AQ_QUEUE_TABLE', db_schema=self.owner, name=self.name, ddl=self.render())


# the buffer view of one queue table on the source instance (SYS.QT<n>_BUFFER): the queue creation
# on the target makes its own
QUEUE_BUFFER_VIEW = re.compile(r'^QT\d+_BUFFER$')
# object types granted as ON "OWNER"."NAME"; others need their own form (ON USER, ON EDITION, ON JAVA SOURCE,
# DBMS_AQADM.grant_queue_privilege for queues, ...) and are skipped
PLAIN_GRANT_TYPES = {'TABLE', 'VIEW', 'MATERIALIZED VIEW', 'SEQUENCE', 'SYNONYM', 'PACKAGE', 'PROCEDURE',
                     'FUNCTION', 'TYPE', 'LIBRARY', 'OPERATOR', 'INDEXTYPE'}


class ReceivedGrant(BaseModel):
    """A grant a schema (or a role created for it) has on an object of another owner, e.g.
    SELECT ON SYS.V_$SESSION: SCHEMA_EXPORT doesn't write it, the schema's code and views need it.

    Written guarded: an object the target doesn't have (another Oracle version) is skipped with a
    message (needs serveroutput) rather than stopping the install; what uses it stays invalid.
    The install runs as SYS, or a user that may grant the owner's objects (GRANT ANY OBJECT PRIVILEGE).
    """

    model_config = ConfigDict(frozen=True)

    grantee: str
    owner: str
    object_name: str
    object_type: str | None = None   # TABLE, VIEW, PACKAGE, DIRECTORY, ...; None for a column grant
    privilege: str
    column: str | None = None
    grantable: bool = False
    hierarchy: bool = False
    oracle_owner: bool = False       # the owner is Oracle-maintained: it exists on every instance

    @classmethod
    def from_row(cls, row: tuple) -> 'ReceivedGrant':
        """row: as sql.get_received_grants returns it."""
        grantee, owner, object_name, object_type, privilege, column, grantable, hierarchy, oracle_maintained = row
        return cls(grantee=grantee, owner=owner, object_name=object_name, object_type=object_type,
                   privilege=privilege, column=column, grantable=grantable == 'YES', hierarchy=hierarchy == 'YES',
                   oracle_owner=oracle_maintained == 'Y')

    def skip_reason(self) -> str | None:
        """Why the grant isn't written, None when it is."""
        if not self.oracle_owner:
            return f'owner {self.owner} not exported'
        if self.object_type == 'DIRECTORY':
            return 'directories are not created'
        if QUEUE_BUFFER_VIEW.match(self.object_name):
            return 'buffer view of a queue table of the source instance'
        # a column grant has no type (dba_col_privs): on a table or view
        if self.object_type is not None and self.object_type not in PLAIN_GRANT_TYPES:
            return f'object type {self.object_type} not handled'
        return None

    def ddl(self) -> str:
        """The GRANT, without terminator."""
        privilege = self.privilege
        if self.column:
            privilege += f' ("{self.column}")'
        text = f'GRANT {privilege} ON "{self.owner}"."{self.object_name}" TO "{self.grantee}"'
        if self.hierarchy:
            text += ' WITH HIERARCHY OPTION'
        if self.grantable:
            text += ' WITH GRANT OPTION'
        return text

    def render(self) -> str:
        ddl = self.ddl()
        # ORA-00942 table or view does not exist, ORA-04042 procedure ... does not exist;
        # a column grant: ORA-00904 invalid identifier (the column isn't in the target's version of the view)
        codes = '-942, -4042, -904' if self.column else '-942, -4042'
        return ("begin\n"
                f"  execute immediate {sql_literal(ddl)};\n"
                "exception\n"
                "  when others then\n"
                f"    if sqlcode in ({codes}) then\n"
                f"      dbms_output.put_line({sql_literal('skipped, not on this instance: ' + ddl)});\n"
                "    else\n"
                "      raise;\n"
                "    end if;\n"
                "end;\n"
                "/")

    def describe(self) -> str:
        return f'{self.privilege} on {self.owner}.{self.object_name} to {self.grantee}'

    def to_statement(self) -> DDLStatement:
        return DDLStatement(object_type='RECEIVED_GRANT', name=self.grantee, ddl=self.render())
