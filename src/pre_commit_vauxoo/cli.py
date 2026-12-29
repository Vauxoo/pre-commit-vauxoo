"""Module that contains the command line app.

Why does this file exist, and why not put this in __main__?

  You might be tempted to import things from __main__ later, but that will cause
  problems: the code will get executed twice:

  - When you run `python -mpre_commit_vauxoo` python will execute
    ``__main__.py`` as a script. That means there won't be any
    ``pre_commit_vauxoo.__main__`` in ``sys.modules``.
  - When you import __main__ it will get executed again (as a module) because
    there's no ``pre_commit_vauxoo.__main__`` in ``sys.modules``.

  Also see (1) from http://click.pocoo.org/5/setuptools/#setuptools-integration
"""

import contextlib
import os
import subprocess
from importlib.metadata import version as version_meth

import click

from pre_commit_vauxoo import pre_commit_vauxoo


def source_variables():
    # Overwrite os.environ with variables.sh file only if it was not already defined
    try:
        repo_dirname = pre_commit_vauxoo.get_repo()
    except subprocess.CalledProcessError:
        return
    envdict = pre_commit_vauxoo.envfile2envdict(repo_dirname)
    os.environ.update({var: value for var, value in envdict.items() if var not in os.environ})


@contextlib.contextmanager
def env_clear():
    """Clear environment variables after finished the method"""
    old_environ = os.environ.copy()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(old_environ)


def monkey_patch_make_context():
    """monkey patch to run source variables.sh before to parse the click.options"""
    try:
        # Fix DeprecationWarning: 'BaseCommand' is deprecated and will be removed in Click 9.0. Use 'Command' instead.
        command = click.core.Command
    except AttributeError:
        command = click.core.BaseCommand

    original_make_context = command.make_context

    def custom_make_context(*args, **kwargs):
        with env_clear():
            source_variables()
            return original_make_context(*args, **kwargs)

    command.make_context = custom_make_context


def strcsv2tuple(strcsv, lower=False):
    if isinstance(strcsv, tuple):
        # Crazy!! but click==8.0.1 is sending "value" transformed
        strcsv = ",".join(strcsv)
    strcsv = strcsv and strcsv.strip() or ""
    if not strcsv:
        return ()
    items = ()
    for item in strcsv.split(","):
        item = item.strip()
        if lower:
            item = item.lower()
        items += (item,)
    return items


class CSVChoice(click.Choice):
    envvar_list_splitter = ","

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name += " CSV"

    def convert(self, value, param, ctx):
        values = ()
        # case_sensitive parameter is not compatible with click 6.6
        # So we can do it manually here since that we are transforming it
        for v in strcsv2tuple(value, lower=True):
            if not v:
                # "${VAR},-optional" with VAR unset: the empty item is not a choice
                continue
            values += (super().convert(v, param, ctx),)
        return values


class CSVStringParamType(click.types.StringParamType):
    envvar_list_splitter = ","

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name += " CSV"

    def convert(self, value, param, ctx):
        values = ()
        for v in strcsv2tuple(value):
            values += (super().convert(v, param, ctx),)
        return values


class CSVPath(click.Path):
    envvar_list_splitter = ","

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name += " CSV"

    def convert(self, value, param, ctx):
        values = ()
        repo_dirname = pre_commit_vauxoo.get_repo()
        for v in strcsv2tuple(value):
            try:
                new_value = super().convert(v, param, ctx)
            except click.exceptions.BadParameter:
                # The envvar are using path based on root repo path
                new_value = os.path.join(repo_dirname, v)
                new_value = super().convert(new_value, param, ctx)
            values += (new_value,)
        return values


class CompatibilityVersionType(click.ParamType):
    name = "compatibility-version"

    def convert(self, value, param, ctx):
        if not value:
            return value

        parts = value.split(".")

        for part in parts:
            if not part.isdigit():
                self.fail(
                    f"Invalid compatibility version '{value}'. "
                    "Expected integers separated by dots (e.g. 10.20.10.20).",
                    param,
                    ctx,
                )
        return value


def merge_tuples(ctx, param, value):
    """Convert (('value1', 'value2'), ('value3')) to ('value1', 'value2', 'value3')
    It is useful for csv separated by commas parameters but using multiple number of args
    """
    if value is None:
        return value
    values = ()
    for v in value:
        if not isinstance(v, tuple):
            v = (v,)
        values += v
    return values


