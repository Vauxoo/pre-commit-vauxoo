import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from pre_commit_vauxoo import pre_commit_vauxoo, version_check
from pre_commit_vauxoo.cli import main
from pre_commit_vauxoo.hooks import check_branch
from pre_commit_vauxoo.pre_commit_vauxoo import CFG_SUBFOLDER

OPTIONAL_CFG = os.path.join(CFG_SUBFOLDER, ".pre-commit-config-optional.yaml")
# What would change the answer: the CI ones skip the check and the git ones point to another repository
ENVVARS = ("CI", "CI_JOB_ID", "GITHUB_RUN_ID", "TRAVIS", check_branch.REMOTE_BRANCH_ENVVAR)


def git(*args):
    identity = ("-c", "user.name=Test", "-c", "user.email=test@vauxoo.com", "-c", "commit.gpgsign=false")
    subprocess.check_call(["git", *identity, *args])


def write_variables(content):
    Path("variables.sh").write_text(content, encoding="utf-8")


@pytest.fixture(name="repo", autouse=True)
def fixture_repo(tmp_path, monkeypatch):
    """A repository of Odoo 18.0 on the branch "18.0-fix-moy", out of any CI"""
    for envvar in ENVVARS + pre_commit_vauxoo.GIT_REPOSITORY_ENVVARS:
        monkeypatch.delenv(envvar, raising=False)
    # The configuration of whoever runs the tests must not decide where a branch is pushed
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv(version_check.SKIP_ENVVAR, "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init", "-q", "--initial-branch=18.0-fix-moy")
    write_variables('export VERSION="18.0"\n')
    git("add", "-A")
    git("commit", "-q", "-m", "[ADD] variables.sh: initial")
    return repo


@pytest.fixture(name="origin")
def fixture_origin(tmp_path):
    """A remote that already has the stable branch and one of a developer"""
    git("init", "-q", "--bare", str(tmp_path / "origin.git"))
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    git("push", "-q", "origin", "HEAD:refs/heads/18.0", "HEAD:refs/heads/18.0-fix-moy")
    git("fetch", "-q", "origin")


def run_check(capsys):
    """The exit code and the output of the hook"""
    exit_code = 0
    try:
        check_branch.main()
    except SystemExit as error:
        exit_code = error.code
    return exit_code, capsys.readouterr().out


@pytest.mark.parametrize("name", ["18.0", "18.0-fix-taxes-carlosrve", "18.0-x", "18.0-fix/taxes_2-moy"])
def test_the_names_of_the_policy(name, capsys):
    git("switch", "-q", "-C", name)
    assert not run_check(capsys)[0]


@pytest.mark.parametrize("name", ["17.0", "17.0-fix-taxes-moy", "118.0-x", "8.0"])
def test_another_version_says_branch_version_and_fix(name, capsys):
    git("switch", "-q", "-C", name)
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert f"branch '{name}' is for Odoo {name.split('-', maxsplit=1)[0]}" in output
    assert 'variables.sh says VERSION="18.0"' in output
    assert "git branch -m 18.0-<feature>-<user>" in output


@pytest.mark.parametrize(
    "name",
    ["main", "fix-taxes-18.0", "18.0_fix-moy", "18.0-", "18.0.1", "18.00", "18", "v18.0", "saas-18.0", "18.0fix"],
)
def test_a_name_out_of_the_policy(name, capsys):
    git("switch", "-q", "-C", name)
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert f"branch '{name}' does not start with its Odoo version" in output


@pytest.mark.parametrize(
    ("content", "version"),
    [
        ("export VERSION='18.0'", "18.0"),
        ("export VERSION=18.0", "18.0"),
        ("VERSION=18.0", "18.0"),
        ('export VERSION="18.0" # Odoo', "18.0"),
        ('export VERSION="18.0"\r\n', "18.0"),
        ("export VERSION=17.0\nexport VERSION=18.0", "18.0"),  # the shell keeps the last one
        ("# export VERSION=17.0", None),
        ("export ODOO_VERSION=17.0", None),
        ('export VERSION=""', None),
        ("", None),
    ],
)
def test_read_version(content, version, repo):
    write_variables(content)
    assert check_branch.read_version(repo) == version


def test_the_file_counts_not_the_environment(monkeypatch, capsys):
    monkeypatch.setenv("VERSION", "17.0")
    assert not run_check(capsys)[0]


@pytest.mark.parametrize(
    "content", ['export MAIN_APP="x"\n', 'export VERSION="saas-19.4"\n', 'export VERSION="master"\n']
)
def test_a_version_that_is_not_nn_0_is_not_compared(content, capsys):
    git("switch", "-q", "-C", "main")
    write_variables(content)
    exit_code, output = run_check(capsys)
    assert not exit_code
    assert "nothing to check" in output


