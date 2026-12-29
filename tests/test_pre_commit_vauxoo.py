from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
from configparser import ConfigParser
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from distutils.dir_util import copy_tree  # pylint:disable=deprecated-module

import pytest
from click.testing import CliRunner
from jinja2 import Environment, FileSystemLoader
from plumbum import local
from pylint.config.config_initialization import _config_initialization
from pylint.lint import PyLinter, Run
from yaml import Loader, load

from pre_commit_vauxoo import logging_colored, pre_commit_vauxoo, version_check
from pre_commit_vauxoo.cli import main
from pre_commit_vauxoo.hooks.check_commit_msg import (
    check_commit_messages_since_version,
    check_commit_msg_file,
    get_invalid_commit_messages,
    resolve_commit_message_base_ref,
    validate_commit_message_header,
)
from pre_commit_vauxoo.pre_commit_vauxoo import (
    CFG_NO_RUFF_SUBFOLDER,
    CFG_RUFF_SUBFOLDER,
    CFG_SUBFOLDER,
    SCOPE_LAST_COMMIT,
    SCOPE_LAST_COMMITS,
    get_scope_files,
    parse_matrix_compatibility,
)

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "src" / "pre_commit_vauxoo" / "cfg"
TEST_PATH = Path(__file__).resolve().parents[0]


@pytest.fixture(
    params=[None, "0.0.0.0.0.0.0.0", "10.10.10.10.10.10.10.10", "20.20.20.20.20.20.20.20", "30.30.30.30.30.30.30.30"]
)
def env_mode(request, monkeypatch):
    if request.param is None:
        monkeypatch.delenv("LINT_COMPATIBILITY_VERSION", raising=False)
    else:
        monkeypatch.setenv("LINT_COMPATIBILITY_VERSION", request.param)
    return request.param


# ODOO checks from ruff-odoo (see the .ruff*.toml.jinja templates)
# Version-dependent gating is now handled by ruff-odoo's internal logic via --odoo-version;
# all version-scoped checks are always in select/ignore lists, ruff filters them at runtime
VERSIONED_MANDATORY_CHECKS = {
    "deprecated-inselect-operator",
    "deprecated-name-get",
    "manifest-summary-multiline",
    "no-raise-unlink",
    "prefer-env-attribute",  # deprecated-self-cr, autofixable but mandatory (see .ruff.toml)
}
# The translation-* family was optional in pylint-odoo, so it is one of the families the
# optional configuration used to select and .ruff.toml selects now
VERSIONED_OPTIONAL_CHECKS = {
    "translation-contains-variable",
    "translation-format-interpolation",
    "translation-format-truncated",
    "translation-fstring-interpolation",
    "translation-too-few-args",
    "translation-too-many-args",
    "translation-unsupported-format",
}
VERSIONED_AUTOFIX_CHECKS = {"deprecated-self-cr", "prefer-env-translation", "translation-not-lazy"}
RUFF_TOML_FILENAMES = (".ruff.toml", ".ruff-experimental.toml", ".ruff-autofix.toml")


@pytest.fixture(
    name="ruff_odoo_version_use_case",
    params=[
        # odoo_version, expected checks in .ruff.toml (should be all regardless of version),
        # expected autofix ignored checks (none: ODW8161/ODW8165/ODW8301 gating is handled
        # internally by ruff-odoo via --odoo-version, so they are never in the ignore list)
        (None, VERSIONED_MANDATORY_CHECKS, set()),
        ("master", VERSIONED_MANDATORY_CHECKS, set()),
        ("13.0", VERSIONED_MANDATORY_CHECKS, set()),
        ("14.0", VERSIONED_MANDATORY_CHECKS, set()),
        ("15.0", VERSIONED_MANDATORY_CHECKS, set()),
        ("17.0", VERSIONED_MANDATORY_CHECKS, set()),
        ("saas-18.2", VERSIONED_MANDATORY_CHECKS, set()),
        ("19.0", VERSIONED_MANDATORY_CHECKS, set()),
        ("20.0", VERSIONED_MANDATORY_CHECKS, set()),
    ],
    ids=lambda use_case: "odoo-%s" % (use_case[0] or "none"),
)
def fixture_ruff_odoo_version_use_case(request):
    return request.param


@pytest.fixture(
    name="ruff_py_target_use_case",
    params=[
        # CLI extra arguments, expected ruff target-version
        ([], "py314"),  # No version defined uses the latest python version of the mapping
        (["--odoo-version", "12.0"], "py37"),  # odoo 12.0/13.0 use python 3.6 but ruff min is py37
        (["--odoo-version", "13.0"], "py37"),
        (["--odoo-version", "saas-13.5"], "py38"),  # saas jumps to the next odoo serie (14.0)
        (["--odoo-version", "14.0"], "py38"),
        (["--odoo-version", "15.0"], "py38"),
        (["--odoo-version", "16.0"], "py310"),
        (["--odoo-version", "17.0"], "py310"),
        (["--odoo-version", "saas-17.4"], "py312"),  # saas jumps to the next odoo serie (18.0)
        (["--odoo-version", "18.0"], "py312"),
        (["--odoo-version", "19.0"], "py312"),
        (["--odoo-version", "20.0"], "py314"),
        (["--odoo-version", "21.0"], "py314"),  # Newer than the mapping uses the latest python version
    ],
    ids=lambda use_case: (
        "%s-%s"
        % (
            "-".join(arg for arg in use_case[0] if not arg.startswith("--")) or "default",
            use_case[1],
        )
    ),
)
def fixture_ruff_py_target_use_case(request):
    return request.param


def render_template(odoo_version: str, template_name: str, subfolder: str = "") -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_PATH / subfolder)))
    template = env.get_template(template_name)
    return template.render(odoo_version=odoo_version)


