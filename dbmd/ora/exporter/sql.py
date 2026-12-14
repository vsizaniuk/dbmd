import os
import oracledb
from enum import Enum


class ExporterSQL(Enum):

    def execute(self, cursor: oracledb.Cursor, parameters: tuple | dict = ()):
        cursor.execute(self.value, parameters)


# ORA-40474: invalid UTF-8 byte sequence in JSON data (json_arrayagg over bad text)
# ORA-29275: partial multibyte character
ENCODING_ORA_CODES = {40474, 29275}


def is_encoding_error(e: BaseException) -> bool:
    if isinstance(e, UnicodeError):
        return True
    if isinstance(e, oracledb.DatabaseError) and e.args:
        return getattr(e.args[0], 'code', None) in ENCODING_ORA_CODES
    return False


def clob_as_str(cursor: oracledb.Cursor, metadata):
    # Materialize CLOBs at fetch time, so decoding errors surface inside fetchall()
    # (while the connection is still open) instead of in a later LOB.read().
    if metadata.type_code is oracledb.DB_TYPE_CLOB:
        return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)


def replace_bad_bytes(cursor: oracledb.Cursor, metadata):
    # Lossy fetch: undecodable bytes become U+FFFD instead of raising.
    if metadata.type_code in (oracledb.DB_TYPE_VARCHAR, oracledb.DB_TYPE_CHAR):
        return cursor.var(metadata.type_code, size=metadata.max_size or 0,
                          arraysize=cursor.arraysize, encoding_errors='replace')
    if metadata.type_code in (oracledb.DB_TYPE_CLOB, oracledb.DB_TYPE_LONG):
        return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize, encoding_errors='replace')

    return None


def get_env_or_raise(key: str):
    try:
        return os.environ[key]
    except KeyError:
        print(f'Expected envar {key} was not found')
        print('Provide it please in .env')
        raise RuntimeError


_client_path = os.environ.get('ORA_INSTA_CLIENT_PATH')
_tns_path = os.environ.get('ORA_TNS_PATH')
if _client_path:
    # Thick mode: tnsnames.ora location must be given here (or via TNS_ADMIN);
    # config_dir passed to connect/pool params is ignored by the Instant Client.
    oracledb.init_oracle_client(lib_dir=_client_path, config_dir=_tns_path)


def _pool_params() -> oracledb.PoolParams:
    kwargs = dict(
        user=get_env_or_raise('ORA_USER'),
        password=get_env_or_raise('ORA_PASSWORD'),
        min=int(get_env_or_raise('ORA_MIN_CONN_CNT')),
        max=int(get_env_or_raise('ORA_MAX_CONN_CNT')),
        increment=1,
    )
    if not _client_path and _tns_path:
        # Thin mode: config_dir is honoured only here.
        kwargs['config_dir'] = _tns_path
    return oracledb.PoolParams(**kwargs)


pool: oracledb.ConnectionPool | None = None


def connect():
    global pool
    if pool:
        return pool

    pool = oracledb.create_pool(dsn=get_env_or_raise('ORA_DSN'), params=_pool_params())

    return pool


def disconnect():
    global pool

    if pool:
        pool.close()
        pool = None