def precommit_hooks_type_callback(ctx, param, value):
    """If value is 'all' so all the option will be assigned
    If value has prefix '-' so that option will be removed
    value = 'all,-fix' will return 'mandatory,optional,experimental'

    Empty items are ignored, so 'PRECOMMIT_HOOKS_TYPE=${PRECOMMIT_HOOKS_TYPE},-optional' with the variable
    unset is '-optional'. A value with only removals removes them from the default ('all,-fix'): before,
    it selected no hooks at all and the run ended green having checked nothing. A value that leaves no hooks
    type is an error for the same reason.
    """
    values = {v for v in merge_tuples(ctx, param, value) if v}
    if values and all(v.startswith("-") for v in values):
        values |= {v for v in merge_tuples(ctx, param, param.default) if v}
    all_values = {i for i in param.type.choices if not i.startswith("-") and i != "all"}
    if "all" in values:
        values -= {"all"}
        values |= all_values
    for v in values.copy():
        if v.startswith("-"):
            values -= {v, v[1:]}
    if not values:
        raise click.BadParameter(
            "no hooks type is left to run, so nothing would be checked: %r. "
            "Use 'all', 'mandatory', 'optional', 'fix' or 'experimental', and '-<type>' to remove one."
            % (",".join(merge_tuples(ctx, param, value)),),
            ctx=ctx,
            param=param,
        )
    return tuple(values)


new_extra_kwargs = {}
try:
    if tuple(map(int, version_meth("click").split("."))) >= (7, 0):
        # It is only compatible for click >= 7.0 but it is not a big deal if it is not enabled
        # For record, dockerv image is using click 6.6 version
        new_extra_kwargs["show_envvar"] = True
except (TypeError, ValueError, AttributeError):  # ruff: ignore[try-except-pass]
    pass

monkey_patch_make_context()


_BASE_HOOK_TYPES = ["mandatory", "optional", "fix", "experimental"]
PRECOMMIT_HOOKS_TYPE = _BASE_HOOK_TYPES + ["all"] + ["-%s" % i for i in _BASE_HOOK_TYPES]