def test_without_variables(capsys):
    git("switch", "-q", "-C", "main")
    Path("variables.sh").unlink()
    exit_code, output = run_check(capsys)
    assert not exit_code
    assert "nothing to check" in output


def test_detached_head(capsys):
    """Also the state of a rebase, where there is no branch to name"""
    git("switch", "-q", "--detach")
    exit_code, output = run_check(capsys)
    assert not exit_code
    assert "nothing to check" in output


def test_branch_without_commits(capsys):
    git("switch", "-q", "--orphan", "main")
    write_variables('export VERSION="18.0"\n')
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert "branch 'main'" in output


@pytest.mark.parametrize("envvar", ["CI", "CI_JOB_ID", "GITHUB_RUN_ID"])
def test_ci_is_skipped(envvar, monkeypatch, capsys):
    monkeypatch.setenv(envvar, "1")
    git("switch", "-q", "-C", "main")
    exit_code, output = run_check(capsys)
    assert not exit_code
    assert "nothing to check" in output


def test_pre_push_checks_the_remote_name(monkeypatch, capsys):
    """pre-commit exports the name the server receives, so the local one does not count"""
    git("switch", "-q", "-C", "fix")
    monkeypatch.setenv(check_branch.REMOTE_BRANCH_ENVVAR, "refs/heads/18.0-fix-moy")
    assert not run_check(capsys)[0]
    git("switch", "-q", "-C", "18.0-fix-moy")
    monkeypatch.setenv(check_branch.REMOTE_BRANCH_ENVVAR, "refs/heads/fix")
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert "remote branch 'fix'" in output
    assert "git push <remote> 18.0-fix-moy:18.0-<feature>-<user>" in output


def test_pre_push_of_a_tag(monkeypatch, capsys):
    git("switch", "-q", "-C", "fix")
    monkeypatch.setenv(check_branch.REMOTE_BRANCH_ENVVAR, "refs/tags/v1.0")
    exit_code, output = run_check(capsys)
    assert not exit_code
    assert "nothing to check" in output


@pytest.mark.usefixtures("origin")
def test_push_destination_configured_in_git(capsys):
    """A configured destination with another name is the one that reaches the server"""
    git("switch", "-q", "-C", "fix")
    git("branch", "-q", "--set-upstream-to=origin/18.0-fix-moy")
    git("config", "push.default", "upstream")
    assert not run_check(capsys)[0]
    git("config", "remote.origin.push", "refs/heads/fix:refs/heads/17.0-fix-moy")
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert "remote branch '17.0-fix-moy' is for Odoo 17.0" in output


@pytest.mark.usefixtures("origin")
def test_the_upstream_alone_is_not_the_destination(capsys):
    """A branch created from origin/18.0 tracks it, but it is not pushed there by default"""
    git("switch", "-q", "-c", "fix", "--track", "origin/18.0")
    exit_code, output = run_check(capsys)
    assert exit_code == 1
    assert "branch 'fix'" in output


@pytest.mark.parametrize("compatibility", ["10.10.10.10.10.10.10", "30.30.30.30.30.30.30"])
def test_hook_is_optional(compatibility, capfd, monkeypatch):
    """The generated configuration runs the hook, and only the one that does not affect the build status"""
    result = CliRunner().invoke(main, ["--only-cp-cfg", "--compatibility-version", compatibility])
    assert not result.exit_code, result.output
    mandatory = Path(CFG_SUBFOLDER, ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "vx-check-branch" not in mandatory
    monkeypatch.setenv("PATH", os.environ["PATH"])  # to restore it
    pre_commit_vauxoo.add_scripts_to_path()
    pre_commit = pre_commit_vauxoo.resolve_console_script("pre-commit")
    command = [pre_commit, "run", "vx-check-branch", "-c", OPTIONAL_CFG, "--files", "variables.sh"]
    assert not subprocess.call(command)
    git("switch", "-q", "-C", "17.0-fix-moy")
    capfd.readouterr()
    assert subprocess.call(command) == 1
    assert "the branch '17.0-fix-moy' is for Odoo 17.0" in capfd.readouterr().out


def test_scripts_are_found_without_the_virtualenv_active(monkeypatch):
    """The git hook calls the command by its path, so the PATH may not have the scripts of the hooks"""
    scripts_dir = str(Path(sys.executable).parent)
    monkeypatch.setenv("PATH", "other")
    pre_commit_vauxoo.add_scripts_to_path()
    pre_commit_vauxoo.add_scripts_to_path()
    # The last one, and once: whatever the PATH already resolves keeps being resolved the same way
    assert os.environ["PATH"].split(os.pathsep) == ["other", scripts_dir]
