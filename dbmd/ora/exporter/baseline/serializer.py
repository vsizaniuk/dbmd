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
    # grants it has on objects outside the exported schemas: not part of the baseline
    outside_grants: int = 0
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
        for name, authentication_type, package_schema, package, outside_grants, common in roles:
            result.append(cls(name=name,
                              authentication_type=authentication_type,
                              package=(package_schema, package) if package else None,
                              outside_grants=outside_grants,
                              common=common == 'YES',
                              roles=granted.get(name, []),
                              system_privileges=system.get(name, [])))
        return result

    @property
    def password_protected(self) -> bool:
        return self.authentication_type == 'PASSWORD'

    def warnings(self) -> list[str]:
        if self.outside_grants:
            return [f'{self.outside_grants} grants on objects outside the exported schemas are not exported']
        return []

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
