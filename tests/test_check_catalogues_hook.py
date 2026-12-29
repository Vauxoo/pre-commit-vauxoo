"""Entry-point behaviour of the vx-check-catalogues hook and its configuration contract.

The catalogue rules themselves live in test_check_catalogues.py and
test_check_catalogues_native.py; here only how the pre-commit hook decides to run, which files it
reads and the exit code it returns.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from importlib.metadata import entry_points
from pathlib import Path
from unittest import mock

from pre_commit_vauxoo.hooks import check_catalogues

PO_HEADER = [
    "# Translation of Odoo Server.",
    "#",
    'msgid ""',
    'msgstr ""',
    '"MIME-Version: 1.0\\n"',
    '"Content-Type: text/plain; charset=UTF-8\\n"',
    '"Content-Transfer-Encoding: 8bit\\n"',
    '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"',
    "",
]


def catalogue(value):
    """One catalogue with a single translated record term; ``value`` None leaves the msgstr empty."""
    lines = [*PO_HEADER]
    if value is not None:
        lines.extend([
            "#. module: demo",
            "#: model_terms:ir.ui.view,arch_db:demo.view_form",
            'msgid "Hello"',
            f'msgstr "{value}"',
            "",
        ])
    else:
        lines.extend([
            "#. module: demo",
            "#: model_terms:ir.ui.view,arch_db:demo.view_form",
            'msgid "Hello"',
            'msgstr ""',
            "",
        ])
    return "\n".join(lines)


KINDS = {
    "header": {"generated": ["fixture"], "odoo": "0" * 40, "inputs": {}},
    "fields": {"ir.ui.view,arch_db": [["base", "model_terms"]]},
    "targets": {},
    "depends": {},
}
CONFIG = {"languages": ["es", "fr"], "i18n_extra": [], "composed_only": []}


UNSET = object()


def write_project(root, config=UNSET, kinds=UNSET, es_value="Hola", fr_value="Bonjour"):
    """A minimal configured project: one addon with catalogues, the three standard files."""
    config = CONFIG if config is UNSET else config
    kinds = KINDS if kinds is UNSET else kinds
    files = {
        "demo/__manifest__.py": repr({"name": "Demo", "depends": ["base"], "data": []}),
        "demo/i18n/demo.pot": catalogue(""),
        "demo/i18n/es.po": catalogue(es_value),
        "demo/i18n/fr.po": catalogue(fr_value),
        ".gitlab/i18n_field_kinds.json": json.dumps(kinds),
    }
    if config is not None:
        files[".gitlab/i18n_lint.json"] = json.dumps(config)
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


class TestHookEntryPoint(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def run_hook(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check_catalogues.hook_main(["--root", str(self.root), *args])
        return code, out.getvalue()

    def test_hook_does_not_run_without_i18n_lint_json(self):
        write_project(self.root, config=None)
        code, out = self.run_hook()
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_e2_e3_non_file_configuration_is_an_input_error(self):
        write_project(self.root, config=None)
        config = self.root / ".gitlab" / "i18n_lint.json"
        for kind, create, remove in (
            ("directory", config.mkdir, config.rmdir),
            ("dangling symlink", lambda: config.symlink_to("missing.json"), config.unlink),
        ):
            with self.subTest(kind=kind):
                try:
                    create()
                except OSError as error:
                    if getattr(error, "winerror", None) == 1314:
                        self.skipTest("the Windows runner cannot create symlinks")
                    raise
                try:
                    code, out = self.run_hook()
                    self.assertEqual(code, 2, out)
                    self.assertTrue(out.startswith("INPUT ERROR: "), out)
                    self.assertIn(".gitlab/i18n_lint.json", out)
                finally:
                    remove()

    @unittest.skipUnless(hasattr(os, "geteuid"), "requires POSIX file mode bits")
    def test_e4_unreadable_configuration_is_an_input_error(self):
        write_project(self.root)
        config = self.root / ".gitlab" / "i18n_lint.json"
        config.chmod(0)
        try:
            if not os.geteuid() and os.access(config, os.R_OK):
                self.skipTest("root retains read access despite mode 000")
            with self.assertRaises(PermissionError):
                config.read_bytes()
            code, out = self.run_hook()
            self.assertEqual(code, 2, out)
            self.assertTrue(out.startswith("INPUT ERROR: "), out)
            self.assertIn(".gitlab/i18n_lint.json", out)
        finally:
            config.chmod(0o600)

    @unittest.skipUnless(hasattr(os, "geteuid"), "requires POSIX directory search permissions")
    def test_e8_unsearchable_configuration_link_target_is_an_input_error(self):
        write_project(self.root, config=None)
        config = self.root / ".gitlab" / "i18n_lint.json"
        restricted = self.root / "restricted"
        restricted.mkdir()
        target = restricted / "config.json"
        target.write_text(json.dumps(CONFIG), encoding="utf-8")
        config.symlink_to(target)
        self.assertTrue(config.is_file())
        restricted.chmod(0o600)
        try:
            if not os.geteuid() and os.access(restricted, os.X_OK):
                self.skipTest("root retains directory search access despite missing execute bits")
            with self.assertRaises(PermissionError):
                config.stat()
            result = subprocess.run(
                ["vx-check-catalogues", "--root", str(self.root)],
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertTrue(result.stdout.startswith("INPUT ERROR: "), result.stdout)
            self.assertIn(".gitlab/i18n_lint.json", result.stdout)
            self.assertNotIn("Traceback", result.stdout + result.stderr)
        finally:
            restricted.chmod(0o700)

    def test_hook_blocks_with_the_standard_configuration(self):
        write_project(self.root)
        code, out = self.run_hook()
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out.splitlines(),
            ['catalogue lint: {"addons": 1, "composed_only": 0, "i18n_extra_keys": 0, "pot_keys": 1}, 0 findings'],
        )

    def test_hook_blocks_on_a_finding(self):
        write_project(self.root, es_value="")
        code, out = self.run_hook()
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("demo/i18n/es.po: "), out)
        self.assertIn("KEY-EMPTY", out)

    def test_incomplete_config_is_an_input_error(self):
        for config in (
            {"languages": ["es", "fr"], "i18n_extra": []},
            {"languages": [], "i18n_extra": [], "composed_only": []},
            {"languages": ["es", "fr"], "i18n_extra": "demo", "composed_only": []},
            "not-an-object",
        ):
            with self.subTest(config=config):
                write_project(self.root, config=config)
                code, out = self.run_hook()
                self.assertEqual(code, 2, out)
                self.assertTrue(out.startswith("INPUT ERROR: "), out)
                self.assertIn(".gitlab/i18n_lint.json", out)

    def test_no_default_languages(self):
        """The configuration decides the languages: one language is a complete configuration."""
        write_project(self.root, config={"languages": ["es"], "i18n_extra": [], "composed_only": []})
        shutil.rmtree(self.root / "demo" / "i18n")
        (self.root / "demo" / "i18n").mkdir()
        (self.root / "demo" / "i18n" / "demo.pot").write_text(catalogue(""), encoding="utf-8")
        (self.root / "demo" / "i18n" / "es.po").write_text(catalogue("Hola"), encoding="utf-8")
        code, out = self.run_hook()
        self.assertEqual(code, 0, out)

    def test_missing_field_kinds_record_is_an_input_error(self):
        """i18n_lint.json alone is not enough: the field kinds record is part of the configuration."""
        write_project(self.root)
        (self.root / ".gitlab" / "i18n_field_kinds.json").unlink()
        code, out = self.run_hook()
        self.assertEqual(code, 2)
        self.assertIn("INPUT ERROR: .gitlab/i18n_field_kinds.json: unreadable (FileNotFoundError)", out)


class TestConsoleScript(unittest.TestCase):
    def test_console_script_is_registered(self):
        scripts = {entry.name: entry.value for entry in entry_points(group="console_scripts")}
        self.assertEqual(scripts.get("vx-check-catalogues"), "pre_commit_vauxoo.hooks.check_catalogues:hook_main")


class TestRepositoryName(unittest.TestCase):
    """The dependency diagnostic names the repository without a template answers file."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.deps = self.root.parent / f"{self.root.name}-deps"
        self.addCleanup(shutil.rmtree, self.deps, True)
        project = self.root / "proj"
        project.mkdir()
        self.project = project
        (project / "variables.sh").write_text('export MAIN_APP="main"\n', encoding="utf-8")
        (project / "oca_dependencies.txt").write_text("", encoding="utf-8")
        (project / "main" / "i18n").mkdir(parents=True)
        (project / "main" / "__manifest__.py").write_text(repr({"name": "main", "depends": ["base"]}), "utf-8")
        (project / "main" / "i18n" / "es.po").write_text("", encoding="utf-8")
        self.config = {
            "main_app": {"repo": "proj", "module": "main"},
            "first_party_repos": [],
            "external_modules": ["base"],
        }
        (project / ".gitlab").mkdir()
        (project / ".gitlab" / "i18n_dependency_languages.json").write_text(json.dumps(self.config), "utf-8")
        self.deps.mkdir(parents=True, exist_ok=True)

    def run_dependencies(self):
        return check_catalogues.dependency_languages(self.project, self.deps, "transitive")

    def test_repository_name_comes_from_the_configuration(self):
        self.assertFalse((self.project / ".copier-answers.yml").exists())
        code, lines = self.run_dependencies()
        self.assertEqual(code, 0, lines)
        self.assertIn("MAIN_APP=main [proj]", lines[0])

    def test_ci_project_name_must_match_the_configuration(self):
        with mock.patch.dict(os.environ, {"CI_PROJECT_NAME": "another"}):
            code, lines = self.run_dependencies()
        self.assertEqual(code, 2)
        self.assertIn(
            "the repository is 'another' (CI_PROJECT_NAME) but .gitlab/i18n_dependency_languages.json pins 'proj'",
            lines[0],
        )
        with mock.patch.dict(os.environ, {"CI_PROJECT_NAME": "proj"}):
            self.assertEqual(self.run_dependencies()[0], 0)


if __name__ == "__main__":
    unittest.main()
