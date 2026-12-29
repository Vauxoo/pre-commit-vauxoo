#!/usr/bin/env python3
"""Check that the name of the branch says the Odoo version its variables.sh declares

A branch is named "NN.0", or "NN.0-feature-user". It is the same rule "vxci check_branch"
applies in the pipeline, so a change here has to be done there too.
"""

import os
import pathlib
import re
import subprocess
import sys

from pre_commit_vauxoo.pre_commit_vauxoo import get_is_ci, get_repo

# Set by pre-commit in the pre-push stage: the ref the server is going to receive
REMOTE_BRANCH_ENVVAR = "PRE_COMMIT_REMOTE_BRANCH"
BRANCH_REF_PREFIX = "refs/heads/"

VERSION_RE = re.compile(r"""^[ \t]*(?:export[ \t]+)?VERSION=(?:"([^"\n]*)"|'([^'\n]*)'|([^\s;#"']*))""", re.MULTILINE)
ODOO_VERSION_RE = re.compile(r"\d+\.0")
BRANCH_RE = re.compile(r"(\d+\.0)(?:-.+)?")


def read_version(repo_root):
    """VERSION as variables.sh assigns it, the last one as the shell does, or None

    The environment does not count: it could hide what the file says.
    """
    try:
        content = pathlib.Path(repo_root, "variables.sh").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    values = ["".join(groups).strip() for groups in VERSION_RE.findall(content)]
    return (values[-1] if values else "") or None


def git_line(*args):
    """The output of a git command, empty if it fails, e.g. "symbolic-ref" without a branch"""
    result = subprocess.run(["git", *args], capture_output=True, encoding="utf-8", check=False)
    return result.stdout.strip()


def get_push_destination(branch):
    """The name git is configured to push the branch with, or an empty string if it does not say

    The upstream is not enough: a branch created from "origin/18.0" tracks it, and it is not
    pushed there. "%(push)" also considers "push.default" and the refspecs of the remote.
    """
    push_format = "--format=%(push:remotename) %(push)"
    remote, _sep, ref = git_line("for-each-ref", push_format, BRANCH_REF_PREFIX + branch).partition(" ")
    prefix = f"refs/remotes/{remote}/"
    return ref.removeprefix(prefix) if ref.startswith(prefix) else ""


def get_branches():
    """The local branch and the name it has, or will have, in the server, if it is known"""
    local = git_line("symbolic-ref", "--quiet", "--short", "HEAD")
    remote_ref = os.environ.get(REMOTE_BRANCH_ENVVAR, "")
    if remote_ref:
        return local, remote_ref.removeprefix(BRANCH_REF_PREFIX)
    return local, get_push_destination(local) if local else ""


def get_problem(local, remote, version):
    """What is wrong with the name and how to fix it, or None"""
    name = remote or local
    match = BRANCH_RE.fullmatch(name)
    if match and match.group(1) == version:
        return None
    wrong = f"is for Odoo {match.group(1)}" if match else "does not start with its Odoo version"
    new_name = f"{version}-<feature>-<user>"
    if name == local:
        role, command = "branch", f"git branch -m {new_name}"
    else:
        role, command = "remote branch", f"git push <remote> {local or 'HEAD'}:{new_name}"
    return (
        f"the {role} '{name}' {wrong}; variables.sh says VERSION=\"{version}\". "
        f"Fix: name the branch {new_name} ({version} if it is the main one of that version), "
        f"e.g. `{command}`, or correct VERSION if it is the wrong one."
    )


def check_branch(repo_root):
    """Print the result of the check and return whether it passed"""
    version = read_version(repo_root)
    skipped = None
    if get_is_ci()[0]:
        # The checkout is detached there, and "vxci check_branch" has the name of the branch
        skipped = "it is a CI environment"
    elif not version:
        skipped = "variables.sh declares no VERSION, or there is no variables.sh"
    elif not ODOO_VERSION_RE.fullmatch(version):
        skipped = f'VERSION="{version}" of variables.sh is not an Odoo version such as 18.0'
    elif os.environ.get(REMOTE_BRANCH_ENVVAR, BRANCH_REF_PREFIX).startswith(BRANCH_REF_PREFIX):
        local, remote = get_branches()
        if local or remote:
            problem = get_problem(local, remote, version)
            print(problem or f"the branch '{remote or local}' matches VERSION=\"{version}\"")
            return not problem
        skipped = "HEAD is detached"
    else:
        skipped = "what is pushed is not a branch"
    print(f"nothing to check, {skipped}")
    return True


def main():
    if not check_branch(get_repo()):
        sys.exit(1)


if __name__ == "__main__":
    main()