@pytest.mark.usefixtures("env_mode")
class TestPreCommitVauxoo:
    def strip_ansi(self, text: str) -> str:
        return ANSI_ESCAPE_RE.sub("", text)

    def setup_method(self, method):
        self.old_environ = os.environ.copy()
        self.original_work_dir = Path.cwd()
        self.tmp_dir = os.path.realpath(tempfile.mkdtemp(suffix="_pre_commit_vauxoo"))
        os.chdir(self.tmp_dir)
        self.runner = CliRunner()
        self.src_path = os.path.join(Path(Path(os.path.realpath(__file__)).parent).parent, "resources")
        self.create_dummy_repo(self.src_path, self.tmp_dir)
        self.maxDiff = None
        os.environ["EXCLUDE_AUTOFIX"] = "module_autofix1/"
        # No test should reach pypi.org, the version check has its own tests
        os.environ[version_check.SKIP_ENVVAR] = "1"

    def create_dummy_repo(self, src_path, dest_path):
        copy_tree(src_path, dest_path)
        subprocess.check_call(["git", "init", dest_path, "--initial-branch=main"])
        # Notice we needed a previous os.chdir to repository directory
        subprocess.check_call(["git", "add", "-A"])

    def teardown_method(self, method):
        # change to original work dir
        os.chdir(self.original_work_dir)
        # Cleanup temporary files
        if Path(self.tmp_dir).is_dir() and self.tmp_dir != "/":
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
        # reset environment variables
        os.environ.clear()
        os.environ.update(self.old_environ)

    @contextmanager
    def chdir(self, directory):
        original_dir = Path.cwd()
        try:
            os.chdir(directory)
            yield
        finally:
            os.chdir(original_dir)

    @contextmanager
    def custom_assert_logs(self, module, level, expected_logs, caplog):
        level_no = getattr(logging, level)

        with caplog.at_level(level_no, logger=module):
            yield
        formatted_logs = {
            self.strip_ansi(f"{record.levelname}:{record.name}:{record.getMessage()}")
            for record in caplog.records
            if record.name == module
        }
        diff = set(expected_logs) - formatted_logs
        assert not diff, f"Logs expected not raised {diff}"

    # The fixture modules carrying the findings of the checks promoted from the optional
    # configuration. Without ruff they only fail the optional run, with ruff there is no
    # optional level anymore so they fail the mandatory one. module_autofix1 is one of them
    # whenever its autofixes are excluded, which is the default of setup_method
    PROMOTED_FINDINGS_MODULES = ("module_warnings1/", "module_autofix1/")

    def exclude_lint_promoted_findings(self, *paths):
        """Set EXCLUDE_LINT so the tests asserting a clean mandatory run pass either way

        Without ruff nothing is added, so those tests keep linting exactly what they linted
        before the optional configuration was merged into the mandatory one
        """
        paths = list(paths)
        if self.uses_ruff():
            paths += [path for path in self.PROMOTED_FINDINGS_MODULES if path not in paths]
        if paths:
            os.environ["EXCLUDE_LINT"] = ",".join(paths)

    def get_pylint_messages(self):
        output = StringIO()
        with redirect_stdout(output):
            try:
                Run([
                    "--load-plugins=pylint.extensions.docstyle,pylint.extensions.mccabe,pylint_odoo",
                    "--list-msgs",
                ])
            except SystemExit as ex:
                assert not ex.code, "There was an error obtaining messages from pylint"

        output.seek(0)
        output = output.read()
        return set(re.findall(r"^:([a-z\-]+)", output, re.MULTILINE))

    def test_basic(self, caplog):
        os.environ["INCLUDE_LINT"] = os.path.join(self.tmp_dir, "module_example1")
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all"
        result = self.runner.invoke(main, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        with Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, "pyproject.toml")).open() as f_pyproject:
            assert "skip-string-normalization=false" in f_pyproject.read(), "Skip string normalization not set"

    def test_chdir(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all,-fix"
        os.chdir("module_autofix1")
        expected_logs = ["WARNING:pre-commit-vauxoo:Running in current directory 'module_autofix1'"]
        self.runner.invoke(main, [])
        with self.custom_assert_logs("pre-commit-vauxoo", level="WARNING", expected_logs=expected_logs, caplog=caplog):
            self.runner.invoke(main, [])

    def test_exclude_lint_path(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all"
        os.environ["BLACK_SKIP_STRING_NORMALIZATION"] = "false"
        self.exclude_lint_promoted_findings("module_example1/models", "module_warnings1/")
        result = self.runner.invoke(main, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        f_content = Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, "pyproject.toml")).read_text()
        assert "skip-string-normalization=false" in f_content, "Skip string normalization not set"

    def test_disable_lints(self, caplog):
        os.environ["DISABLE_PYLINT_CHECKS"] = "import-error"
        self.exclude_lint_promoted_findings()
        result = self.runner.invoke(main, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        f_content = Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, ".pylintrc")).read_text()
        assert "import-error," in f_content, "import-error was not disabled"

    def test_additional_builtins(self, caplog):
        """The names in LINT_ADDITIONAL_BUILTINS must reach pylint and flake8 so they
        stop being reported as undefined"""
        os.environ["LINT_ADDITIONAL_BUILTINS"] = "env,records"
        result = self.runner.invoke(main, ["--only-cp-cfg"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        cfg_dir = Path(self.tmp_dir) / CFG_SUBFOLDER
        assert "additional-builtins=env,records" in (cfg_dir / ".pylintrc").read_text()
        # The optional flake8 configuration was merged into .flake8 when ruff is used
        flake8_cfgs = [".flake8"] if self.uses_ruff() else [".flake8", ".flake8-optional"]
        for flake8_cfg in flake8_cfgs:
            assert "builtins = env,records" in (cfg_dir / flake8_cfg).read_text(), flake8_cfg

    def test_additional_builtins_ruff(self, caplog):
        """The names in LINT_ADDITIONAL_BUILTINS must also reach ruff"""
        if (
            parse_matrix_compatibility(os.environ.get("LINT_COMPATIBILITY_VERSION"), verbose=False)[
                "black_autoflake_matrix_value"
            ]
            < 30
        ):
            pytest.skip("Requires BLACK_AUTOFLAKE_MATRIX_VALUE >= 30")
        os.environ["LINT_ADDITIONAL_BUILTINS"] = "env,records"
        result = self.runner.invoke(main, ["--only-cp-cfg"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        cfg_dir = Path(self.tmp_dir) / CFG_SUBFOLDER
        for ruff_cfg in [".ruff.toml", ".ruff-autofix.toml"]:
            with (cfg_dir / ruff_cfg).open("rb") as f_ruff_toml:
                assert tomllib.load(f_ruff_toml)["builtins"] == ["env", "records"], ruff_cfg

    def test_exclude_autofix(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all"
        os.environ["EXCLUDE_AUTOFIX"] = "module_example1/demo/,module_autofix1/,module_warnings1/"
        os.environ["BLACK_SKIP_STRING_NORMALIZATION"] = "true"
        self.exclude_lint_promoted_findings()
        result = self.runner.invoke(main, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        with Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, "pyproject.toml")).open() as f_pyproject:
            assert "skip-string-normalization=true" in f_pyproject.read(), "Skip string normalization not set"

    def test_fail_warning(self, caplog, capfd):
        os.environ["PRECOMMIT_FAIL_OPTIONAL"] = "1"
        # "resources/module_example1/models/markupsafe_sanitized.py" sanitizes the value so the
        # markupsafe XSS check must not be raised for it: it is whitelisted from the
        # "allowed_calls" of ".bandit-optional.yml" and, once ruff replaces bandit, from the
        # "allowed-markup-calls" of ".ruff.toml"
        if self.uses_ruff():
            # There is no optional level for ruff anymore: the optional configuration only
            # carries the EXPERIMENTAL hook, which never fails the build, so the findings that
            # used to fail the optional run are the ones failing the mandatory one now
            os.environ["PRECOMMIT_HOOKS_TYPE"] = "mandatory"
            expected_logs = ["ERROR:pre-commit-vauxoo:Mandatory checks failed"]
            with self.custom_assert_logs(
                "pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog
            ):
                result = self.runner.invoke(main, [])
            assert result.exit_code == 1, "Exited without error"
            output = self.strip_ansi(capfd.readouterr().out)
            assert "unsafe-markup-use" not in output, (
                "unsafe-markup-use was raised for the sanitized Markup() call\n%s" % output
            )
            return
        # Only optional
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "optional"
        expected_logs = ["ERROR:pre-commit-vauxoo:Optional checks failed"]
        with self.custom_assert_logs("pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, [])
        assert result.exit_code == 1, "Exited without error"
        output = self.strip_ansi(capfd.readouterr().out)
        bandit_passed = re.search(r"^bandit optional\.+Passed$", output, re.MULTILINE)
        assert bandit_passed, "bandit optional did not pass\n%s" % output

    def test_rm_options(self, caplog):
        # Only mandatory
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all,-optional,-fix,-experimental"
        self.exclude_lint_promoted_findings()
        expected_logs = ["INFO:pre-commit-vauxoo:Mandatory checks passed!"]
        with self.custom_assert_logs("pre-commit-vauxoo", level="INFO", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)

    def test_install_git_hook_pre_commit(self, caplog):
        git_hook_pre_commit = os.path.join(self.tmp_dir, ".git", "hooks", "pre-commit")
        assert not Path(git_hook_pre_commit).is_file(), "File created before to install it"
        result = self.runner.invoke(main, ["--install"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert Path(git_hook_pre_commit).is_file(), "File not created"
        hook_content = Path(git_hook_pre_commit).read_text()
        assert "pre-commit-vauxoo" in hook_content, "File pre-commit not generated correctly"
        assert "--diff" in hook_content, "The git hook is not checking only the changes to be committed"
        os.environ["NOLINT"] = "1"
        exit_code = subprocess.call([
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "[FIX] module_example1: testing",
        ])
        assert not exit_code, "Exited with error_code %s" % exit_code

    def add_worktree(self, tmp_path):
        self.commit("[ADD] module_example1: initial")
        worktree_dir = os.path.realpath(tmp_path / "worktree")
        subprocess.check_call(["git", "worktree", "add", "-q", worktree_dir, "-b", "worktree-branch"])
        return worktree_dir

    def test_install_git_hook_pre_commit_worktree(self, tmp_path):
        worktree_dir = self.add_worktree(tmp_path)
        with self.chdir(worktree_dir):
            assert Path(".git").is_file(), "The '.git' of a linked worktree is expected to be a file"
            result = self.runner.invoke(main, ["--install"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        # The worktrees run the hooks of the main repository
        git_hook_pre_commit = os.path.join(self.tmp_dir, ".git", "hooks", "pre-commit")
        assert Path(git_hook_pre_commit).is_file(), "The hook was not installed in the hooks of the main repository"

    def test_install_git_hook_pre_commit_hooks_path(self):
        subprocess.check_call(["git", "config", "core.hooksPath", "custom/hooks"])
        os.chdir("module_example1")
        result = self.runner.invoke(main, ["--install"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        git_hook_pre_commit = os.path.join(self.tmp_dir, "custom", "hooks", "pre-commit")
        assert Path(git_hook_pre_commit).is_file(), "The hook was not installed in core.hooksPath"
        assert not Path(self.tmp_dir, ".git", "hooks", "pre-commit").exists(), "core.hooksPath was ignored"

    def test_copy_cfg_files_absolute_git_dir(self, tmp_path, monkeypatch):
        """git runs the hooks of a linked worktree with an absolute GIT_DIR, which made
        copier take the folder of the configuration templates for a repository"""
        worktree_dir = self.add_worktree(tmp_path)
        with self.chdir(worktree_dir):
            git_dir = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], text=True).strip()
            monkeypatch.setenv("GIT_DIR", git_dir)
            # copier runs git with the environment plumbum copied when it was imported
            with local.env(GIT_DIR=git_dir):
                result = self.runner.invoke(main, ["--only-cp-cfg"])
                assert local.env["GIT_DIR"] == git_dir, "The environment of the caller was not restored"
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert Path(worktree_dir, ".config", ".pre-commit-config.yaml").is_file(), "Configuration files not copied"

    def test_commit_msg_valid_single_module(self):
        commit_msg_path = os.path.join(self.tmp_dir, ".git", "COMMIT_EDITMSG")
        Path(commit_msg_path).write_text("[FIX] module_example1: correct typo\n\nBody\n", encoding="utf-8")

        assert check_commit_msg_file(commit_msg_path, repo_root=self.tmp_dir)

    def test_commit_msg_valid_multiple_modules(self):
        commit_msg_path = os.path.join(self.tmp_dir, ".git", "COMMIT_EDITMSG")
        Path(commit_msg_path).write_text(
            "[IMP] module_example1, module_warnings1: improve shared logic\n", encoding="utf-8"
        )

        assert check_commit_msg_file(commit_msg_path, repo_root=self.tmp_dir)

    def test_commit_msg_valid_multiple_tags(self):
        errors = validate_commit_message_header(
            "[MIG,FIX] module_example1: migrate and fix behavior", repo_root=self.tmp_dir
        )
        assert not errors

    def test_commit_msg_valid_multiple_tags_with_slash(self):
        errors = validate_commit_message_header(
            "[REM/MOV] module_example1: move deprecated code", repo_root=self.tmp_dir
        )
        assert not errors

    def test_commit_msg_valid_multiple_modules_with_slash(self):
        errors = validate_commit_message_header(
            "[IMP] module_example1/module_warnings1: improve shared logic", repo_root=self.tmp_dir
        )
        assert not errors

    def test_commit_msg_invalid_unknown_module(self):
        errors = validate_commit_message_header("[FIX] missing_module: fix bug", repo_root=self.tmp_dir)
        assert any("Unknown module or file target(s): missing_module" in error for error in errors)
        assert any("Use one or more targets separated by ',' or '/'." in error for error in errors)

    def test_commit_msg_invalid_format(self):
        errors = validate_commit_message_header("module_example1: fix bug", repo_root=self.tmp_dir)
        assert errors[:3] == [
            "Invalid commit message header.",
            "Expected format: [TAG] module_name[,module_name2]: concise summary",
            "You can also use multiple tags or targets separated by ',' or '/'.",
        ]
        assert errors[3].startswith("Allowed tags are:")
        assert "[FIX] bug fixes" in errors[3]

    def test_commit_msg_invalid_tag_help(self):
        errors = validate_commit_message_header("[BAD] module_example1: fix bug", repo_root=self.tmp_dir)
        assert any("Invalid tag(s): [BAD]." in error for error in errors)
        invalid_tag_error = next(error for error in errors if "Invalid tag(s): [BAD]." in error)
        assert "Use one or more tags separated by ',' or '/'." in invalid_tag_error
        assert "[FIX] bug fixes" in invalid_tag_error
        assert "[IMP] incremental improvements to existing behavior" in invalid_tag_error
        assert "[MIG] migrating a module or project changes to another Odoo version" in invalid_tag_error
        assert "[REF] refactoring existing code without changing expected behavior" in invalid_tag_error

    def test_commit_msg_valid_mig_tag(self):
        errors = validate_commit_message_header("[MIG] module_example1: migrate to 18.0", repo_root=self.tmp_dir)
        assert not errors

    def test_commit_msg_valid_global_target(self):
        errors = validate_commit_message_header("[MOV] *: move shared logic to base module", repo_root=self.tmp_dir)
        assert not errors

    def test_commit_msg_valid_file_target(self):
        file_target = os.path.join(self.tmp_dir, "custom_script.py")
        Path(file_target).write_text("print('hello')\n", encoding="utf-8")
        errors = validate_commit_message_header(
            "[MIG] custom_script.py: adjust package metadata", repo_root=self.tmp_dir
        )
        assert not errors

    def test_commit_msg_valid_merge_without_target(self):
        errors = validate_commit_message_header(
            "[MERGE] Forward-port changes from 16.0 to 18.0 up to 94948e424",
            repo_root=self.tmp_dir,
        )
        assert not errors

    def test_commit_msg_invalid_composite_merge_still_requires_target(self):
        errors = validate_commit_message_header("[MERGE/FIX] some automatic text", repo_root=self.tmp_dir)
        assert errors[:3] == [
            "Invalid commit message header.",
            "Expected format: [TAG] module_name[,module_name2]: concise summary",
            "You can also use multiple tags or targets separated by ',' or '/'.",
        ]
        assert errors[3].startswith("Allowed tags are:")

    def test_resolve_commit_message_base_ref_prefers_stable_remote_url(self):
        subprocess.check_call([
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "[FIX] module_example1: initial baseline",
        ])
        subprocess.check_call(["git", "branch", "18.0"])
        subprocess.check_call(["git", "remote", "add", "origin", "git@example.com:project.git"])
        subprocess.check_call(["git", "remote", "add", "devremote", "git@example.com:dev/project.git"])
        subprocess.check_call(["git", "update-ref", "refs/remotes/origin/18.0", "HEAD"])
        subprocess.check_call(["git", "update-ref", "refs/remotes/devremote/18.0", "HEAD"])

        assert resolve_commit_message_base_ref("18.0") == "origin/18.0"

    def test_resolve_commit_message_base_ref_falls_back_to_local_branch(self):
        subprocess.check_call([
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "[FIX] module_example1: initial baseline",
        ])
        subprocess.check_call(["git", "branch", "18.0"])
        subprocess.check_call(["git", "remote", "add", "origin", "git@example.com:dev/project.git"])
        subprocess.check_call(["git", "update-ref", "refs/remotes/origin/18.0", "HEAD"])

        assert resolve_commit_message_base_ref("18.0") == "18.0"

    def test_get_invalid_commit_messages_since_base(self):
        subprocess.check_call([
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "[FIX] module_example1: initial baseline",
        ])
        subprocess.check_call(["git", "branch", "18.0"])
        Path(os.path.join(self.tmp_dir, "custom_file.txt")).write_text("content\n", encoding="utf-8")
        subprocess.check_call(["git", "add", "custom_file.txt"])
        subprocess.check_call([
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "[BAD] custom_file.txt: invalid tag",
        ])

        invalid_commits = get_invalid_commit_messages("18.0", self.tmp_dir)
        assert len(invalid_commits) == 1
        assert invalid_commits[0]["subject"] == "[BAD] custom_file.txt: invalid tag"

    def commit(self, message, allow_empty=True):
        cmd = [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@vauxoo.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ]
        if allow_empty:
            cmd.insert(-2, "--allow-empty")
        subprocess.check_call(cmd)

    def add_remote(self, name, url, version="18.0"):
        subprocess.check_call(["git", "remote", "add", name, url])
        subprocess.check_call(["git", "update-ref", f"refs/remotes/{name}/{version}", "HEAD"])

    def test_base_ref_given_explicitly_wins(self, capsys):
        """What CI passes, because inferring is the wrong thing to do there"""
        self.commit("[FIX] module_example1: initial baseline")
        self.add_remote("stb", "git@example.com:vauxoo/project.git")
        os.environ[pre_commit_vauxoo.BASE_REF_ENVVAR] = "stb/18.0"

        assert resolve_commit_message_base_ref("19.0", scope=SCOPE_LAST_COMMITS) == "stb/18.0"
        # Reported before the run, not after: it decides what gets checked
        assert "given explicitly" in capsys.readouterr().out

    def test_base_ref_given_explicitly_must_exist(self):
        self.commit("[FIX] module_example1: initial baseline")
        os.environ[pre_commit_vauxoo.BASE_REF_ENVVAR] = "stb/does-not-exist"

        with pytest.raises(UserWarning, match="does not exist"):
            resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMITS)

    def test_stable_remote_beats_the_vauxoo_namespace(self, capsys):
        """A vauxoo URL is not proof of stable: ircodoo keeps its own at ircanada"""
        self.commit("[FIX] module_example1: initial baseline")
        self.add_remote("stb", "git@example.com:ircanada/project.git")
        self.add_remote("nhomar", "git@git.vauxoo.com:vauxoo/project.git")
        self.add_remote("dev", "git@example.com:vauxoo-dev/project.git")

        assert resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMITS) == "stb/18.0"
        assert "skipping the dev fork dev" in capsys.readouterr().out

    def test_vauxoo_namespace_beats_any_other_remote(self):
        """Without a stb remote the namespace decides, so oca never wins by name"""
        self.commit("[FIX] module_example1: initial baseline")
        self.add_remote("oca", "git@example.com:OCA/project.git")
        self.add_remote("vauxoo", "git@example.com:Vauxoo/project.git")

        assert resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMITS) == "vauxoo/18.0"

    def test_only_dev_remotes_refuses_without_a_terminal(self):
        """It would ask, but CI has nobody to answer and must not hang on a prompt"""
        self.commit("[FIX] module_example1: initial baseline")
        self.add_remote("dev", "git@example.com:vauxoo-dev/project.git")
        self.add_remote("other", "git@example.com:someone-dev/project.git")

        with pytest.raises(UserWarning, match="--last-commits=REMOTE/BRANCH"):
            resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMITS)

    def test_ci_clone_of_a_dev_fork_skips_quietly(self, capsys):
        """The pipeline of a fork: its only remote is the fork, holding only the branch built

        Locally a stable remote is always there, so this only ever failed in CI.
        """
        self.commit("[FIX] module_example1: initial baseline")
        self.add_remote("origin", "https://git.example.com/vauxoo-dev/project.git", version="18.0-feature-dev")

        assert not resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMITS)
        assert "stable ref 18.0 was not found" in capsys.readouterr().out
        assert check_commit_messages_since_version(repo_root=self.tmp_dir, version="18.0") is True

    def test_resolve_commit_message_base_ref_last_commit_scope(self):
        self.commit("[FIX] module_example1: initial baseline")
        self.commit("[FIX] module_example1: second one")
        subprocess.check_call(["git", "branch", "18.0"])

        assert resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMIT) == "HEAD~1"

    def test_resolve_commit_message_base_ref_last_commit_scope_without_parent(self):
        self.commit("[FIX] module_example1: initial baseline")
        subprocess.check_call(["git", "branch", "18.0"])

        # The root commit has no parent, so the stable branch answers instead
        assert resolve_commit_message_base_ref("18.0", scope=SCOPE_LAST_COMMIT) == "18.0"

    def test_last_commits_scope_reports_every_file_since_stable(self):
        self.commit("[FIX] module_example1: initial baseline")
        subprocess.check_call(["git", "branch", "18.0"])
        for name in ("first.txt", "second.txt"):
            Path(os.path.join(self.tmp_dir, name)).write_text("content\n", encoding="utf-8")
            subprocess.check_call(["git", "add", name])
            self.commit(f"[ADD] {name}: new file", allow_empty=False)
        os.environ["VERSION"] = "18.0"

        assert get_scope_files(SCOPE_LAST_COMMITS, self.tmp_dir) == ["first.txt", "second.txt"]
        # The last commit alone only reports its own file
        assert get_scope_files(SCOPE_LAST_COMMIT, self.tmp_dir) == ["second.txt"]

    def test_last_commits_scope_validates_every_commit_message(self, capsys):
        self.commit("[FIX] module_example1: initial baseline")
        subprocess.check_call(["git", "branch", "18.0"])
        self.commit("[BAD] module_example1: invalid tag")
        self.commit("[FIX] module_example1: valid one")

        # capsys and not redirect_stdout: a StringIO leaves sys.stdout.encoding as None
        # and the git output decoding of the hook fails on it
        assert not check_commit_messages_since_version(
            repo_root=self.tmp_dir, version="18.0", scope=SCOPE_LAST_COMMITS
        )
        assert "[BAD] module_example1: invalid tag" in capsys.readouterr().out

        # The last commit scope only looks at HEAD, which is a valid one
        assert check_commit_messages_since_version(repo_root=self.tmp_dir, version="18.0", scope=SCOPE_LAST_COMMIT)

    def test_commit_msg_range_hook_config(self):
        """The commit message range check is a repository-wide hook, never the git hook
        validating the single message being written (vx-check-commit-msg)"""
        self.runner.invoke(main, ["--only-cp-cfg"])
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        mandatory_content = (cfg_subfolder / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        optional_content = (cfg_subfolder / ".pre-commit-config-optional.yaml").read_text(encoding="utf-8")

        assert "vx-check-commit-msg" not in mandatory_content
        assert "vx-check-commit-msg" not in optional_content
        if self.uses_ruff():
            # The optional hooks were converged into the mandatory configuration
            assert "vx-check-commit-log" in mandatory_content
            assert "vx-check-commit-log" not in optional_content
        else:
            assert "vx-check-commit-log" in optional_content

    def test_semgrep_gitlab_sast_hook_is_experimental(self):
        """The GitLab SAST rules are an experimental check: reported, never gating a build"""
        self.runner.invoke(main, ["--only-cp-cfg"])
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        optional_content = (cfg_subfolder / ".pre-commit-config-optional.yaml").read_text(encoding="utf-8")
        mandatory_content = (cfg_subfolder / ".pre-commit-config.yaml").read_text(encoding="utf-8")

        # Like the other experimental checks, it only exists in the ruff tier
        assert ("https://github.com/semgrep/semgrep" in optional_content) is self.uses_ruff()
        assert ("--config=.config/.semgrep-gitlab-sast.yml" in optional_content) is self.uses_ruff()
        assert "semgrep" not in mandatory_content
        # The rules travel with the hook that reads them
        assert (cfg_subfolder / ".semgrep-gitlab-sast.yml").is_file() is self.uses_ruff()
        if self.uses_ruff():
            rules = load((cfg_subfolder / ".semgrep-gitlab-sast.yml").read_text(encoding="utf-8"), Loader=Loader)[
                "rules"
            ]
            assert len({rule["id"] for rule in rules}) == len(rules), "A rule id repeated would be dropped by semgrep"

    def test_semgrep_gitlab_sast_reports_the_regex_dos(self):
        """The finding the semgrep-sast job of GitLab reports on a vauxoo project"""
        if not shutil.which("semgrep"):
            pytest.skip("semgrep is not installed")
        if not self.uses_ruff():
            pytest.skip("The hook and its rules only exist in the ruff tier")
        self.runner.invoke(main, ["--only-cp-cfg"])
        source = Path(self.tmp_dir) / "validation.js"
        source.write_text(
            "function check(req, res) {\n    return /^\\d+$/.test(req.query.month);\n}\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                shutil.which("semgrep"),
                "--quiet",
                "--metrics=off",
                "--no-rewrite-rule-ids",
                "--config",
                str(Path(self.tmp_dir) / CFG_SUBFOLDER / ".semgrep-gitlab-sast.yml"),
                str(source),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert "nodejs_scan.javascript-dos-rule-regex_dos" in result.stdout

    def test_semgrep_odoo_rules_travel_with_the_hook(self):
        """The Odoo rules are a file of their own, read by the same experimental semgrep hook"""
        self.runner.invoke(main, ["--only-cp-cfg"])
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        optional_content = (cfg_subfolder / ".pre-commit-config-optional.yaml").read_text(encoding="utf-8")

        assert ("--config=.config/.semgrep-odoo.yml" in optional_content) is self.uses_ruff()
        assert (cfg_subfolder / ".semgrep-odoo.yml").is_file() is self.uses_ruff()
        if self.uses_ruff():
            rules = load((cfg_subfolder / ".semgrep-odoo.yml").read_text(encoding="utf-8"), Loader=Loader)["rules"]
            assert [rule["id"] for rule in rules] == ["odoo.mass-assignment-request-dict"]

    def test_semgrep_odoo_mass_assignment_request_dict(self):
        """A dictionary of the request given whole to create or write is reported, a filtered one is not"""
        if not shutil.which("semgrep"):
            pytest.skip("semgrep is not installed")
        if not self.uses_ruff():
            pytest.skip("The hook and its rules only exist in the ruff tier")
        self.runner.invoke(main, ["--only-cp-cfg"])
        controllers_dir = Path(self.tmp_dir) / "my_module" / "controllers"
        controllers_dir.mkdir(parents=True)
        source = controllers_dir / "main.py"
        shutil.copy(TEST_PATH / "data_ruff" / "semgrep_odoo_mass_assignment_use_cases.txt", source)
        source_lines = source.read_text(encoding="utf-8").splitlines()
        expected_marked = {
            number + 2 for number, line in enumerate(source_lines) if line.strip().startswith("# ruleid:")
        }
        expected_clean = {number + 2 for number, line in enumerate(source_lines) if line.strip().startswith("# ok:")}
        result = subprocess.run(
            [
                shutil.which("semgrep"),
                "--quiet",
                "--metrics=off",
                "--disable-version-check",
                "--no-rewrite-rule-ids",
                "--json",
                "--config",
                str(Path(self.tmp_dir) / CFG_SUBFOLDER / ".semgrep-odoo.yml"),
                str(source),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        findings = json.loads(result.stdout)["results"]
        assert {finding["check_id"] for finding in findings} == {"odoo.mass-assignment-request-dict"}
        marked = {finding["end"]["line"] for finding in findings}
        assert expected_marked
        assert expected_clean
        assert expected_marked == marked
        assert not expected_clean & marked

    def test_check_commit_messages_since_version_passes_without_version(self):
        assert check_commit_messages_since_version(repo_root=self.tmp_dir, version="") is True

    def test_autofixes(self, caplog):
        # Remove the 'index' from diff since that it changes for each test and strip spaces or tabs
        index_re = re.compile(r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+.*\n|[ \t]+$", flags=re.MULTILINE)
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all"
        os.environ["EXCLUDE_AUTOFIX"] = ""
        expected_logs = ["ERROR:pre-commit-vauxoo:Autofix checks reformatted"]
        with self.custom_assert_logs("pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, [])
        # The fixture modules are linted here (their autofixes are what this test asserts), so
        # with ruff the promoted checks fail the mandatory run too and its status adds up. What
        # is asserted is the autofix, through the log above and the diff below
        expected_exit_code = 2 if self.uses_ruff() else 1
        assert result.exit_code == expected_exit_code, "Exited without error"
        result = subprocess.run(["git", "diff", self.tmp_dir], capture_output=True, text=True, check=False)
        diff_output = index_re.sub("", result.stdout)
        black_autoflake_matrix_value = parse_matrix_compatibility(
            os.environ.get("LINT_COMPATIBILITY_VERSION"), verbose=False
        )["black_autoflake_matrix_value"]
        if black_autoflake_matrix_value <= 10:
            # Few autofixes 10
            diff_module_autofix_expected_path = TEST_PATH / "diffs" / "module_autofix1_expected_10.diff"
        elif black_autoflake_matrix_value <= 20:
            # More autofixes 20
            diff_module_autofix_expected_path = TEST_PATH / "diffs" / "module_autofix1_expected_20.diff"
        else:
            # More autofixes 30
            diff_module_autofix_expected_path = TEST_PATH / "diffs" / "module_autofix1_expected_30.diff"
        diff_module_autofix_expected = index_re.sub("", diff_module_autofix_expected_path.read_text())
        # diff_module_autofix_expected_path.write_text(diff_output)  # Uncomment to update the diff files
        assert diff_output == diff_module_autofix_expected, "Autofixes applied different to expected"

    def test_uninstallable(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "all"
        uninstallable_path = os.path.join(self.tmp_dir, "module_uninstallable")
        result = self.runner.invoke(main, ["-p", uninstallable_path])
        assert not result.exit_code, "Uninstallable module should not have been linted. Exited with error %s - %s" % (
            result,
            result.output,
        )

    def test_exclude_only_uninstallable(self, caplog):
        repo_path = posixpath.join(self.tmp_dir, "repo")
        repo_sub_path = posixpath.join(self.tmp_dir, "repo_sub")

        Path(repo_path).mkdir()
        Path(repo_sub_path).mkdir()

        Path(os.path.join(repo_path, "__manifest__.py")).write_text("{'installable': False}")

        self.runner.invoke(main, [])
        with Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, ".pre-commit-config.yaml")).open() as config_fd:
            config = load(config_fd, Loader)

        pattern = re.compile(config["exclude"])
        assert pattern.search(posixpath.join(repo_path, "models", "res_partner.py"))
        assert pattern.search(posixpath.join(repo_sub_path, "wizard", "invoice_send.py")) is None

    def test_disable_oca_hooks(self, caplog):
        expected_disabled = {"random-msg1", "random-msg2"}
        os.environ["OCA_HOOKS_DISABLE_CHECKS"] = ",".join(expected_disabled)
        self.runner.invoke(main, [])
        oca_hooks_cfg_paths = [
            Path(self.tmp_dir) / CFG_SUBFOLDER / ".oca_hooks.cfg",
            Path(self.tmp_dir) / CFG_SUBFOLDER / ".oca_hooks-autofix.cfg",
        ]
        for oca_hooks_cfg_path in oca_hooks_cfg_paths:
            config = ConfigParser(inline_comment_prefixes=("#", ";"))
            config.read(oca_hooks_cfg_path)
            disable_raw = config.get("MESSAGES_CONTROL", "disable")
            disabled = {item.strip(", ") for item in disable_raw.replace("\n", "").split(",") if item.strip()}
            assert expected_disabled.issubset(disabled), (
                f"random-msg was supposed to be disabled for {oca_hooks_cfg_path} through the corresponding environment variable"
            )

    def test_oca_hooks_config(self, caplog):
        self.runner.invoke(main, ["--only-cp-cfg"])
        # The oca-checks hooks were converged into the mandatory configuration when ruff is used
        config_filename = ".pre-commit-config.yaml" if self.uses_ruff() else ".pre-commit-config-optional.yaml"
        with (Path(self.tmp_dir) / CFG_SUBFOLDER / config_filename).open() as config_fd:
            config = load(config_fd, Loader)
        oca_hooks = [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"].startswith("oca-checks")]
        assert oca_hooks, f"Expected oca-checks hooks in {config_filename}"
        for hook in oca_hooks:
            assert f"--config={CFG_SUBFOLDER}/.oca_hooks.cfg" in hook.get("args", []), (
                f"{hook['id']} should read the generated .oca_hooks.cfg to honor the disabled checks"
            )

    def test_eslint_security_config(self):
        """The experimental eslint-plugin-security hook is only offered with ruff and keeps its eslint pinned"""
        self.runner.invoke(main, ["--only-cp-cfg"])
        cfg_dir = Path(self.tmp_dir) / CFG_SUBFOLDER
        with (cfg_dir / ".pre-commit-config-optional.yaml").open() as config_fd:
            config = load(config_fd, Loader)
        hooks = [
            (repo, hook)
            for repo in config["repos"]
            for hook in repo["hooks"]
            if hook["id"] == "eslint" and "eslint-plugin-security" in hook.get("name", "")
        ]
        if not self.uses_ruff():
            assert not hooks, "eslint-plugin-security is only configured for the ruff variant"
            return
        assert len(hooks) == 1, "Expected one eslint-plugin-security hook in the optional configuration"
        repo, hook = hooks[0]
        assert (cfg_dir / ".eslintrc-security.config.mjs").is_file()
        assert f"--config={CFG_SUBFOLDER}/.eslintrc-security.config.mjs" in hook["args"]
        # The dependencies of a hook replace the ones of the repo, so eslint must move with the rev
        assert f"eslint@{repo['rev'].lstrip('v')}" in hook["additional_dependencies"]
        # The folders that are not installed in production only add noise to a security check
        for skipped in ("tests/", "migrations/", "test_staging/"):
            assert re.search(hook["exclude"], f"module/{skipped}tour.test.js"), skipped
        assert not re.search(hook["exclude"], "module/static/src/app.js")

    def test_disable_ruff_checks(self, caplog):
        if (
            parse_matrix_compatibility(os.environ.get("LINT_COMPATIBILITY_VERSION"), verbose=False)[
                "black_autoflake_matrix_value"
            ]
            < 30
        ):
            pytest.skip("Requires BLACK_AUTOFLAKE_MATRIX_VALUE >= 30")
        self.runner.invoke(main, ["--only-cp-cfg"])
        ruff_toml = Path(self.tmp_dir) / CFG_SUBFOLDER / ".ruff-autofix.toml"
        with ruff_toml.open("rb") as f_ruff_toml:
            data = tomllib.load(f_ruff_toml)
            original_ignore = set(data["lint"]["ignore"])
            assert "print" not in data["lint"]["ignore"], (
                "print (T201) should not be in ruff ignore when RUFF_DISABLE_CHECKS is not set"
            )
            os.environ["RUFF_DISABLE_CHECKS"] = "print"
            self.runner.invoke(main, ["--only-cp-cfg"])
            f_ruff_toml.seek(0)
            data = tomllib.load(f_ruff_toml)
            disable_ignore = set(data["lint"]["ignore"])
            diff = disable_ignore - original_ignore
            assert {"print"} == diff, "print (T201) should be in ruff ignore when RUFF_DISABLE_CHECKS is set"

    def test_disable_pylint_checks_migrated_to_ruff(self, caplog):
        if (
            parse_matrix_compatibility(os.environ.get("LINT_COMPATIBILITY_VERSION"), verbose=False)[
                "black_autoflake_matrix_value"
            ]
            < 30
        ):
            pytest.skip("Requires BLACK_AUTOFLAKE_MATRIX_VALUE >= 30")
        # manifest-required-author (ODC8101) and invalid-commit (ODE8102) come from pylint-odoo,
        # dangerous-default-value (B006) and print-used (T201) come from pylint.
        # translation-required has no ruff equivalent so it should not add any ruff code
        expected_ruff_codes = {"B006", "ODC8101", "ODE8102", "T201"}
        ruff_toml_filenames = RUFF_TOML_FILENAMES
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        self.runner.invoke(main, ["--only-cp-cfg"])
        for ruff_toml_filename in ruff_toml_filenames:
            with (cfg_subfolder / ruff_toml_filename).open("rb") as f_ruff_toml:
                ruff_ignore = set(tomllib.load(f_ruff_toml)["lint"]["ignore"])
            assert not expected_ruff_codes & ruff_ignore, (
                f"The ruff codes should not be in {ruff_toml_filename} ignore when PYLINT_DISABLE_CHECKS is not set"
            )
        os.environ["PYLINT_DISABLE_CHECKS"] = (
            "manifest-required-author,invalid-commit,dangerous-default-value,print-used,translation-required"
        )
        self.runner.invoke(main, ["--only-cp-cfg"])
        for ruff_toml_filename in ruff_toml_filenames:
            with (cfg_subfolder / ruff_toml_filename).open("rb") as f_ruff_toml:
                ruff_ignore = set(tomllib.load(f_ruff_toml)["lint"]["ignore"])
            assert expected_ruff_codes.issubset(ruff_ignore), (
                f"The ruff equivalent of the pylint checks should be in {ruff_toml_filename} ignore "
                "when PYLINT_DISABLE_CHECKS is set"
            )

    @staticmethod
    def uses_ruff():
        """The compatibility matrix enables ruff, so the checks migrated to it run from ruff"""
        return (
            parse_matrix_compatibility(os.environ.get("LINT_COMPATIBILITY_VERSION"), verbose=False)[
                "black_autoflake_matrix_value"
            ]
            >= 30
        )

    def skip_if_no_ruff(self):
        if not self.uses_ruff():
            pytest.skip("Requires BLACK_AUTOFLAKE_MATRIX_VALUE >= 30")

    def test_ruff_odoo_version_checks(self, ruff_odoo_version_use_case, caplog):
        """All version-scoped ODOO checks are always in select/ignore lists in templates;
        ruff-odoo's internal logic via --odoo-version handles version gating at runtime"""
        self.skip_if_no_ruff()
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        os.environ.pop("VERSION", None)
        odoo_version, expected_selected, expected_ignored = ruff_odoo_version_use_case
        argv = ["--only-cp-cfg"] + (["--odoo-version", odoo_version] if odoo_version else [])
        result = self.runner.invoke(main, argv)
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        with (cfg_subfolder / ".ruff.toml").open("rb") as f_ruff_toml:
            selected = set(tomllib.load(f_ruff_toml)["lint"]["select"])
        assert selected & VERSIONED_MANDATORY_CHECKS == expected_selected, (
            f"Wrong version-scoped checks selected in .ruff.toml for odoo version {odoo_version}"
        )
        assert selected & VERSIONED_OPTIONAL_CHECKS == VERSIONED_OPTIONAL_CHECKS, (
            "Wrong version-scoped checks promoted from the optional configuration in .ruff.toml "
            f"for odoo version {odoo_version}"
        )
        with (cfg_subfolder / ".ruff-autofix.toml").open("rb") as f_ruff_toml:
            ignored = set(tomllib.load(f_ruff_toml)["lint"]["ignore"])
        assert ignored & VERSIONED_AUTOFIX_CHECKS == expected_ignored, (
            f"Wrong version-dependent ignores in .ruff-autofix.toml for odoo version {odoo_version}"
        )

    def test_ruff_odoo_options(self, caplog):
        """The [lint.odoo] options must have the same values configured for the
        pylint-odoo checks replaced by ruff-odoo (see the [ODOOLINT] section of .pylintrc*)"""
        self.skip_if_no_ruff()
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        os.environ.pop("VERSION", None)
        result = self.runner.invoke(main, ["--only-cp-cfg", "--odoo-version", "17.0"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        with (cfg_subfolder / ".ruff.toml").open("rb") as f_ruff_toml:
            data = tomllib.load(f_ruff_toml)
        odoo_options = data["lint"]["odoo"]
        assert odoo_options["odoo-version"] == "17.0", "Wrong odoo-version in .ruff.toml"
        # Same empty default of the pylint-odoo options so both checks are inert
        assert odoo_options["category-allowed"] == [], "Wrong category-allowed in .ruff.toml"
        assert odoo_options["odoo-required-files"] == [], "Wrong odoo-required-files in .ruff.toml"
        expected_checks = {"category-allowed", "missing-odoo-file"}
        assert expected_checks.issubset(set(data["lint"]["select"])), (
            "The checks using the [lint.odoo] options are not selected in .ruff.toml"
        )
        # manifest-version-format was an optional pylint-odoo check so it uses the odoo-version
        # option (the pylint "valid-odoo-version" one), and the optional configuration it used to
        # run from was merged into this one
        assert "manifest-version-format" in set(data["lint"]["select"]), (
            "manifest-version-format is not selected in .ruff.toml"
        )
        # license-allowed and manifest-required-author were optional pylint-odoo checks configured
        # from the [ODOOLINT] section of .pylintrc-optional, whose values moved to .pylintrc
        # together with the checks
        pylintrc = ConfigParser(inline_comment_prefixes=("#", ";"))
        pylintrc.read(cfg_subfolder / ".pylintrc")
        for ruff_option, pylint_option in (
            ("license-allowed", "license-allowed"),
            ("manifest-required-authors", "manifest-required-authors"),
        ):
            expected_values = [
                value.strip()
                for value in pylintrc.get("ODOOLINT", pylint_option).replace("\n", "").split(",")
                if value.strip()
            ]
            assert odoo_options[ruff_option] == expected_values, (
                f"The [lint.odoo] {ruff_option} of .ruff.toml is not the [ODOOLINT] {pylint_option} of .pylintrc"
            )
        # manifest-deprecated-key is not configured: the ruff-odoo default already reports the
        # [ODOOLINT] manifest-deprecated-keys values gating qweb by the odoo-version option
        assert "manifest-deprecated-keys" not in odoo_options, (
            "manifest-deprecated-keys should not be configured in .ruff.toml"
        )
        expected_promoted_checks = {"license-allowed", "manifest-required-author", "manifest-deprecated-key"}
        assert expected_promoted_checks.issubset(set(data["lint"]["select"])), (
            "The checks promoted from the optional configuration are not selected in .ruff.toml"
        )

    def test_ruff_checks_by_name(self, caplog):
        """The ruff checks must be configured by name (e.g. "no-search-all") and never by
        code (e.g. "ODW8163") to keep the same names used in the .pylintrc* configuration

        Only the linter prefixes without a name equivalent (e.g. "E", "W", "F", "OAPP") are
        allowed. Selecting the checks by name requires the "preview" mode enabled and an
        unknown name is only warned by ruff (not selected) so it needs to be checked here
        """
        self.skip_if_no_ruff()
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        os.environ.pop("VERSION", None)
        result = self.runner.invoke(main, ["--only-cp-cfg", "--odoo-version", "17.0"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        for ruff_toml_filename in RUFF_TOML_FILENAMES:
            with (cfg_subfolder / ruff_toml_filename).open("rb") as f_ruff_toml:
                data = tomllib.load(f_ruff_toml)
            assert data["preview"], (
                f"The preview mode is required to select the checks by name in {ruff_toml_filename}"
            )
            checks = data["lint"].get("select", []) + data["lint"]["ignore"]
            for per_file_checks in data["lint"].get("per-file-ignores", {}).values():
                checks += per_file_checks
            codes = [check for check in checks if re.match(r"^[A-Z]+\d+$", check)]
            assert not codes, f"The checks {codes} should be configured by name in {ruff_toml_filename}"

    def test_ruff_py_target_version(self, ruff_py_target_use_case, caplog):
        """The ruff target-version must be mapped from the odoo version
        (VERSION or --odoo-version)"""
        self.skip_if_no_ruff()
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        os.environ.pop("VERSION", None)
        argv, expected_py_target = ruff_py_target_use_case
        result = self.runner.invoke(main, ["--only-cp-cfg"] + argv)
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        for ruff_toml_filename in RUFF_TOML_FILENAMES:
            with (cfg_subfolder / ruff_toml_filename).open("rb") as f_ruff_toml:
                py_target = tomllib.load(f_ruff_toml)["target-version"]
            assert py_target == expected_py_target, f"Wrong target-version in {ruff_toml_filename} for {argv}"

    # Use cases expected to be reported by the same check before the ruff migration
    # (pylint "(symbol)" and flake8 " CODE " markers) and after it (ruff "rule-name:" marker)
    RUFF_MANDATORY_USE_CASES_EXPECTED = [
        (["F401", "(unused-import)"], "unused-import"),
        (["(duplicate-value)"], "duplicate-value"),
        (["(global-statement)"], "global-statement"),
        (["F821", "(undefined-variable)"], "undefined-name"),
        (["E711", "(singleton-comparison)"], "none-comparison"),
        (["E722", "(bare-except)"], "bare-except"),
        (["(dangerous-default-value)"], "mutable-parameter-default"),
        (["(eval-used)"], "eval"),
        (["(no-else-return)"], "unnecessary-else-after-return"),
        (["E731", "(unnecessary-lambda-assignment)"], "lambda-assignment"),
        (["(consider-iterating-dictionary)"], "in-dict-keys"),
        (["(super-with-arguments)"], "redundant-super-arguments"),
        (["(logging-not-lazy)"], "logging-percent-format"),
        (["(consider-merging-isinstance)"], "duplicate-isinstance-call"),
        (["(too-many-format-args)"], "percent-format-positional-count-mismatch"),
        (["(unnecessary-ellipsis)"], "unnecessary-placeholder"),
        (["(trailing-comma-tuple)"], "trailing-comma-on-bare-tuple"),
        (["(use-yield-from)"], "yield-in-for-loop"),
        (["(expression-not-assigned)"], "useless-expression"),
        # New in ruff-odoo, pylint/flake8 had no equivalent so there is no marker to expect from them
        ([], "duplicate-field-declaration"),
    ]
    # "ambiguous-variable-name" (E741) is not listed here on purpose: the optional flake8 did
    # report it before the ruff migration and now no level does, since "l" for "line" is used
    # everywhere and the IDE fonts do tell "1" and "l" apart
    RUFF_OPTIONAL_USE_CASES_EXPECTED = [
        (["(print-used)"], "print"),
        (["(implicit-str-concat)"], "single-line-implicit-string-concatenation"),
        (["(redundant-u-string-prefix)"], "unicode-kind-prefix"),
        (["(use-implicit-booleaness-not-comparison-to-string)"], "compare-to-empty-string"),
        (["(too-complex)"], "complex-structure"),
        (["E242"], "tab-after-comma"),
        (["B008"], "function-call-in-parameter-default"),
        (["B011"], "assert-false"),
        (["(bad-docstring-quotes)"], "unconventional-docstring-quotes"),
        (["(use-dict-literal)"], "unnecessary-collection-call"),
    ]
    # The whole flake8-bandit family is ignored under "**/tests/**", so its use cases can not be
    # asserted from the file above -- that one has to live in "tests/data/" to stay out of the
    # autofixes. They get their own fixture at the repository root instead.
    RUFF_OPTIONAL_BANDIT_USE_CASES_EXPECTED = [
        # pylint-odoo reported the "except: pass" handler as except-pass, ruff reports it as the
        # flake8-bandit try-except-pass (the ruff-odoo except-pass is deprecated in favor of it)
        (["(except-pass)"], "try-except-pass"),
        # sql-injection is ignored under "tests/" and "migrations/" too, so it can not be
        # asserted from the optional use cases either
        (["(sql-injection)"], "sql-injection"),
    ]

    def run_precommit_hooks(self, hook_ids, config_file, filename):
        output = ""
        for hook_id in hook_ids:
            result = subprocess.run(
                ["pre-commit", "run", hook_id, "-c", os.path.join(CFG_SUBFOLDER, config_file), "--files", filename],
                capture_output=True,
                text=True,
                check=False,
                cwd=self.tmp_dir,
            )
            output += result.stdout + result.stderr
        return self.strip_ansi(output)

    def test_ruff_use_cases(self, caplog):
        """The use cases must be reported by the equivalent checks before the ruff
        migration (pylint and flake8+bugbear) and after it (ruff)"""
        result = self.runner.invoke(main, ["--only-cp-cfg"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        use_ruff = self.uses_ruff()
        # The optional hooks were converged into the mandatory configuration when ruff is used,
        # so the checks that used to run from the optional one are reported from there now
        optional_config_file = ".pre-commit-config.yaml" if use_ruff else ".pre-commit-config-optional.yaml"
        # The mandatory use cases can not live in "resources/" since the other tests
        # expect the mandatory checks passing for the resources modules
        mandatory_cases_fname = "ruff_mandatory_use_cases.py"
        mandatory_cases_src = TEST_PATH / "data_ruff" / "ruff_mandatory_use_cases.txt"
        shutil.copy(mandatory_cases_src, Path(self.tmp_dir) / mandatory_cases_fname)
        # Same reasoning for the bandit cases, which additionally can not sit under "tests/"
        optional_bandit_cases_fname = "ruff_optional_bandit_use_cases.py"
        optional_bandit_cases_src = TEST_PATH / "data_ruff" / "ruff_optional_bandit_use_cases.txt"
        shutil.copy(optional_bandit_cases_src, Path(self.tmp_dir) / optional_bandit_cases_fname)
        subprocess.check_call(["git", "add", "-A"])
        optional_cases_fname = posixpath.join("module_warnings1", "tests", "data", "ruff_optional_use_cases.py")
        for expected_use_cases, config_file, old_hook_ids, fname in [
            (
                self.RUFF_MANDATORY_USE_CASES_EXPECTED,
                ".pre-commit-config.yaml",
                ["flake8", "pylint_odoo"],
                mandatory_cases_fname,
            ),
            (
                self.RUFF_OPTIONAL_USE_CASES_EXPECTED,
                optional_config_file,
                ["flake8", "pylint_odoo"],
                optional_cases_fname,
            ),
            (
                self.RUFF_OPTIONAL_BANDIT_USE_CASES_EXPECTED,
                optional_config_file,
                ["flake8", "pylint_odoo"],
                optional_bandit_cases_fname,
            ),
        ]:
            hook_ids = ["ruff-check"] if use_ruff else old_hook_ids
            output = self.run_precommit_hooks(hook_ids, config_file, fname)
            for old_markers, ruff_marker in expected_use_cases:
                if use_ruff:
                    assert "%s:" % ruff_marker in output, "'%s' was not reported by ruff for %s\n%s" % (
                        ruff_marker,
                        fname,
                        output,
                    )
                else:
                    for old_marker in old_markers:
                        assert old_marker in output, "'%s' was not reported by pylint/flake8 for %s\n%s" % (
                            old_marker,
                            fname,
                            output,
                        )

    # ruff-odoo checks with no pylint/flake8 counterpart: the removed and invalid method calls are
    # compared against the ORM of the odoo-version option, so they are only reported from the
    # version where the method was removed or its signature changed
    RUFF_ODOO_METHOD_USE_CASES = {
        "17.0": ["m2m-relation-is-label"],
        "18.0": ["m2m-relation-is-label", "removed-odoo-method-call", "invalid-odoo-method-call"],
    }

    def test_ruff_odoo_method_use_cases(self, caplog):
        """The ruff-odoo checks without a pylint/flake8 counterpart must be reported as
        mandatory, the version-scoped ones only from the odoo version they apply to"""
        self.skip_if_no_ruff()
        fname = "ruff_odoo_method_use_cases.py"
        shutil.copy(TEST_PATH / "data_ruff" / "ruff_odoo_method_use_cases.txt", Path(self.tmp_dir) / fname)
        subprocess.check_call(["git", "add", "-A"])
        all_checks = set().union(*self.RUFF_ODOO_METHOD_USE_CASES.values())
        for odoo_version, expected_checks in self.RUFF_ODOO_METHOD_USE_CASES.items():
            result = self.runner.invoke(main, ["--only-cp-cfg", "--odoo-version", odoo_version])
            assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
            output = self.run_precommit_hooks(["ruff-check"], ".pre-commit-config.yaml", fname)
            for check in expected_checks:
                assert "%s:" % check in output, "'%s' was not reported for odoo %s\n%s" % (check, odoo_version, output)
            for check in all_checks - set(expected_checks):
                assert "%s:" % check not in output, "'%s' was reported for odoo %s\n%s" % (check, odoo_version, output)

    # Every security check selected by any of the three ruff configurations: the whole
    # flake8-bandit family plus the ruff-odoo sql-injection, all of them ignored inside
    # "migrations/" the same way they are ignored inside "tests/"
    RUFF_MIGRATIONS_SECURITY_CHECKS = [
        "assert",
        "exec-builtin",
        "hardcoded-password-string",
        "sql-injection",
        "eval",
        "suspicious-non-cryptographic-random-usage",
        "try-except-pass",
        "unsafe-markup-use",
    ]

    def test_ruff_migrations_security_ignored(self, caplog):
        """The security checks must not be reported inside a "migrations/" path: those
        scripts run once, on a database being upgraded, from a controlled environment"""
        self.skip_if_no_ruff()
        result = self.runner.invoke(main, ["--only-cp-cfg"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        fname = posixpath.join("module_example1", "migrations", "16.0.1.0.0", "pre-migration.py")
        migration_script = Path(self.tmp_dir) / fname
        migration_script.parent.mkdir(parents=True)
        shutil.copy(TEST_PATH / "data_ruff" / "ruff_migrations_security_use_cases.txt", migration_script)
        subprocess.check_call(["git", "add", "-A"])
        # The optional configuration only carries the EXPERIMENTAL hook, under the same
        # "ruff-check" id, so both configurations are run here. Everything that hook selects is
        # exactly what must stay silent in a migration script, so there is no finding left to
        # use as the "the file was really linted" marker: the absence of the pre-commit "no
        # files to check" message is what proves it ran over the file
        for config_file, linted_marker, hook_marker in [
            (".pre-commit-config.yaml", "none-comparison", "ruff-odoo checks"),
            (".pre-commit-config-optional.yaml", None, "EXPERIMENTAL"),
        ]:
            output = self.run_precommit_hooks(["ruff-check"], config_file, fname)
            assert hook_marker in output, "The '%s' hook did not run for %s\n%s" % (hook_marker, fname, output)
            if linted_marker:
                assert "%s:" % linted_marker in output, (
                    "'%s' was not reported for %s, so the file was not linted at all and the checks "
                    "below would not be asserted\n%s" % (linted_marker, fname, output)
                )
            else:
                assert "no files to check" not in output, (
                    "%s was not linted at all, so the checks below would not be asserted\n%s" % (fname, output)
                )
            for check in self.RUFF_MIGRATIONS_SECURITY_CHECKS:
                assert "%s:" % check not in output, "'%s' was reported inside migrations/ for %s\n%s" % (
                    check,
                    fname,
                    output,
                )

    def test_valid_pylintrc_messages(self, caplog):
        self.runner.invoke(main, ["--only-cp-cfg"])
        pylint_messages = self.get_pylint_messages()
        # The optional pylint configuration was merged into .pylintrc when ruff is used
        pylintrc_filenames = [".pylintrc"] if self.uses_ruff() else [".pylintrc", ".pylintrc-optional"]
        rc_files = [
            Path(os.path.join(self.tmp_dir, CFG_SUBFOLDER, pylintrc)).resolve() for pylintrc in pylintrc_filenames
        ]
        for rc_file in rc_files:
            config = ConfigParser(inline_comment_prefixes=("#", ";"))
            config.read(rc_file)
            for action in ["enable", "disable"]:
                if "all" in config["MESSAGES CONTROL"][action].split(","):
                    continue
                messages = [val.strip() for val in config["MESSAGES CONTROL"][action].split(",")]
                messages_set = set()
                for message in messages:
                    assert message in pylint_messages, f"{message} in {rc_file} is not a valid message"
                    assert message not in messages_set, f"Duplicate '{message}' in {rc_file}"
                    messages_set.add(message)

    def test_special_char_filename(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "mandatory"
        fname_wrong = os.path.join(self.tmp_dir, "module_example1", "leéme.rst")
        with Path(fname_wrong).open("w"):
            pass
        subprocess.check_call(["git", "add", "-A"])
        expected_logs = ["ERROR:pre-commit-vauxoo:Mandatory checks failed"]
        with self.custom_assert_logs("pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, [])
        assert result.exit_code == 1, "Exited without error"

    def test_special_char_dirname(self, caplog):
        os.environ["PRECOMMIT_HOOKS_TYPE"] = "mandatory"
        dirname_wrong = os.path.join(self.tmp_dir, "module_example1", "moisé")
        Path(dirname_wrong).mkdir()
        fname = os.path.join(dirname_wrong, "empty_file.txt")
        with Path(fname).open("w"):
            pass
        subprocess.check_call(["git", "add", "-A"])
        expected_logs = ["ERROR:pre-commit-vauxoo:Mandatory checks failed"]
        with self.custom_assert_logs("pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, [])
        assert result.exit_code == 1, "Exited without error"

    def assert_apps_checks_enabled(self, enabled, msg):
        use_ruff = self.uses_ruff()
        cfg_subfolder = Path(self.tmp_dir) / CFG_SUBFOLDER
        pylintrc_content = (cfg_subfolder / ".pylintrc").read_text()
        if not use_ruff:
            assert ("category-allowed-app" not in pylintrc_content) == enabled, msg
            return
        # With ruff the app checks are always disabled from pylint (migrated to OAPP*)
        assert "category-allowed-app" in pylintrc_content, msg
        with (cfg_subfolder / ".ruff.toml").open("rb") as f_ruff_toml:
            ruff_lint = tomllib.load(f_ruff_toml)["lint"]
        apps_checks = {"category-allowed-app", "manifest-required-key-app", "missing-odoo-file-app"}
        assert (apps_checks <= set(ruff_lint["select"])) == enabled, msg
        assert ("OAPP" in ruff_lint["ignore"]) != enabled, msg
        with (cfg_subfolder / ".ruff-autofix.toml").open("rb") as f_ruff_toml:
            autofix_ignore = tomllib.load(f_ruff_toml)["lint"]["ignore"]
        assert ("OAPP" in autofix_ignore) != enabled, msg

    def test_apps_checks_disable(self, caplog):
        os.environ["PRECOMMIT_IS_PROJECT_FOR_APPS"] = "True"
        self.runner.invoke(main, [])
        self.assert_apps_checks_enabled(True, "app checks disabled for a project for apps")

        os.environ["PRECOMMIT_IS_PROJECT_FOR_APPS"] = "False"
        self.runner.invoke(main, [])
        self.assert_apps_checks_enabled(False, "app checks enabled for a project for non apps")

        os.environ.pop("PRECOMMIT_IS_PROJECT_FOR_APPS")
        self.runner.invoke(main, [])
        self.assert_apps_checks_enabled(False, "app checks enabled for a project for non apps (default value)")

    @pytest.mark.parametrize(
        ("odoo_version", "expected_deprecated_modules"),
        [
            ("13.0", "openerp.osv,pdb,pudb,ipdb,bs4"),
            ("20.0", "openerp.osv,pdb,pudb,ipdb,bs4,pytz"),
        ],
    )
    def test_deprecated_modules_config(self, odoo_version, expected_deprecated_modules):
        result = self.runner.invoke(main, ["--only-cp-cfg", "--odoo-version", odoo_version])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)

        expected_by_file = {
            ".pylintrc": set(expected_deprecated_modules.split(",")) - {"openerp.osv"},
        }
        for pylintrc, expected_modules in expected_by_file.items():
            config = ConfigParser(inline_comment_prefixes=("#", ";"))
            config.read(os.path.join(self.tmp_dir, CFG_SUBFOLDER, pylintrc))
            deprecated_modules = {
                item.strip()
                for item in config.get("IMPORTS", "deprecated-modules").replace("\n", "").split(",")
                if item.strip()
            }
            assert expected_modules.issubset(deprecated_modules)

        config = ConfigParser(inline_comment_prefixes=("#", ";"))
        config.read(os.path.join(self.tmp_dir, CFG_SUBFOLDER, ".pylintrc"))
        enabled = {
            item.strip() for item in config["MESSAGES CONTROL"]["disable"].replace("\n", "").split(",") if item.strip()
        }
        assert "deprecated-module" not in enabled

    @pytest.mark.parametrize(
        "version,manifest_deprecated_keys",
        [
            ("14.0", ["active", "description"]),
            ("15.0", ["active", "description"]),
            ("16.0", ["active", "description", "qweb"]),
            ("17.0", ["active", "description", "qweb"]),
        ],
    )
    def test_pylint_cfg(self, version, manifest_deprecated_keys, tmp_path):
        # The no_ruff template is the one this checks: with ruff enabled the check is
        # reported by ruff instead, so its pylint counterpart is no longer enabled
        cfg_content = render_template(version, ".pylintrc-optional.jinja", CFG_NO_RUFF_SUBFOLDER)
        cfg_file = tmp_path / ".pylintrc-optional"
        cfg_file.write_text(cfg_content, encoding="utf-8")

        linter = PyLinter()
        linter.load_default_plugins()
        _config_initialization(linter, [], config_file=cfg_file)
        assert linter.is_message_enabled("manifest-deprecated-key"), "'manifest-deprecated-key' check not enabled"
        assert manifest_deprecated_keys == linter.config.manifest_deprecated_keys, (
            f"{version} should be manifest-deprecated-keys={','.join(manifest_deprecated_keys)}"
        )

    def test_cfg_templates_do_not_encode_use_ruff(self):
        """The two folders are the only place the ruff condition may live

        A file name carrying a jinja expression can not be opened, completed or grepped
        the way any other file in the repository is, and a use_ruff left inside a
        template would contradict the folder it sits in.
        """
        assert (TEMPLATE_PATH / CFG_RUFF_SUBFOLDER).is_dir()
        assert (TEMPLATE_PATH / CFG_NO_RUFF_SUBFOLDER).is_dir()
        for template_path in TEMPLATE_PATH.rglob("*"):
            if template_path.is_dir():
                continue
            assert "{%" not in template_path.name, f"{template_path} has a jinja expression in its name"
            if template_path.suffix == ".jinja":
                assert "use_ruff" not in template_path.read_text(encoding="utf-8"), (
                    f"{template_path} still checks use_ruff, which its folder already decides"
                )

    def git_call(self, *args):
        subprocess.check_call(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@vauxoo.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=self.tmp_dir,
        )

    def git_commit_all(self, message="[FIX] module_example1: testing"):
        self.git_call("add", "-A")
        self.git_call("commit", "-q", "-m", message)

    def write_file(self, relpath, content="# comment\n"):
        fname = Path(self.tmp_dir) / relpath
        with fname.open("a", encoding="utf-8") as f_content:
            f_content.write(content)
        return relpath

    def invoke_scope(self, monkeypatch, argv):
        """Invoke the CLI without running the real hooks

        The configuration files and the hooks are not needed to check which files are
        sent to "pre-commit run", so they are stubbed to keep these tests fast
        """
        commands = []

        def stub_subprocess_call(command, *args, **kwargs):
            commands.append(command)
            return 0

        monkeypatch.setattr(pre_commit_vauxoo, "subprocess_call", stub_subprocess_call)
        monkeypatch.setattr(pre_commit_vauxoo, "copy_cfg_files", lambda *args, **kwargs: None)
        result = self.runner.invoke(main, argv)
        run_commands = [command for command in commands if command[1] == "run"]
        return result, run_commands

    def scope_files(self, run_command):
        """Files sent to "pre-commit run" relative to the repository or None if it runs '--all'"""
        if "--files" not in run_command:
            return None
        files = run_command[run_command.index("--files") + 1 : run_command.index("-c")]
        # "as_posix" is required since that windows separates the paths with "\"
        return sorted(Path(os.path.relpath(fname, self.tmp_dir)).as_posix() for fname in files)

    def test_get_files_keeps_names_outside_ascii(self):
        """git quotes those names unless asked not to, and a quoted name does not exist

        Without "-z", "modulo_ñ.py" comes back as the literal '"modulo_\\303\\261.py"',
        quotes included, so every hook is handed a path that is not there and reports
        nothing about the file.
        """
        self.git_commit_all()
        special = Path(self.tmp_dir) / "module_example1" / "modulo_ñ.py"
        special.write_text("# coding: utf-8\n", encoding="utf-8")
        subprocess.check_call(["git", "add", str(special)])

        files = pre_commit_vauxoo.get_files(os.path.join(self.tmp_dir, "module_example1"))

        assert "module_example1/modulo_ñ.py" in files
        assert not [name for name in files if "\\" in name or name.startswith('"')]

    def test_get_files_deduplicates_a_merge_conflict(self):
        """A file with a merge conflict is listed once, not once per stage of the index

        "git ls-files" reports a conflicted path three times, one per stage of the index
        (the common ancestor, "ours" and "theirs"), so the hooks would be handed the very
        same file three times
        """
        self.git_commit_all()
        conflicted = "module_example1/__init__.py"
        self.git_call("switch", "-q", "-c", "conflicting")
        self.write_file(conflicted, "# theirs\n")
        self.git_commit_all("[FIX] module_example1: theirs")
        self.git_call("switch", "-q", "-")
        self.write_file(conflicted, "# ours\n")
        self.git_commit_all("[FIX] module_example1: ours")
        with pytest.raises(subprocess.CalledProcessError):
            self.git_call("merge", "-q", "conflicting")
        stages = subprocess.check_output(["git", "ls-files", "--", conflicted], cwd=self.tmp_dir).decode()
        assert stages.splitlines().count(conflicted) == 3, "The conflict did not duplicate the file in the index"

        files = pre_commit_vauxoo.get_files(os.path.join(self.tmp_dir, "module_example1"))

        assert files.count(conflicted) == 1, "The conflicted file is listed once per stage"

    def test_format_command_collapses_the_files_list(self):
        """The logged command counts the files it does not print

        A scope can cover hundreds of files, which logs a wall of paths that buries the
        rest of the output
        """
        files = ["module_example1/file%d.py" % index for index in range(25)]
        command = ["pre-commit", "run", "--color=always", "--files"] + files + ["-c", ".pre-commit-config.yaml"]

        logged = pre_commit_vauxoo.format_command(command)

        assert logged.startswith("pre-commit run --color=always --files module_example1/file0.py ")
        assert "module_example1/file9.py" in logged, "The first files are not printed"
        assert "module_example1/file10.py" not in logged, "The whole list is printed"
        assert "... and 15 more files" in logged, "The hidden files are not counted"
        assert logged.endswith("-c .pre-commit-config.yaml"), "The options after the files are lost"

    def test_format_command_keeps_a_short_files_list(self):
        """A list that fits is printed whole: it is what says which files were checked"""
        files = ["module_example1/file%d.py" % index for index in range(3)]
        command = ["pre-commit", "run", "--files"] + files + ["-c", ".pre-commit-config.yaml"]

        assert pre_commit_vauxoo.format_command(command) == " ".join(command)

    def test_format_command_without_files(self):
        """A command that sends no files is logged as it is run"""
        command = ["git", "commit", "--no-verify", "-m", "[FIX] module_example1: something"]

        assert pre_commit_vauxoo.format_command(command) == " ".join(command)

    def test_pre_commit_of_the_same_environment(self, monkeypatch, tmp_path):
        """The "pre-commit" installed next to the package is used, even if the PATH has another or none

        pipx installs it in the environment of the package but doesn't add it to the PATH
        """
        self.git_commit_all()
        pre_commit_bin = tmp_path / "pre-commit"
        pre_commit_bin.touch()
        monkeypatch.setattr(pre_commit_vauxoo.sys, "executable", str(tmp_path / "python"))
        commands = []
        monkeypatch.setattr(pre_commit_vauxoo, "subprocess_call", lambda command: commands.append(command) or 0)

        result = self.runner.invoke(main, [])

        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert {command[1] for command in commands} == {"install-hooks", "run"}, "Some commands were not run"
        assert {command[0] for command in commands} == {str(pre_commit_bin)}, "Another pre-commit was used"

    def test_scope_default_is_all(self, monkeypatch):
        """Running the command without a scope delegates the whole repository to pre-commit

        The file list belongs to the scope options only. Without one, "--all" is what is
        sent, so nothing is printed and pre-commit resolves the files itself
        """
        self.git_commit_all()
        self.write_file("module_example1/__init__.py")
        result, run_commands = self.invoke_scope(monkeypatch, [])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert run_commands, "The hooks were not run"
        for run_command in run_commands:
            assert "--all" in run_command, "The default scope is not the whole repository"
            assert self.scope_files(run_command) is None, "The default scope is listing the files"

    def test_scope_last_commit(self, monkeypatch):
        """'--last-commit' only checks the files of the last commit"""
        self.git_commit_all()
        self.write_file("module_example1/models/models.py")
        self.git_commit_all("[FIX] module_example1: last commit change")
        # Changes not committed are not part of the last commit
        self.write_file("module_warnings1/models/models.py")
        result, run_commands = self.invoke_scope(monkeypatch, ["--last-commit"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert run_commands, "The hooks were not run"
        for run_command in run_commands:
            assert self.scope_files(run_command) == ["module_example1/models/models.py"], (
                "'--last-commit' is not checking the files of the last commit"
            )

    def test_scope_diff(self, monkeypatch):
        """'--diff' checks the staged, unstaged and untracked changes but not the committed ones"""
        self.git_commit_all()
        unstaged = self.write_file("module_example1/models/models.py")
        staged = self.write_file("module_warnings1/models/models.py")
        self.git_call("add", staged)
        untracked = self.write_file("module_example1/new_file.py")
        result, run_commands = self.invoke_scope(monkeypatch, ["--diff"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert run_commands, "The hooks were not run"
        for run_command in run_commands:
            assert self.scope_files(run_command) == sorted([unstaged, staged, untracked]), (
                "'--diff' is not checking the staged, unstaged and untracked changes"
            )

    def test_scope_diff_without_changes(self, monkeypatch, caplog):
        """'--diff' without changes does not run the hooks at all"""
        self.git_commit_all()
        expected_logs = ["WARNING:pre-commit-vauxoo:There are no files to check for '--diff'. Nothing to do."]
        with self.custom_assert_logs("pre-commit-vauxoo", level="WARNING", expected_logs=expected_logs, caplog=caplog):
            result, run_commands = self.invoke_scope(monkeypatch, ["--diff"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert not run_commands, "The hooks were run without files to check"

    def test_scope_paths_precedence(self, monkeypatch, caplog):
        """'-p/--paths' has precedence over the scope parameters"""
        self.git_commit_all()
        self.write_file("module_warnings1/models/models.py")
        expected_logs = [
            "WARNING:pre-commit-vauxoo:Conflicting parameters: '--diff' is ignored "
            "since that '-p/--paths' has precedence over it"
        ]
        with self.custom_assert_logs("pre-commit-vauxoo", level="WARNING", expected_logs=expected_logs, caplog=caplog):
            result, run_commands = self.invoke_scope(monkeypatch, ["--diff", "-p", "module_example1"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert run_commands, "The hooks were not run"
        for run_command in run_commands:
            files = self.scope_files(run_command)
            assert "module_example1/__init__.py" in files, "'-p/--paths' is not checking its own files"
            assert "module_warnings1/models/models.py" not in files, "'--diff' was not ignored"

    def test_scope_from_subdirectory(self, monkeypatch, caplog):
        """The scope has precedence over the current directory checking the whole repository"""
        self.git_commit_all()
        changed = self.write_file("module_warnings1/models/models.py")
        self.git_commit_all("[FIX] module_warnings1: last commit change")
        expected_logs = [
            "WARNING:pre-commit-vauxoo:Running '--last-commit' for the whole repository "
            "even if the current directory is 'module_example1'"
        ]
        with self.chdir("module_example1"):
            with self.custom_assert_logs(
                "pre-commit-vauxoo", level="WARNING", expected_logs=expected_logs, caplog=caplog
            ):
                result, run_commands = self.invoke_scope(monkeypatch, ["--last-commit"])
        assert not result.exit_code, "Exited with error %s - %s" % (result, result.output)
        assert run_commands, "The hooks were not run"
        for run_command in run_commands:
            assert self.scope_files(run_command) == [changed], "The current directory has precedence over the scope"

    def git_config_user(self):
        """Configure the user of the repository

        The "git commit" of '--autofixes-commit-by-module' runs without the "-c"
        overrides "git_call" uses, the same way the user runs it
        """
        self.git_call("config", "user.name", "Test")
        self.git_call("config", "user.email", "test@vauxoo.com")
        self.git_call("config", "commit.gpgsign", "false")

    def git_log_messages(self):
        """The messages of the commits of the repository, newest first"""
        output = subprocess.check_output(
            ["git", "log", "--format=%B%x00"], cwd=self.tmp_dir, stderr=subprocess.DEVNULL
        ).decode()
        return [message.strip() for message in output.split("\0") if message.strip()]

    def test_autofixes_commit_by_module(self, caplog):
        """The autofixes are committed by module, listing the checks that fixed each one"""
        self.git_config_user()
        self.git_commit_all("[ADD] module_example1: initial commit")
        # A trailing whitespace is fixed by the same hook no matter the compatibility version
        self.write_file("module_warnings1/models/models.py", "# trailing whitespace   \n")
        self.git_commit_all("[FIX] module_warnings1: trailing whitespace to autofix")
        result = self.runner.invoke(main, ["-t", "fix", "--autofixes-commit-by-module"])
        assert result.exit_code == 1, "Exited without reporting the reformat %s" % result.output
        messages = self.git_log_messages()
        autofix_headers = {
            message.splitlines()[0]: message
            for message in messages
            if message.splitlines()[0].endswith(pre_commit_vauxoo.AUTOFIX_COMMIT_SUMMARY)
        }
        assert autofix_headers, "The autofixes were not committed\n%s" % "\n".join(messages)
        module_message = next(
            (message for header, message in autofix_headers.items() if header.startswith("[REF] module_warnings1:")),
            None,
        )
        assert module_message, "The autofixes of 'module_warnings1' were not committed\n%s" % "\n".join(
            autofix_headers
        )
        # Whatever the tool that fixed it was, the message names it and links its documentation
        assert re.search(r"^- Autofix \[[\w-]+\]\(https://\S+\)$", module_message, re.MULTILINE), (
            "The autofixes of the module are not linked to their documentation\n%s" % module_message
        )
        for header in autofix_headers:
            assert not validate_commit_message_header(header, repo_root=self.tmp_dir), (
                "The commit message generated is rejected by the commit message check\n%s" % header
            )
        # Everything the hooks changed is committed, only the generated files are left
        uncommitted_paths = pre_commit_vauxoo.get_autofix_uncommitted_paths(self.tmp_dir)
        assert not uncommitted_paths, "The autofixes were not committed entirely: %s" % uncommitted_paths

    def test_autofixes_commit_by_module_uncommitted_changes(self, caplog):
        """'--autofixes-commit-by-module' refuses to run with changes not committed yet"""
        self.git_config_user()
        self.git_commit_all("[ADD] module_example1: initial commit")
        self.write_file("module_warnings1/models/models.py")
        expected_logs = [
            "ERROR:pre-commit-vauxoo:'--autofixes-commit-by-module' needs a working tree with no changes "
            "to know what the autofixes changed.\n"
            "Commit or stash the following path(s) and run the same command again:\n"
            "module_warnings1/models/models.py"
        ]
        with self.custom_assert_logs("pre-commit-vauxoo", level="ERROR", expected_logs=expected_logs, caplog=caplog):
            result = self.runner.invoke(main, ["-t", "fix", "--autofixes-commit-by-module"])
        assert result.exit_code == 1, "Exited without error %s - %s" % (result, result.output)
        assert not self.git_log_messages()[0].endswith("Run autofixes from pre-commit-vauxoo"), (
            "The autofixes were committed with changes not committed yet"
        )

    def test_autofix_commit_target(self):
        """Every changed path is committed for the module it belongs to"""
        module_path = Path(self.tmp_dir) / "module_example1"
        hidden_path = Path(self.tmp_dir) / ".github"
        hidden_path.mkdir(exist_ok=True)
        (Path(self.tmp_dir) / "README.rst").write_text("readme\n", encoding="utf-8")
        use_cases = [
            ("module_example1/models/models.py", "module_example1"),
            ("module_example1/__manifest__.py", "module_example1"),
            # A file at the root of the repository is a valid target by itself
            ("README.rst", "README.rst"),
            # A hidden folder is not a module and the commit message check rejects it
            (".github/workflows/test.yml", "various"),
            # A file an autofix renamed away is not a valid target anymore
            ("README.md", "various"),
        ]
        assert module_path.is_dir(), "The dummy repository has no module to check"
        for path, expected_target in use_cases:
            target = pre_commit_vauxoo.autofix_commit_target(path, self.tmp_dir)
            assert target == expected_target, "'%s' committed for '%s' instead of '%s'" % (
                path,
                target,
                expected_target,
            )

    def test_parse_ruff_fixes(self):
        """The rules ruff fixed are read from its '--show-fixes' output"""
        output = (
            "Fixed 4 errors:\n"
            "- module_example1/models/models.py:\n"
            "    2 × unused-import (F401)\n"
            "    1 × attribute-string-redundant (ODW8113)\n"
            "- module_example1/__manifest__.py:\n"
            "    1 × manifest-superfluous-key (ODC8116)\n"
            "\nFixed 4 errors.\n"
        )
        assert pre_commit_vauxoo.parse_ruff_fixes(output) == {
            "module_example1/models/models.py": {
                # An upstream ruff rule is documented in the ruff site
                "unused-import": "https://docs.astral.sh/ruff/rules/unused-import/",
                # An Odoo one from ruff-odoo is documented in the fork site
                "attribute-string-redundant": "https://vauxoo.github.io/ruff-odoo/rules/attribute-string-redundant/",
            },
            "module_example1/__manifest__.py": {
                "manifest-superfluous-key": "https://vauxoo.github.io/ruff-odoo/rules/manifest-superfluous-key/"
            },
        }, "The rules ruff fixed were not read from its output"

    def test_parse_oca_checks(self):
        """The checks the OCA hooks fixed are read from their output

        They report the line and the column only when they know them
        """
        output = (
            "module_example1/views/views.xml:59: xml-redundant-module-name Redundant module name\n"
            "module_example1/views/views.xml:59:4: xml-tag-position The expected attributes order is\n"
            "module_example1/__manifest__.py: prefer-readme-rst The README.md file should be README.rst\n"
            'Use `<menuitem id="menu_root"` instead\n'
        )
        assert pre_commit_vauxoo.parse_oca_checks(output) == {
            "module_example1/views/views.xml": {
                "xml-redundant-module-name": pre_commit_vauxoo.OCA_HOOKS_DOC_URL,
                "xml-tag-position": pre_commit_vauxoo.OCA_HOOKS_DOC_URL,
            },
            "module_example1/__manifest__.py": {"prefer-readme-rst": pre_commit_vauxoo.OCA_HOOKS_DOC_URL},
        }, "The checks the OCA hooks reported were not read from their output"

    def test_build_autofix_commit_message(self):
        """The commit message links every check to its documentation"""
        message = pre_commit_vauxoo.build_autofix_commit_message(
            "module_example1",
            {
                "unused-import": "https://docs.astral.sh/ruff/rules/unused-import/",
                # A tool that does not report the check it fixed is linked by itself
                "ruff-format": "https://docs.astral.sh/ruff/formatter/",
            },
        )
        assert message == (
            "[REF] module_example1: Run autofixes from pre-commit-vauxoo\n"
            "\n"
            "- Autofix [ruff-format](https://docs.astral.sh/ruff/formatter/)\n"
            "- Autofix [unused-import](https://docs.astral.sh/ruff/rules/unused-import/)\n"
        ), "Unexpected commit message\n%s" % message
        assert not validate_commit_message_header(message.splitlines()[0], repo_root=self.tmp_dir), (
            "The commit message generated is rejected by the commit message check"
        )


class TestHooksType:
    """The hooks types a run selects: 'PRECOMMIT_HOOKS_TYPE=${PRECOMMIT_HOOKS_TYPE},-optional' of the CI of the
    projects must not select none of them when the variable is not set, a run that checks nothing ends green"""

    @pytest.fixture(autouse=True)
    def clean_cwd(self, tmp_path, monkeypatch):
        # A repository of its own, not this one: its variables.sh exports PRECOMMIT_HOOKS_TYPE
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PRECOMMIT_HOOKS_TYPE", raising=False)

    def selected(self, monkeypatch, value=None, args=()):
        if value is not None:
            monkeypatch.setenv("PRECOMMIT_HOOKS_TYPE", value)
        ctx = main.make_context("pre-commit-vauxoo", ["--only-cp-cfg", *args])
        return set(ctx.params["precommit_hooks_type"])

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, {"mandatory", "optional", "experimental"}),
            ("all", {"mandatory", "optional", "fix", "experimental"}),
            ("all,-fix", {"mandatory", "optional", "experimental"}),
            ("mandatory", {"mandatory"}),
            ("all,-optional", {"mandatory", "fix", "experimental"}),
            ("all,-optional,-fix,-experimental", {"mandatory"}),
            # The CI line with the variable not set: the empty item is not a type and the removal is from the default
            (",-optional", {"mandatory", "experimental"}),
            ("-optional", {"mandatory", "experimental"}),
            ("-optional,-experimental", {"mandatory"}),
            # With the variable set the line keeps meaning what it said
            ("all,-fix,-optional", {"mandatory", "experimental"}),
            ("mandatory,-optional", {"mandatory"}),
        ],
    )
    def test_the_types_a_value_selects(self, monkeypatch, value, expected):
        assert self.selected(monkeypatch, value) == expected

    def test_the_option_has_the_same_rules_as_the_variable(self, monkeypatch):
        assert self.selected(monkeypatch, args=("-t", ",-optional")) == {"mandatory", "experimental"}

    @pytest.mark.parametrize("value", ["mandatory,-mandatory", ",", "-mandatory,-optional,-experimental"])
    def test_a_value_that_leaves_no_type_is_an_error_not_a_green_run(self, monkeypatch, value):
        monkeypatch.setenv("PRECOMMIT_HOOKS_TYPE", value)
        result = CliRunner().invoke(main, ["--only-cp-cfg"])
        assert result.exit_code == 2, "Exited with %s - %s" % (result.exit_code, result.output)
        assert "nothing would be checked" in result.output


class TestVersionCheck:
    """Checks for the daily 'a newer version was released' warning"""

    # Any timestamp older than the interval, so an empty cache is always stale
    NOW = 2_000_000.0

    @pytest.fixture(autouse=True)
    def cache_in_tmp_path(self, tmp_path, monkeypatch):
        """Isolate the check from the real cache, the real environment and the network"""
        monkeypatch.delenv(version_check.SKIP_ENVVAR, raising=False)
        self.cache_path = tmp_path / "cache" / version_check.CACHE_FILENAME
        monkeypatch.setattr(version_check, "get_cache_path", lambda: str(self.cache_path))
        self.fetched = []

    def fake_fetch(self, monkeypatch, latest_version):
        def _fetch():
            self.fetched.append(latest_version)
            if isinstance(latest_version, Exception):
                raise latest_version
            return latest_version

        monkeypatch.setattr(version_check, "fetch_latest_version", _fetch)

    def test_latest_valid_version_skips_the_invalid_ones(self):
        releases = {
            "8.3.19": [{"filename": "valid.tar.gz"}],
            "8.4.0rc1": [{"filename": "prerelease.tar.gz"}],
            "8.5.0.dev1": [{"filename": "devrelease.tar.gz"}],
            "8.6.0": [{"filename": "yanked.tar.gz", "yanked": True}],
            "8.7.0": [],
            "not-a-version": [{"filename": "invalid.tar.gz"}],
            "2020.13.32-nope": [{"filename": "invalid.tar.gz"}],
        }
        assert version_check.latest_valid_version(releases) == "8.3.19"

    def test_latest_valid_version_orders_by_pep440_not_alphabetically(self):
        releases = {version: [{"filename": "any.tar.gz"}] for version in ("8.3.9", "8.3.10", "8.3.2")}
        assert version_check.latest_valid_version(releases) == "8.3.10"

    def test_latest_valid_version_without_any_valid_release(self):
        assert version_check.latest_valid_version({"1.0rc1": [{"filename": "any.tar.gz"}]}) is None
        assert version_check.latest_valid_version({}) is None

    def test_pypi_is_queried_once_a_day(self, monkeypatch):
        self.fake_fetch(monkeypatch, "9.0.0")
        assert version_check.get_latest_version(now=self.NOW) == "9.0.0"
        # Within the interval the cached value is reused without touching the network
        assert version_check.get_latest_version(now=self.NOW + version_check.CHECK_INTERVAL - 1) == "9.0.0"
        assert self.fetched == ["9.0.0"], "pypi.org was queried more than once in the same day"
        # Once the interval elapsed it is queried again
        self.fake_fetch(monkeypatch, "9.1.0")
        assert version_check.get_latest_version(now=self.NOW + version_check.CHECK_INTERVAL) == "9.1.0"

    def test_a_failed_query_keeps_the_cached_value_and_waits_a_day(self, monkeypatch):
        self.fake_fetch(monkeypatch, "9.0.0")
        version_check.get_latest_version(now=self.NOW)
        self.fetched.clear()
        self.fake_fetch(monkeypatch, OSError("no network"))
        now = self.NOW + version_check.CHECK_INTERVAL
        assert version_check.get_latest_version(now=now) == "9.0.0", "The known version was lost"
        assert version_check.get_latest_version(now=now + 1) == "9.0.0"
        assert len(self.fetched) == 1, "The failed query was retried before the interval elapsed"

    def test_a_corrupted_cache_is_ignored(self, monkeypatch):
        self.cache_path.parent.mkdir(parents=True)
        self.cache_path.write_text("}{ not json")
        self.fake_fetch(monkeypatch, "9.0.0")
        assert version_check.get_latest_version(now=self.NOW) == "9.0.0"

    def test_the_check_is_skipped_by_environment_variable(self, monkeypatch):
        monkeypatch.setenv(version_check.SKIP_ENVVAR, "1")
        self.fake_fetch(monkeypatch, "9.0.0")
        assert version_check.get_latest_version(now=self.NOW) is None
        assert not self.fetched, "pypi.org was queried with the check disabled"

    def test_message_when_outdated(self, monkeypatch):
        monkeypatch.setattr(version_check, "get_latest_version", lambda: "999.0.0")
        monkeypatch.setattr(version_check, "get_update_command", lambda: "PYTHON -m pip install -U pkg")
        message = version_check.outdated_version_message()
        assert "999.0.0" in message and "outdated" in message
        assert "PYTHON -m pip install -U pkg" in message, "The update command was not suggested"

    def test_update_command_uses_the_running_interpreter(self, monkeypatch):
        """A bare 'python' would update a different installation than the one warning"""
        monkeypatch.setattr(version_check, "IS_WINDOWS", False)
        monkeypatch.setattr(version_check, "get_python_executable", lambda: "/opt/python3.14/bin/python3.14")
        monkeypatch.setattr(version_check, "is_user_install", lambda: False)
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: True)
        assert version_check.get_update_command() == (
            "/opt/python3.14/bin/python3.14 -m pip install -U pre-commit-vauxoo"
        )

    def test_update_command_quotes_an_interpreter_with_spaces(self, monkeypatch):
        monkeypatch.setattr(version_check, "IS_WINDOWS", False)
        monkeypatch.setattr(version_check, "get_python_executable", lambda: "/Users/x/my venv/bin/python")
        monkeypatch.setattr(version_check, "is_user_install", lambda: False)
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: True)
        assert version_check.get_update_command().startswith("'/Users/x/my venv/bin/python' -m pip")

    def test_update_command_quotes_a_windows_interpreter_with_double_quotes(self, monkeypatch):
        """cmd does not understand the single quotes shlex would add to a windows path"""
        monkeypatch.setattr(version_check, "IS_WINDOWS", True)
        assert version_check.quote_executable(r"C:\Python312\python.exe") == r"C:\Python312\python.exe"
        assert version_check.quote_executable(r"C:\Program Files\Python312\python.exe") == (
            r'"C:\Program Files\Python312\python.exe"'
        )

    def test_update_command_adds_user_for_a_user_installation(self, monkeypatch):
        monkeypatch.setattr(version_check, "IS_WINDOWS", False)
        monkeypatch.setattr(version_check, "get_python_executable", lambda: "/usr/bin/python3")
        monkeypatch.setattr(version_check, "is_user_install", lambda: True)
        assert version_check.get_update_command() == "/usr/bin/python3 -m pip install --user -U pre-commit-vauxoo"

    def test_update_command_adds_sudo_for_a_read_only_installation(self, monkeypatch):
        monkeypatch.setattr(version_check, "IS_WINDOWS", False)
        monkeypatch.setattr(version_check, "get_python_executable", lambda: "/usr/bin/python3")
        monkeypatch.setattr(version_check, "is_user_install", lambda: False)
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: False)
        monkeypatch.setattr(version_check, "is_writable_install", lambda: False)
        assert version_check.get_update_command() == "sudo /usr/bin/python3 -m pip install -U pre-commit-vauxoo"

    def test_update_command_has_no_sudo_on_windows(self, monkeypatch):
        """windows has no sudo, suggesting it would send the user nowhere"""
        monkeypatch.setattr(version_check, "IS_WINDOWS", True)
        monkeypatch.setattr(version_check, "get_python_executable", lambda: r"C:\Python312\python.exe")
        monkeypatch.setattr(version_check, "is_user_install", lambda: False)
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: False)
        monkeypatch.setattr(version_check, "is_writable_install", lambda: False)
        assert version_check.get_update_command() == r"C:\Python312\python.exe -m pip install -U pre-commit-vauxoo"

    def test_a_virtualenv_is_never_a_user_installation(self, monkeypatch):
        """pip rejects --user inside a virtualenv"""
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: True)
        assert not version_check.is_user_install()

    def test_a_package_in_the_user_site_is_a_user_installation(self, monkeypatch, tmp_path):
        user_site = tmp_path / "user-site-packages"
        user_site.mkdir()
        monkeypatch.setattr(version_check, "in_virtualenv", lambda: False)
        monkeypatch.setattr(version_check, "get_user_site_dirs", lambda: [str(user_site)])
        monkeypatch.setattr(version_check, "get_package_dir", lambda: os.path.realpath(str(user_site)))
        assert version_check.is_user_install()
        monkeypatch.setattr(version_check, "get_package_dir", lambda: str(tmp_path / "other"))
        assert not version_check.is_user_install()

    def test_no_message_when_up_to_date(self, monkeypatch):
        for latest_version in (version_check.__version__, "0.0.1", None, "not-a-version"):
            monkeypatch.setattr(version_check, "get_latest_version", lambda latest=latest_version: latest)
            assert not version_check.outdated_version_message(), f"Warned against {latest_version}"

    def test_warning_is_yellow(self, monkeypatch, caplog):
        monkeypatch.setattr(version_check, "outdated_version_message", lambda: "a newer version is available")
        with caplog.at_level(logging.WARNING, logger="pre-commit-vauxoo"):
            pre_commit_vauxoo.warn_outdated_version()
        messages = [record.getMessage() for record in caplog.records]
        assert messages == [logging_colored.colorized_msg("a newer version is available", logging.WARNING)]
        assert "\033[1;33m" in messages[0], "The warning is not yellow"