@click.command()
# click 6.6 used in dockerv doesn't support to use envvar for click.argument :(
# More info https://github.com/pallets/click/issues/714 workaround using option instead.
@click.option(
    "--paths",
    "-p",
    multiple=True,
    envvar="INCLUDE_LINT",
    type=CSVPath(exists=True),
    callback=merge_tuples,
    default=["."],
    show_default=True,
    help="PATHS are the specific filenames to run hooks on separated by commas.",
    **new_extra_kwargs,
)
# The scope options are mutually exclusive by sharing the same "scope" destination and
# they are not configurable by environment variable on purpose: the CI keeps running the
# whole repository with a bare "pre-commit-vauxoo" command
@click.option(
    "--all",
    "scope",
    flag_value=pre_commit_vauxoo.SCOPE_ALL,
    default=True,
    help="Run the hooks on the whole repository. It is the default one.",
)
@click.option(
    "--last-commit",
    "scope",
    flag_value=pre_commit_vauxoo.SCOPE_LAST_COMMIT,
    help="Run the hooks only on the files added or modified by the last commit (HEAD).",
)
# Takes an optional value, so "--last-commits" infers the stable branch and
# "--last-commits=stb/18.0" states it. The inferred answer is reported before the run;
# CI should pass the value, where guessing is the wrong thing to do at all.
@click.option(
    "--last-commits",
    "last_commits",
    is_flag=False,
    flag_value="",
    default=None,
    metavar="[REMOTE/BRANCH]",
    help="Run the hooks only on the files added or modified since REMOTE/BRANCH, and validate the message "
    "of every commit in that range. Without a value the stable branch is inferred from the remote that is "
    "not a dev fork, on the branch named by VERSION.",
)
@click.option(
    "--diff",
    "scope",
    flag_value=pre_commit_vauxoo.SCOPE_DIFF,
    help="Run the hooks only on the files with changes not committed yet: staged, unstaged and untracked ones.",
)
@click.option(
    "--no-overwrite",
    envvar="PRECOMMIT_NO_OVERWRITE_CONFIG_FILES",
    type=click.BOOL,
    is_flag=True,
    default=False,
    show_default=True,
    help="Overwrite configuration files. "
    "\f\n*If True, existing configuration files into the project will be overwritten. "
    "\f\n*If False, then current files will be used, if they exist.",
    **new_extra_kwargs,
)
@click.option(
    "--fail-optional",
    envvar="PRECOMMIT_FAIL_OPTIONAL",
    type=click.BOOL,
    default=False,
    is_flag=True,
    show_default=True,
    help="Change the exit_code for 'optional' precommit-hooks-type."
    "\f\n*If this flag is enabled so the exit_code will be -1 (error) if 'optional' fails."
    "\f\n*If it is disabled (by default), exit_code will be 0 (successful) even if 'optional' fails.",
    **new_extra_kwargs,
)
@click.option(
    "--exclude-autofix",
    "-x",
    type=CSVPath(exists=True),
    multiple=True,
    callback=merge_tuples,
    envvar="EXCLUDE_AUTOFIX",
    help="Exclude paths on which to run the autofix pre-commit configuration, separated by commas",
    **new_extra_kwargs,
)
@click.option(
    "--exclude-lint",
    "-l",
    type=CSVPath(exists=True),
    multiple=True,
    callback=merge_tuples,
    envvar="EXCLUDE_LINT",
    help="Paths to exclude checks, separated by commas.",
    **new_extra_kwargs,
)
@click.option(
    "--pylint-disable-checks",
    "-d",
    type=CSVStringParamType(),
    callback=merge_tuples,
    envvar="PYLINT_DISABLE_CHECKS",
    help="Pylint checks to disable, separated by commas."
    "\f\nThe checks migrated to ruff are disabled from the ruff configuration files too "
    "using their equivalent ruff codes.",
    **new_extra_kwargs,
)
@click.option(
    "--oca-hooks-disable-checks",
    type=CSVStringParamType(),
    callback=merge_tuples,
    envvar="OCA_HOOKS_DISABLE_CHECKS",
    help="OCA Hooks checks to disable, separated by commas.",
    **new_extra_kwargs,
)
@click.option(
    "--ruff-disable-checks",
    type=CSVStringParamType(),
    callback=merge_tuples,
    envvar="RUFF_DISABLE_CHECKS",
    help="Ruff checks to disable, separated by commas.",
    **new_extra_kwargs,
)
@click.option(
    "--additional-builtins",
    type=CSVStringParamType(),
    callback=merge_tuples,
    envvar="LINT_ADDITIONAL_BUILTINS",
    help="Names to treat as builtins, separated by commas."
    "\f\nUse it for code that is not run as a module, so the linters stop reporting the names "
    "injected at runtime as undefined, e.g. records, env, etc. in an Odoo server action."
    "\f\nThis parameter is related to 'pylint', 'flake8' and 'ruff' hooks",
    **new_extra_kwargs,
)
@click.option(
    "--skip-string-normalization",
    "-S",
    envvar="BLACK_SKIP_STRING_NORMALIZATION",
    is_flag=True,
    default=False,
    show_default=True,
    help="If '-t fix' is enabled, "
    "don't normalize string quotes or prefixes '' -> \"\""
    "\f\nThis parameter is related to 'black' hook",
    **new_extra_kwargs,
)
@click.option(
    "--precommit-hooks-type",
    "-t",
    type=CSVChoice(PRECOMMIT_HOOKS_TYPE),
    default=["all", "-fix"],
    multiple=True,
    callback=precommit_hooks_type_callback,
    show_default=True,
    envvar="PRECOMMIT_HOOKS_TYPE",
    help="Pre-commit configuration file to run hooks, separated by commas. "
    "\f\nprefix '-' means that the option will be removed. "
    "\f\n*Mandatory: Stable hooks that needs to be fixed (Affecting build status). "
    "\f\n*Optional: Optional hooks that could be fixed later. "
    "(No affects build status almost '--fail-optional' is set). "
    "\f\n*Experimental: Experimental hooks that only to test. (No affects build status). "
    "\f\n*Fix: Hooks auto fixing source code (Affects build status). "
    "\f\n*All: All configuration files to run hooks. ",
    **new_extra_kwargs,
)
@click.option(
    "--install",
    type=click.BOOL,
    is_flag=True,
    default=False,
    help="Install the pre-commit script"
    "\f\nUsing this option a '.git/hooks/pre-commit' will be created"
    "\f\nNow your command 'git commit' will run 'pre-commit-vauxoo --diff' before to commit",
    **new_extra_kwargs,
)
@click.option(
    "--autofixes-commit-by-module",
    envvar="PRECOMMIT_AUTOFIXES_COMMIT_BY_MODULE",
    type=click.BOOL,
    is_flag=True,
    default=False,
    show_default=True,
    help="Commit the changes made by the autofix hooks, one commit per module"
    "\f\nIt is the standard way of reviewing a massive reformat: a commit per module, "
    "titled '[REF] module_name: Run autofixes from pre-commit-vauxoo' and listing the "
    "checks that fixed it, linked to their documentation"
    "\f\nIt needs a clean working tree, since the changes not committed yet would be "
    "committed as if an autofix had made them, and it enables the 'fix' hooks",
    **new_extra_kwargs,
)
@click.option(
    "--version",
    type=click.BOOL,
    is_flag=True,
    default=False,
    help="Show the version of this package",
    **new_extra_kwargs,
)
@click.option(
    "--odoo-version",
    envvar="VERSION",
    type=click.STRING,
    help="Odoo version used for the repository."
    "\f\nIt enables/disables the version-dependent checks in the generated configuration "
    "files (e.g. the ruff ODOO* checks) and maps the ruff target-version python value.",
    **new_extra_kwargs,
)
@click.option(
    "--is-project-for-apps",
    type=click.BOOL,
    default=False,
    help="It is a project for apps (manifest with price) enabling special pylint checks",
    envvar="PRECOMMIT_IS_PROJECT_FOR_APPS",
    **new_extra_kwargs,
)
@click.option(
    "--only-cp-cfg",
    type=click.BOOL,
    is_flag=True,
    default=False,
    help="Only copy configuration files without running the pre-commit script",
    **new_extra_kwargs,
)
@click.option(
    "--compatibility-version",
    default="10.10.10.10.10.10.10.10.10.10",
    envvar="LINT_COMPATIBILITY_VERSION",
    type=CompatibilityVersionType(),
    help="""Defines the compatibility and behavior level for each linter tooling.

This parameter controls how aggressive or modern the enabled linters, formatters, and autofixes are.
Each position in the version represents a specific tool and its behavior level.

Lower values prioritize backward compatibility and minimal diffs.
Higher values enable newer versions, stricter rules, and more aggressive autofixes.

Default: 10.10.10.10.10.10.10.10.10.10

Example:
* 0.0.0.0.0.0.0 → Using zero 0 or not defined will use the latest behavior ever
* 10.10.10.10.10.10.10 → Freeze old behavior <=2025 year (safe, backward-compatible)
* 20.20.20.20.20.20.20 → Enable new 2026 behaviors and aggressive autofixes
* (future changes may add more values)
* Mixed values (e.g. 10.20.10.20.0.20) allow fine-grained control per tool

Tool order:
🟢 1. Prettier (20 → Enable XML aggressive whitespace fixes)
🟢 2. OCA hooks https://github.com/OCA/odoo-pre-commit-hooks
    (20 → rm py headers, rm unused logger, change xml id position first, change xml bool/integer to eval,
     add xml-header-missing uppercase, mv README.md to README.rst,
     change py _('translation') to self.env._('translation'), rm manifest superfluous keys, rm field-string-redundant)
🟢 3. ESLint
🟢 4. Black / Autoflake (30 → Use ruff instead. It also migrates to ruff the mandatory and optional
    pylint/flake8 checks and the OCA hooks fixit autofixes (rm py headers, rm unused logger,
    change py _('translation') to self.env._('translation'), rm manifest superfluous keys,
    rm field-string-redundant) already implemented in ruff, disabling them from the original tool)
🟢 5. pre-commit framework
🟢 6. Pylint/pylint-odoo
🟢 7. flake8

⚠️ Higher values or empty valuesmay introduce formatting changes, stricter linting,
or non-backward-compatible fixes (especially for XML, Python, and JS files).""",
    **new_extra_kwargs,
)
def main(*args, **kwargs):
    """pre-commit-vauxoo run pre-commit with custom validations and configuration files"""
    version = kwargs.pop("version", None)
    if version:
        pre_commit_vauxoo.show_version()
        return
    pre_commit_vauxoo.main(*args, **kwargs)
