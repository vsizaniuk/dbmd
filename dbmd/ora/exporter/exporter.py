import asyncio
import json
import logging
import os
import aiofiles

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Iterator
from typing import Any

from oracledb import Connection

from .serializers import MDBaseModel, Dependency, Parameter
from .sql import connect, get_env_or_raise, is_encoding_error

logger = logging.getLogger(__name__)


class Exporter(ABC):


    def __init__(self, schema: str = None, subdir: str = None):
        self.schema = schema or get_env_or_raise('ORA_SCHEMA')
        self.pool = connect()
        self.connections = []
        self.subdir = subdir
        self.name: str | None = None

    @staticmethod
    def read_clob_json(clob_json):
        if not clob_json:
            return None

        res = clob_json
        if not isinstance(res, str):
            res = res.read()
        res = json.loads(res)

        return res

    @staticmethod
    def read_clob_str(clob):
        if not clob:
            return None

        res = clob
        if not isinstance(res, str):
            res = res.read()
        return res

    @staticmethod
    def yes_no(value) -> bool:
        # Oracle dictionary flags are 'YES' / 'NO' strings: bool('NO') is True
        return value == 'YES'


    def convert_dependencies(self, dependencies):
        if not isinstance(dependencies, list):
            dependencies = self.read_clob_json(dependencies) or []

        return [Dependency(db_schema=d['db_schema'],
                           type=d['type'],
                           name=d['name']) for d in dependencies]


    def convert_parameters(self, params):
        if not isinstance(params, list):
            params = self.read_clob_json(params) or []

        return [Parameter(name=p['name'],
                          type=p['type'],
                          mode=p['mode'],
                          default=p.get('default')) for p in params]

    async def run_query(self, query_f: Callable[..., Any], *args) -> Any:
        """Run query_f(conn, *args) in a worker thread on a pooled connection released right after.

        After an encoding error the connection is dropped, not released: the fetch may have stopped
        mid result set, and the next query must not inherit that state.
        """

        def run():
            conn = self.pool.acquire()
            try:
                result = query_f(conn, *args)
            except Exception as e:
                if is_encoding_error(e):
                    self.pool.drop(conn)
                else:
                    self.pool.release(conn)
                raise
            self.pool.release(conn)
            return result

        return await asyncio.to_thread(run)

    async def fetch_sources(self,
                            object_type: str,
                            bulk: Callable[[Connection], dict[str, Any]],
                            names: Callable[[Connection], list[str]],
                            single: Callable[[Connection, str], Any],
                            recover: Callable[[Connection, str], Any],
                            placeholder: Callable[[str], Any]) -> dict[str, Any]:
        """Fetch sources for all objects, degrading gracefully on encoding errors.

        1. bulk: all objects in one query.
        2. On an encoding error: names lists the objects (without touching source text),
           and single fetches each one, so a bad object can't take the rest down.
        3. If single fails too: recover re-reads that object with undecodable bytes replaced by U+FFFD
           (None when it finds no source lines, e.g. the object was dropped meanwhile:
           left out of the result, and the exporter warns about it via warn_no_source).
        4. If recover fails too: placeholder(error) stands in for the source.
        Every degraded object is logged as a warning naming schema, type and name.
        Errors not related to encoding are raised as is.
        """
        try:
            return await self.run_query(bulk)
        except Exception as e:
            if not is_encoding_error(e):
                raise
            logger.warning(f'{self.schema} {object_type}: bulk source fetch failed with an encoding error, '
                           f'retrying one object at a time: {e}')

        result = {}
        for name in await self.run_query(names):
            try:
                source = await self.run_query(single, name)
                if source is not None:
                    result[name] = source
                continue
            except Exception as e:
                if not is_encoding_error(e):
                    raise
                error = e

            try:
                source = await self.run_query(recover, name)
                if source is None:
                    # the WARNING comes from the exporter (warn_no_source); keep the error context here
                    logger.info(f'{self.schema} {object_type} {name}: no source lines on retry '
                                f'after an encoding error: {error}')
                else:
                    result[name] = source
                    logger.warning(f'{self.schema} {object_type} {name}: source has undecodable bytes, '
                                   f'exported with them replaced by U+FFFD: {error}')
            except Exception as e:
                if not is_encoding_error(e):
                    raise
                result[name] = placeholder(str(e))
                logger.warning(f'{self.schema} {object_type} {name}: source not exported, encoding error: {e}')

        return result

    def warn_no_source(self, object_type: str, name: str, detail: str):
        """An object in scope without source is still exported (metadata only), never silently."""
        logger.warning(f'{self.schema} {object_type} {name}: no source, {detail}')

    @staticmethod
    def top_level_words(text: str) -> Iterator[tuple[int, str]]:
        """(position, lower-case word) of each PL/SQL word outside parentheses, and ';' as a word.

        For signature parsing. Skipped: -- and /* */ comments, '...' and q'[...]' literals,
        "quoted" identifiers, and anything in parentheses (e.g. a default of cast(null as number)).
        Words are identifiers: letters, digits, _ $ #, so p_has or this hold no "as" / "is".
        """
        def is_word_char(ch: str) -> bool:
            return ch.isalnum() or ch in '_$#'

        q_closing = {'[': ']', '(': ')', '{': '}', '<': '>'}
        i, n, depth = 0, len(text), 0
        while i < n:
            ch = text[i]
            if text.startswith('--', i):
                end = text.find('\n', i)
                i = n if end < 0 else end + 1
            elif text.startswith('/*', i):
                end = text.find('*/', i + 2)
                i = n if end < 0 else end + 2
            elif ch in ('"', "'"):
                # a doubled '' inside a literal reads as two literals in a row: same result
                end = text.find(ch, i + 1)
                i = n if end < 0 else end + 1
            elif ch == '(':
                depth += 1
                i += 1
            elif ch == ')':
                depth = max(depth - 1, 0)
                i += 1
            elif ch == ';':
                if depth == 0:
                    yield i, ';'
                i += 1
            elif is_word_char(ch):
                end = i
                while end < n and is_word_char(text[end]):
                    end += 1
                word = text[i:end].lower()
                if word in ('q', 'nq') and text.startswith("'", end) and end + 1 < n:
                    closing = q_closing.get(text[end + 1], text[end + 1]) + "'"
                    close_at = text.find(closing, end + 2)
                    i = n if close_at < 0 else close_at + 2
                    continue
                if depth == 0:
                    yield i, word
                i = end
            else:
                i += 1

    SOURCE_PLACEHOLDER = '-- Source not exported: encoding error.'

    @classmethod
    def source_placeholder(cls, error: str) -> str:
        return f'{cls.SOURCE_PLACEHOLDER}\n-- {error}\n'

    @classmethod
    def is_source_placeholder(cls, source: str) -> bool:
        return source.startswith(cls.SOURCE_PLACEHOLDER)

    @classmethod
    def close_unit(cls, source: str) -> str:
        """Close a PL/SQL unit with '/' so the file runs as a script; not after a placeholder:
        '/' after a comment re-runs the buffer in SQL*Plus."""
        return source if cls.is_source_placeholder(source) else source + '\n/\n'

    @abstractmethod
    def gather_data(self) -> AsyncGenerator[tuple[MDBaseModel, str | None]]:
        ...

    def cleanup(self):
        for conn in self.connections:
            conn.close()
        self.connections.clear()

    def file_name(self, obj: MDBaseModel) -> str:
        """Base name of the object's .md and definitions/.sql files."""
        return obj.name

    async def export_md(self):
        path = os.path.join('.', 'mddb', self.schema, self.subdir)
        os.makedirs(path, exist_ok=True)

        logger.info(f'Starting export: {self.schema}/{self.subdir}')
        count = 0

        async for obj, definition in self.gather_data():
            logger.debug(f'Writing {obj.name}')
            file_name = self.file_name(obj)
            definition_path = None

            if definition:
                definition_path = os.path.join(path, 'definitions', f'{file_name}.sql')
                os.makedirs(os.path.dirname(definition_path), exist_ok=True)
                async with aiofiles.open(definition_path, 'w', encoding='utf-8') as f:
                    await f.write(definition)

            file_path = os.path.join(path, f'{file_name}.md')
            async with aiofiles.open(file_path, 'w', encoding='utf-8') as f:
                await f.write(obj.render_md(definition_path=definition_path))

            count += 1

        logger.info(f'Finished export: {self.schema}/{self.subdir} — {count} objects written')
