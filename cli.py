import asyncio
import click
import importlib


_DB_MODULES = {
    'oracle':   'dbmd.ora.exporter.orchestrator',
    'postgres': 'dbmd.pg.exporter.orchestrator',
}


def _validate_name(ctx, param, value):
    if value == '':
        raise click.BadParameter('name cannot be empty')
    return value


class NestedHelpGroup(click.Group):
    def format_commands(self, ctx, formatter):
        commands = []
        for name, cmd in self.commands.items():
            if isinstance(cmd, click.Group):
                for sub_name, sub_cmd in cmd.commands.items():
                    commands.append((f'{name} {sub_name}', sub_cmd.get_short_help_str()))
            else:
                commands.append((name, cmd.get_short_help_str()))

        if commands:
            with formatter.section('Commands'):
                formatter.write_dl(commands)


def run(orchestrator, coro):
    """Exporter failures are logged as they happen; the exit code says whether any happened."""
    asyncio.run(coro)
    if orchestrator.failed:
        raise click.ClickException(f"export failed for: {', '.join(orchestrator.failed)}")


def get_orchestrator(db: str, schema: str):
    module_path = _DB_MODULES.get(db)
    if not module_path:
        raise click.BadParameter(f"Unsupported DB type: '{db}'. Choose from: {', '.join(_DB_MODULES)}")

    module = importlib.import_module(module_path)
    return module.Orchestrator(schema)


@click.group(cls=NestedHelpGroup)
@click.option('--schema', default=None, help='DB schema to export (defaults to env var)')
@click.option('--db', default='oracle', show_default=True, help='Database type')
@click.pass_context
def cli(ctx, schema, db):
    ctx.ensure_object(dict)
    ctx.obj['schema'] = schema
    ctx.obj['db'] = db


@cli.group()
@click.pass_context
def export(ctx):
    pass


@export.command('all', help='Export all object types')
@click.pass_context
def export_all(ctx):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_all())


@export.command('index', help='Export schema index')
@click.pass_context
def export_index(ctx):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_index())


@export.command('tables', help='Export tables')
@click.option('--name', default=None, callback=_validate_name, help='Export a single table by name')
@click.pass_context
def export_tables(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_tables(name=name))


@export.command('views', help='Export views')
@click.option('--name', default=None, callback=_validate_name, help='Export a single view by name')
@click.pass_context
def export_views(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_views(name=name))


@export.command('routines', help='Export standalone functions and procedures')
@click.option('--name', default=None, callback=_validate_name, help='Export a single routine by name')
@click.pass_context
def export_routines(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_routines(name=name))


@export.command('packages', help='Export packages (Oracle only)')
@click.option('--name', default=None, callback=_validate_name, help='Export a single package by name')
@click.pass_context
def export_packages(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    if not hasattr(orchestrator, 'export_packages'):
        raise click.UsageError(f"'{ctx.obj['db']}' does not support packages")
    run(orchestrator, orchestrator.export_packages(name=name))


@export.command('triggers', help='Export triggers')
@click.option('--name', default=None, callback=_validate_name, help='Export a single trigger by name')
@click.pass_context
def export_triggers(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_triggers(name=name))


@export.command('types', help='Export user-defined types')
@click.option('--name', default=None, callback=_validate_name, help='Export a single type by name')
@click.pass_context
def export_types(ctx, name):
    orchestrator = get_orchestrator(ctx.obj['db'], ctx.obj['schema'])
    run(orchestrator, orchestrator.export_types(name=name))



def _parse_schemas(ctx, param, value):
    """'APP, CORE' -> ['APP', 'CORE']: as typed (case kept, as for --schema), duplicates dropped."""
    if value is None:
        return None
    schemas = list(dict.fromkeys(s.strip() for s in value.split(',') if s.strip()))
    if not schemas:
        raise click.BadParameter('no schemas given')
    return schemas


@cli.command('baseline', help='Export install scripts for schemas (Oracle only)')
@click.option('--schemas', default=None, callback=_parse_schemas,
              help='Comma separated schemas, e.g. APP,CORE (defaults to --schema / env var)')
@click.option('--out', default=None, help='Output dir  [default: ./baseline]')
@click.option('--instance', default=None,
              help='Folder under the output dir  [default: <host>_<database> of the source]')
@click.pass_context
def baseline(ctx, schemas, out, instance):
    if ctx.obj['db'] != 'oracle':
        raise click.UsageError('baseline is Oracle only')

    # imported here: the Oracle module reads the env and may init the client on import
    from dbmd.ora.exporter.baseline.baseline import BaselineExporter, DEFAULT_OUT
    from dbmd.ora.exporter.sql import get_env_or_raise

    if schemas is None:
        schemas = [ctx.obj['schema'] or get_env_or_raise('ORA_SCHEMA')]

    exporter = BaselineExporter(schemas, out or DEFAULT_OUT, instance)
    run(exporter, exporter.export())

if __name__ == '__main__':
    cli()
