"""The catalogue lint against Odoo's own readers, on the fixtures of ``native_fixtures``.

``native_fixtures/native_outcomes.json`` holds what the unmodified readers and consumers of Odoo 20
keep from the catalogues of each case (how to regenerate it: ``native_fixtures/regenerate.py``):
per language the module load, and per ``.po`` the file read beside its ``.pot`` and alone, as the
value each consumer keeps per destination after its own overwrites. Here the lint runs on each
case as the catalogues of an addon ``probe`` and must agree with that record (option B: what the
native reader accepts, the lint accepts with the same result; what it rejects or what changes the
result, the lint marks):

- Odoo fails or logs an error in any reading: the lint exits 2 with a ``READER`` input error;
- Odoo keeps the same values as for the reference case in every reading: the lint exits as the case
  expects, with no finding beyond the declared static policy (``POLICY``), and its own view of
  what each consumer keeps is Odoo's;
- Odoo keeps other values: either the case is a valid change, and the lint reports exactly the
  case's findings (none for a valid edit) with Odoo's view, or it exits 2 with the input error class
  the case expects (``cause``), one of those it raises where Odoo drops or changes what the entries
  say (``NATIVE``). An ``AMBIGUOUS`` case names its ``order_variant``, the same entries with their
  values swapped, which Odoo must read otherwise: the ambiguity is observed in Odoo, not taken from
  the lint (and the case may then keep the reference's values only by the order of its rows).

``TestComparator`` holds the negative and positive controls of ``differential.classify``, the
reviewer's probes of r6 and r7 among them.
"""

import contextlib
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
NATIVE = Path(__file__).resolve().parent / "data" / "check_catalogues" / "native_fixtures"
sys.path.insert(0, str(NATIVE))

import differential  # noqa: E402
import native_oracle  # noqa: E402
import regenerate  # noqa: E402
from check_catalogues_support import PROJECT  # noqa: E402

from pre_commit_vauxoo.hooks import check_catalogues as lint  # noqa: E402

lint.REPO = PROJECT

# Static policy that may report findings on input Odoo reads exactly as the reference: rules Odoo's
# readers do not apply, each pinned by a fixture with that expectation. The key-set and occurrence
# rules only reach that case on an entry without msgstr, which Odoo does not load .
POLICY = {
    "KEY-FUZZY": "a fuzzy msgstr is loaded by Odoo but is not a reviewed translation",
    "MARKER": "every code reference needs its comment, although Odoo reads only the first one",
    "CODE-REF": "a code reference must name a file of the repository, which Odoo does not read",
    "KEY-MISSING": "every key of the .pot, even one whose empty msgstr Odoo would not load",
    "KEY-EXTRA": "no key outside the .pot, even one whose empty msgstr Odoo would not load",
    "KEY-EMPTY": "a msgstr for every key, which is what Odoo does not load when empty",
    "REF-DRIFT": "the occurrences of the .pot, even on an entry whose empty msgstr Odoo would not load",
}
# The input errors the lint raises where Odoo reads a catalogue without failing but keeps something
# else than its entries say.
NATIVE = {"NO-OCCURRENCE", "FIELD-KIND", "AMBIGUOUS", "NATIVE-DIFF"}
SOURCES = {
    "probe/__manifest__.py": repr({"name": "Probe", "depends": ["base"], "data": []}),
    "probe/models/probe.py": "from odoo import fields\n",
    "probe/static/src/probe.js": "",
}


def run_lint(files, depends=("base",), kinds=None):
    """(exit code, findings, input error, its cause, views) of the lint on the catalogues of a case."""
    root = Path(tempfile.mkdtemp())
    try:
        extra = [regenerate.ADDON] if any(name.startswith("i18n_extra/") for name in files) else []
        config = {"languages": list(regenerate.LANGUAGES), "i18n_extra": extra, "composed_only": []}
        kinds = kinds or (Path(lint.REPO) / lint.FIELD_KINDS).read_text(encoding="utf-8")
        manifest = {"probe/__manifest__.py": repr({"name": "Probe", "depends": list(depends), "data": []})}
        sources = {**SOURCES, **manifest, lint.CATALOGUE_CONFIG: json.dumps(config), lint.FIELD_KINDS: kinds}
        for path, text in sources.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8")
        for name, lines in files.items():
            path = root / regenerate.ADDON / regenerate.addon_path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(regenerate.text(lines), encoding="utf-8")
        views, cause = {}, {}
        code, findings, _stats, error = lint.lint_catalogues(root, views=views, cause=cause)
        return code, findings, error, cause, json.loads(json.dumps(views.get(regenerate.ADDON)))
    finally:
        shutil.rmtree(root)


class TestNativeFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cases = regenerate.cases()
        cls.outcomes = json.loads(regenerate.OUTCOMES.read_text(encoding="utf-8"))

    def test_outcomes_are_recorded_for_these_fixtures(self):
        """A fixture or field kind changed after the native outcomes were recorded fails until they are regenerated."""
        self.assertEqual(
            self.outcomes["reader"],
            {
                "odoo": native_oracle.ODOO_COMMIT,
                "translate_py_sha256": native_oracle.TRANSLATE_SHA256,
                "module_py_sha256": native_oracle.MODULE_SHA256,
                "polib": native_oracle.POLIB_VERSION,
                "field_kinds_sha256": regenerate.kinds_digest(),
                "python": self.outcomes["reader"]["python"],
            },
        )
        self.assertEqual(sorted(self.outcomes["cases"]), sorted(self.cases))
        for name, case in self.cases.items():
            with self.subTest(case=name):
                digest = regenerate.digest(case["files"], case.get("depends", ["base"]))
                self.assertEqual(self.outcomes["cases"][name]["sha256"], digest)

    def test_order_controls_the_recorded_result(self):
        """The record keeps what each consumer keeps after its overwrites: the order of one destination's rows counts."""
        normal, swapped = (
            regenerate.values(self.outcomes["cases"][name])
            for name in ("code_context_order", "code_context_order_reversed")
        )
        self.assertEqual(normal["module"]["es"]["python"]["Shared term"], "Second value")
        self.assertEqual(swapped["module"]["es"]["python"]["Shared term"], "First value")
        self.assertNotEqual(normal, swapped)
        control = regenerate.values(self.outcomes["cases"]["order_only_distinct_destinations"])
        self.assertEqual(control, regenerate.values(self.outcomes["cases"]["clean"]))

    def test_ambiguity_is_observed_in_odoo(self):
        """Each case the lint rejects as ambiguous gives Odoo another result with its values swapped."""
        ambiguous = sorted(name for name, case in self.cases.items() if case["expect"].get("cause") == "AMBIGUOUS")
        self.assertGreaterEqual(len(ambiguous), 12)
        for name in ambiguous:
            with self.subTest(case=name):
                variant = self.cases[name]["order_variant"]
                native, swapped = (regenerate.values(self.outcomes["cases"][item]) for item in (name, variant))
                self.assertIsNotNone(native)
                self.assertIsNotNone(swapped)
                self.assertNotEqual(native, swapped)

    def test_policy_findings_are_declared_and_pinned(self):
        """Each declared static policy is exercised by a fixture Odoo reads exactly as its reference."""
        pinned = set()
        for name, case in self.cases.items():
            if "policy" in case["expect"]:
                native = regenerate.values(self.outcomes["cases"][name])
                self.assertEqual(native, regenerate.values(self.outcomes["cases"][case["reference"]]), name)
                pinned.update(code for code, _path in case["expect"]["findings"])
        self.assertEqual(pinned, set(POLICY))

    def test_lint_agrees_with_the_native_reader(self):
        for name, case in sorted(self.cases.items()):
            with self.subTest(case=name):
                expect = case["expect"]
                code, findings, error, cause, view = run_lint(case["files"], case.get("depends", ["base"]))
                got = sorted([finding.code, finding.path.rsplit("/", 1)[1]] for finding in findings)
                native = regenerate.values(self.outcomes["cases"][name])
                reference = regenerate.values(self.outcomes["cases"][case["reference"]])
                self.assertIsNotNone(reference, "a reference case must be read by Odoo")
                if native == regenerate.UNKNOWN:
                    # The record holds no kind of a field the case names with its dependencies (a related
                    # field without a module of its path): the lint rejects it, naming that module.
                    self.assertEqual((expect["rc"], expect["cause"]), (2, "FIELD-KIND"))
                    self.assertEqual((code, findings, cause.get("code")), (2, [], "FIELD-KIND"))
                    self.assertIn(expect["error"], error)
                    continue
                if native is None:
                    self.assertEqual((expect["rc"], expect["cause"]), (2, "READER"), "Odoo fails on it")
                    # .get: a lint that accepts the case gives no cause, which is this assertion's failure.
                    self.assertEqual((code, findings, cause.get("code")), (2, [], "READER"))
                    self.assertIn(expect["error"], error)
                    continue
                self.assertEqual(code, expect["rc"])
                if native == reference and expect.get("cause") != "AMBIGUOUS":
                    self.assertIsNone(error)
                    self.assertEqual(got, sorted(expect.get("findings", [])))
                    self.assertEqual(bool(got), "policy" in expect, "Odoo keeps the values of the reference")
                    self.assertLessEqual({finding.code for finding in findings}, set(POLICY))
                    self.assertEqual(view, native, "the lint reads what Odoo keeps")
                elif code == 2:
                    self.assertEqual(findings, [])
                    self.assertIn(expect["cause"], NATIVE)
                    self.assertEqual(cause.get("code"), expect["cause"])
                    self.assertIn(expect["error"], error)
                else:
                    self.assertIsNone(error)
                    self.assertEqual(got, sorted(expect.get("findings", [])))
                    self.assertEqual(view, native, "the lint reads what Odoo keeps")


class TestRelatedHistory(unittest.TestCase):
    def test_related_field_history(self):
        """The review's r9 probe: a sibling module changes only the target of a stored related field.

        In a registry with only ``catalogue_probe_base``, ``origin_label`` (related ``origin_id.name``, a
        translated Char) is translated as a whole and the importer keeps the term; with
        ``catalogue_probe_override`` too, which sets ``translate=False`` on the target, it is not. The record
        is read where both are installed, so it names the modules of the related path (``targets``): a
        composition without one of them is rejected, naming it, as a history the record does not hold,
        never as a term Odoo drops. The record a base-only registry gives (no such target) accepts the same
        catalogue; with the sibling a dependency, the kind is the full registry's.
        """
        case = regenerate.cases()["field_related_target_outside_dependencies"]
        record = json.loads((Path(lint.REPO) / lint.FIELD_KINDS).read_text(encoding="utf-8"))
        name = "catalogue.probe.caption,origin_label"
        self.assertEqual(record["fields"][name], [["catalogue_probe_base", None]])
        self.assertIn(["catalogue_probe_override", "catalogue.probe.origin,name"], record["targets"][name])
        code, findings, error, cause, _view = run_lint(case["files"], case["depends"])
        self.assertEqual((code, findings, cause.get("code")), (2, [], "FIELD-KIND"))
        self.assertIn(case["expect"]["error"], error)
        self.assertNotIn("drops", error)
        base = {**record, "fields": {**record["fields"], name: [["catalogue_probe_base", "model"]]}}
        base["targets"] = {
            **record["targets"],
            name: [item for item in record["targets"][name] if item[0] == "catalogue_probe_base"],
        }
        code, findings, error, _cause, view = run_lint(case["files"], case["depends"], json.dumps(base))
        self.assertEqual((code, findings, error), (0, [], None))
        kept = [row for row in view["module"]["es"]["importer"] if row[2] == "origin_label"]
        self.assertEqual(len(kept), 1)
        code, _findings, error, _cause, _view = run_lint(case["files"], ["catalogue_probe_override"])
        self.assertEqual(code, 2)
        self.assertIn(f"Odoo drops the translation of model:{name}:", error)


class TestFieldHistory(unittest.TestCase):
    """The reviews' r10 and r11 blockers: a module of the recorded chain outside the dependencies before a later one.

    ``catalogue_probe_override`` sets ``translate=True`` on ``catalogue.probe.title`` ``name``;
    ``catalogue_probe_relabel``, which Odoo loads after it without depending on it, redefines only its
    label and inherits that ``translate=True`` where both are installed (``Field._get_attrs``). The full
    registry's chain gives ``catalogue_probe_relabel`` ``model``; a registry without the override gives
    it ``None``: there the real importer drops ``name`` and keeps ``control`` (the review's
    ``r10prefix`` probe, and ``registry_probe_r11.py`` in this round's evidence). The record holds the
    full history only, so a catalogue of an addon depending on ``catalogue_probe_relabel`` and not on
    the override is a declared conservative rejection naming the override, never the kind of the
    later module, which may be inherited. The review of r11 keeps the kind and changes the type:
    ``summary`` is a translated ``Char``, the override makes it a translated ``Text`` and the relabel
    a ``Text`` with a label only, so every definition of the chain is ``model`` and the relabel
    inherits ``translate`` only from the override's ``Text`` (the review's ``samekind`` probe: the
    solo importer drops it). Any module of the recorded chain outside the dependencies before a later
    one of them is the rejection, whatever the kinds; one after the last of them (``ai`` after
    ``mail``) is not. The record and this rule see only modules that define a field in the chain: a
    module that changes the model structure through ``_inherit`` (a mixin) or ``_inherits``
    (delegation) without defining one is a declared limit; neither the lint nor the current
    Odoo jobs guarantee that case.
    """

    NAME = "catalogue.probe.title,name"
    RETYPED = "catalogue.probe.title,summary"

    def setUp(self):
        super().setUp()
        self.cases = regenerate.cases()
        self.record = json.loads((Path(lint.REPO) / lint.FIELD_KINDS).read_text(encoding="utf-8"))

    def test_registry_chain(self):
        self.assertEqual(
            self.record["fields"][self.NAME],
            [
                ["catalogue_probe_base", None],
                ["catalogue_probe_override", "model"],
                ["catalogue_probe_relabel", "model"],
            ],
        )
        self.assertEqual(
            self.record["fields"][self.RETYPED],
            [
                ["catalogue_probe_base", "model"],
                ["catalogue_probe_override", "model"],
                ["catalogue_probe_relabel", "model"],
            ],
        )
        self.assertEqual(self.record["fields"]["catalogue.probe.title,control"], [["catalogue_probe_base", "model"]])
        self.assertEqual(self.record["depends"]["catalogue_probe_relabel"], ["catalogue_probe_base"])

    def test_out_of_closure_kind_change_is_rejected(self):
        case = self.cases["field_history_outside_dependencies"]
        code, findings, error, cause, _view = run_lint(case["files"], case["depends"])
        self.assertEqual((code, findings, cause.get("code")), (2, [], "FIELD-KIND"), error)
        self.assertIn(case["expect"]["error"], error)
        self.assertIn("a conservative rejection, not what Odoo keeps", error)
        self.assertNotIn("drops", error)
        self.assertEqual(cause["destination"], "catalogue.probe.title,name:probe.title_a")
        # The record a registry without the override gives: the later module keeps the base's kind, and the
        # importer drops the translation of name, as the review's solo importer does.
        solo = {**self.record, "fields": {**self.record["fields"]}}
        solo["fields"][self.NAME] = [["catalogue_probe_base", None], ["catalogue_probe_relabel", None]]
        code, _findings, error, cause, _view = run_lint(case["files"], case["depends"], json.dumps(solo))
        self.assertEqual((code, cause.get("code")), (2, "FIELD-KIND"), error)
        self.assertIn(f"Odoo drops the translation of model:{self.NAME}:", error)

    def test_out_of_closure_type_change_is_rejected(self):
        """The review of r11: every definition translated as a whole, the type changed outside the dependencies."""
        case = self.cases["field_history_retyped_outside"]
        code, findings, error, cause, _view = run_lint(case["files"], case["depends"])
        self.assertEqual((code, findings, cause.get("code")), (2, [], "FIELD-KIND"), error)
        self.assertIn(case["expect"]["error"], error)
        self.assertIn("a conservative rejection, not what Odoo keeps", error)
        self.assertNotIn("drops", error)
        self.assertEqual(cause["destination"], "catalogue.probe.title,summary:probe.title_a")
        code, _findings, error, _cause, _view = run_lint(case["files"], [*case["depends"], "catalogue_probe_override"])
        self.assertEqual((code, error), (0, None))
        # The record a registry without the override gives: the Text inherits nothing from the Char.
        solo = {**self.record, "fields": {**self.record["fields"]}}
        solo["fields"][self.RETYPED] = [["catalogue_probe_base", "model"], ["catalogue_probe_relabel", None]]
        code, _findings, error, cause, _view = run_lint(case["files"], case["depends"], json.dumps(solo))
        self.assertEqual((code, cause.get("code")), (2, "FIELD-KIND"), error)
        self.assertIn(f"Odoo drops the translation of model:{self.RETYPED}:", error)

    def test_closure_holding_the_history_is_read(self):
        for name in ("field_history_inside_dependencies", "field_history_suffix_outside"):
            with self.subTest(case=name):
                case = self.cases[name]
                code, findings, error, _cause, view = run_lint(case["files"], case["depends"])
                self.assertEqual((code, findings, error), (0, [], None))
                kept = sorted(row[2] for row in view["module"]["es"]["importer"] if row[1] == "catalogue.probe.title")
                self.assertEqual(kept, ["control", "name"])

    def test_history_gap(self):
        """Any module of the chain outside the dependencies before a loaded one, whatever the kinds; none after the last one."""
        relabel = {"catalogue_probe_base", "catalogue_probe_relabel"}
        for name in (self.NAME, self.RETYPED):
            chain = self.record["fields"][name]
            self.assertEqual(lint.history_gap(chain, relabel), "catalogue_probe_override")
            self.assertIsNone(lint.history_gap(chain, {"catalogue_probe_base", "catalogue_probe_override"}))
            self.assertIsNone(lint.history_gap(chain, {name for name, _kind in chain}))
        # The harmless suffix of the record: ai after mail, both translated as a whole.
        self.assertIsNone(lint.history_gap(self.record["fields"]["mail.template,body_html"], {"base", "mail"}))
        # The kind kept, or none at all, by a module outside them, before a loaded one: still no history.
        self.assertEqual(lint.history_gap([["a", "model"], ["b", "model"]], {"b"}), "a")
        self.assertEqual(lint.history_gap([["a", None], ["b", None], ["c", "model"]], {"c"}), "a")
        self.assertEqual(lint.history_gap([["a", None], ["b", None], ["c", "model"]], {"a", "c"}), "b")
        self.assertEqual(lint.history_gap([["a", "model"], ["b", "model"], ["c", "model"]], {"a", "c"}), "b")
        self.assertIsNone(lint.history_gap([["a", "model"], ["b", "model"], ["c", "model"]], {"a", "b"}))
        self.assertIsNone(lint.history_gap([["a", "model"]], set()))
        unheld = native_oracle.field_kinds(
            loaded=native_oracle.loaded_addons(regenerate.ADDON, ["catalogue_probe_relabel"])
        )
        self.assertIs(unheld["catalogue.probe.title", "name"], native_oracle.UNHELD_HISTORY)
        self.assertIs(unheld["catalogue.probe.title", "summary"], native_oracle.UNHELD_HISTORY)
        self.assertEqual(unheld["catalogue.probe.title", "control"], "model")

    def test_generator_class(self):
        """``differential.py``'s ``field-history`` class means the same: rejected without the override, read with it."""
        config = json.loads((Path(lint.REPO) / lint.CATALOGUE_CONFIG).read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            addon = differential.Addon("billing", Path(directory), config)
            parts = {path: differential.blocks(text) for path, text in addon.files.items()}
            for shape in (differential.HISTORY, differential.RETYPED):
                with self.subTest(field=shape[1]):
                    cases = list(
                        differential.extension_mutations(
                            addon, parts, addon.record, addon.manifests, shape, "field-history"
                        )
                    )
                    expected = [
                        ("model_terms", "without", "reject"),
                        ("model", "without", "reject"),
                        ("model_terms", "with", "reject"),
                        ("model", "with", "accept"),
                    ]
                    got = [
                        (
                            what.split(":", 1)[0],
                            what.split(", ", 1)[1].split()[0],
                            "reject" if "reject" in expect else "accept",
                        )
                        for kind, what, _files, expect in cases
                        if kind == "field-history"
                    ]
                    self.assertEqual(got, expected)

    def test_e5_differential_uses_configured_field_kinds_record(self):
        """A dependency chain and a field absent from the replay record drive both generator queries."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            shutil.copytree(PROJECT / "billing", project / "billing")
            manifest = project / "billing" / "__manifest__.py"
            manifest.write_text(repr({"depends": ["fixture_dependency"]}), encoding="utf-8")
            record = project / lint.FIELD_KINDS
            record.parent.mkdir(parents=True, exist_ok=True)
            dependencies = {"fixture_dependency": ["fixture_leaf"], "fixture_leaf": [], "fixture_extension": []}
            fields = {"fixture.record,title": [["fixture_leaf", "model"], ["fixture_extension", "model_terms"]]}
            record.write_text(json.dumps({"depends": dependencies, "fields": fields}), encoding="utf-8")
            config = json.loads((PROJECT / lint.CATALOGUE_CONFIG).read_text(encoding="utf-8"))
            copied = root / "copy"
            copied.mkdir()
            with mock.patch.object(lint, "REPO", project):
                addon = differential.Addon("billing", copied, config)
                self.assertEqual(addon.kinds(addon.files)["fixture.record", "title"], "model")
                parts = {path: differential.blocks(text) for path, text in addon.files.items()}
                shape = ("fixture.record", "title", "fixture_extension")
                cases = list(differential.extension_mutations(addon, parts, addon.record, addon.manifests, shape))
                verdicts = [expect.get("reject") for _kind, _what, _files, expect in cases]
                self.assertEqual(verdicts, ["FIELD-KIND", "FIELD-KIND", None, "FIELD-KIND"])
                self.assertEqual(addon.kinds(cases[2][2])["fixture.record", "title"], "model_terms")


class TestExternalChecker(unittest.TestCase):
    """The review's r9 finding 4: another round's checker is compared on its own inputs, or not at all.

    It reads its own record and gives the structured cause and view its signature supports; a checker
    that fails on its own record or configuration is a setup failure, and the run takes no count before
    the untouched catalogues and one control of each kind give their exit codes.
    """

    SCHEMA = f"{lint.FIELD_KINDS}: expected an object with 'fields' and 'depends'"

    def checker(self, results, structured=True):
        calls = []

        def lint_catalogues(root, overrides, views=None, cause=None):
            calls.append((views is not None, cause is not None))
            code, error = results(overrides)
            if cause is not None and code == 2:
                cause["code"] = "READER"
            return code, [], {}, error

        def legacy(root, overrides):
            calls.append((False, False))
            code, error = results(overrides)
            return code, [], {}, error

        module = types.SimpleNamespace(
            lint_catalogues=lint_catalogues if structured else legacy,
            FIELD_KINDS=lint.FIELD_KINDS,
            CATALOGUE_CONFIG=lint.CATALOGUE_CONFIG,
        )
        return module, calls

    def test_signature_and_setup_failure(self):
        structured, calls = self.checker(lambda overrides: (2, "x/i18n/es.po:3: malformed"))
        code, _findings, _error, cause, view = differential.run_checker(structured, Path(), {}, "x")
        self.assertEqual((code, cause, view, calls), (2, {"code": "READER"}, None, [(True, True)]))
        legacy, calls = self.checker(lambda overrides: (0, None), structured=False)
        self.assertEqual(differential.run_checker(legacy, Path(), {}, "x")[3:], (None, None))
        self.assertEqual(calls, [(False, False)])
        self.assertRegex(differential.setup_failure(structured, 2, self.SCHEMA) or "", "^setup failure")
        self.assertIsNone(differential.setup_failure(structured, 2, "x/i18n/es.po:3: malformed"))
        self.assertIsNone(differential.setup_failure(structured, 1, None))

    def test_unreadable_inputs_are_setup_failures(self):
        """The review's r10 probe: a missing record (and an empty object) exits 3 before any preflight or count."""
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.json"
            empty.write_text("{}", encoding="utf-8")
            missing = Path(directory) / "not-a-record.json"
            for kinds, reason in ((missing, "FileNotFoundError"), (empty, "not a field kinds record")):
                with self.subTest(kinds=kinds.name):
                    out = io.StringIO()
                    argv = [str(missing), str(missing), "--lint", lint.__file__, "--lint-kinds", str(kinds)]
                    with contextlib.redirect_stdout(out):
                        code = differential.main(argv)
                    summary = json.loads(out.getvalue())
                    self.assertEqual(code, 3)
                    self.assertRegex(summary["setup"], f"^setup failure: .*{reason}")
                    self.assertNotIn("preflight", summary)
            # A readable record, with Odoo's readers missing: the same boundary.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = differential.main([str(missing), str(missing)])
            self.assertEqual(code, 3)
            self.assertIn("FileNotFoundError", json.loads(out.getvalue())["setup"])

    def test_preflight(self):
        addon = types.SimpleNamespace(name="x", root=Path(), files={"i18n/es.po": "clean"})
        cases = [
            ("regional", "malformed", {"i18n/es.po": "bad"}, False, differential.reject("READER", "i18n/es.po")),
            ("marker", "marker", {"i18n/es.po": "marker"}, False, differential.accept(findings=[("MARKER", "x")])),
        ]
        codes = {"clean": 0, "bad": 2, "marker": 1}
        good, calls = self.checker(lambda overrides: (codes[overrides["x/i18n/es.po"]], None))
        self.assertIsNone(differential.preflight(good, addon, cases))
        self.assertEqual(len(calls), 3)
        broken, _calls = self.checker(lambda overrides: (2, self.SCHEMA))
        self.assertRegex(differential.preflight(broken, addon, cases) or "", "^setup failure: x untouched")
        silent, _calls = self.checker(lambda overrides: (0, None))
        self.assertIn("the control means 2", differential.preflight(silent, addon, cases) or "")
        self.assertIn("no mutation for a control", differential.preflight(good, addon, cases[:1]) or "")


class TestComparator(unittest.TestCase):
    """``differential.classify`` counts as agreement only the exact outcome a case means.

    Exit code, findings (code and file), input error class, file and destination (or, for a class
    without one, the key or line of a touched entry) are compared with the case's own contract, from
    structured values, never from the message.
    """

    CONTROL = {"module": {"es": {"importer": [["model", "ir.module.module", "summary", "base.x", "", "Resumen"]]}}}
    EDITED = {"module": {"es": {"importer": [["model", "ir.module.module", "summary", "base.x", "", "Resumen bis"]]}}}
    ES = "i18n/es.po"
    KEY = ("", "Summary source")
    WITNESS = {
        "addon": "x",
        "keys": {KEY},
        "dests": {"ir.module.module,summary:base.x", "manifest:summary"},
        "spans": {ES: [(5, 8)]},
        "entries": {ES: [(5, 8, KEY)]},
        "key_dests": {KEY: {"ir.module.module,summary:base.x", "manifest:summary"}},
        "located": {ES: [(1, 3, None), (5, 8, KEY), (10, 12, ("", "Other"))]},
    }

    def classify(self, native, lint_result, expect, read=None):
        expect = {**expect, "changed": {self.ES}, "witness": self.WITNESS}
        resolved = differential.resolve(expect, native, self.CONTROL, read or (lambda files: self.CONTROL))
        return differential.classify(native, self.CONTROL, lint_result, resolved, False)

    def error(self, code, file=None, destination="ir.module.module,summary:base.x", key=None, line=6):
        cause = {
            "code": code,
            "file": f"x/{file or self.ES}",
            "line": line,
            "files": [f"x/{file or self.ES}"],
            "destination": destination,
            "key": key,
        }
        return (2, [], "synthetic: Odoo keeps the one it reads last", cause, None)

    def test_valid_edit_is_read_not_rejected(self):
        """A valid one-value edit Odoo reads: exit 0 with Odoo's new values; an unrelated input error is a false red."""
        valid = differential.accept(edit=True)
        self.assertTrue(self.classify(self.EDITED, self.error("INPUT"), valid).startswith("false red"))
        self.assertEqual(self.classify(self.EDITED, (0, [], None, {}, self.EDITED), valid), "agree")
        stale = self.classify(self.EDITED, (0, [], None, {}, self.CONTROL), valid)
        self.assertTrue(stale.startswith("divergence"), stale)
        finding = lint.Finding("KEY-EXTRA", "x/i18n/es.po", "")
        self.assertTrue(
            self.classify(self.EDITED, (1, [finding], None, {}, self.EDITED), valid).startswith("false red")
        )

    def test_exit_and_findings_are_the_case_contract(self):
        """The review's r7 probes: exit 1 without findings, or with a MARKER the edit does not mean, is no agreement."""
        valid = differential.accept(edit=True)
        bare = self.classify(self.EDITED, (1, [], None, {}, self.EDITED), valid)
        self.assertTrue(bare.startswith("divergence: exit 1"), bare)
        marker = lint.Finding("MARKER", "x/i18n/es.po", "")
        unexpected = self.classify(self.EDITED, (1, [marker], None, {}, self.EDITED), valid)
        self.assertTrue(unexpected.startswith("false red"), unexpected)
        meant = differential.accept(findings={("MARKER", self.ES, self.KEY)})
        marker = lint.Finding("MARKER", "x/i18n/es.po", "", self.KEY, 5)
        self.assertEqual(self.classify(self.CONTROL, (1, [marker], None, {}, self.CONTROL), meant), "agree")
        missing = self.classify(self.CONTROL, (0, [], None, {}, self.CONTROL), meant)
        self.assertTrue(missing.startswith("false green"), missing)
        elsewhere = lint.Finding("MARKER", "x/i18n/fr.po", "", self.KEY, 5)
        self.assertFalse(self.classify(self.CONTROL, (1, [elsewhere], None, {}, self.CONTROL), meant) == "agree")

    def test_findings_are_compared_by_entry(self):
        """The review's r8 probes: a MARKER on another entry of the file, or on both, is no agreement.

        The case means one MARKER on the touched entry (key, line inside the touched block of that key);
        findings are a multiset of (code, file, key, locus), and one that names no entry cannot be checked.
        """
        meant = differential.accept(findings={("MARKER", self.ES, self.KEY)})
        first = lint.Finding("MARKER", "x/i18n/es.po", "", self.KEY, 5)
        second = lint.Finding("MARKER", "x/i18n/es.po", "", ("", "Second term"), 10)
        self.assertEqual(self.classify(self.CONTROL, (1, [first], None, {}, self.CONTROL), meant), "agree")
        wrong = self.classify(self.CONTROL, (1, [second], None, {}, self.CONTROL), meant)
        self.assertTrue(wrong.startswith("wrong entry"), wrong)
        # Another key at a line of the touched block: the key alone tells the entries apart.
        inside = lint.Finding("MARKER", "x/i18n/es.po", "", ("", "Second term"), 6)
        self.assertTrue(
            self.classify(self.CONTROL, (1, [inside], None, {}, self.CONTROL), meant).startswith("wrong entry")
        )
        both = self.classify(self.CONTROL, (1, [first, second], None, {}, self.CONTROL), meant)
        self.assertTrue(both.startswith("false red"), both)
        twice = self.classify(self.CONTROL, (1, [first, first], None, {}, self.CONTROL), meant)
        self.assertTrue(twice.startswith("false red"), twice)
        # A case that means a finding twice (an identity term of Spanish and French gone stale) keeps
        # both: declared once, the second is a false red; declared twice, they agree.
        stale = lint.Finding("IDENTITY-STALE", "x/i18n/identity_terms.json", "", self.KEY)
        once = differential.accept(findings=[("IDENTITY-STALE", "i18n/identity_terms.json", self.KEY)])
        both_languages = differential.accept(findings=[("IDENTITY-STALE", "i18n/identity_terms.json", self.KEY)] * 2)
        result = self.classify(self.CONTROL, (1, [stale, stale], None, {}, self.CONTROL), once)
        self.assertTrue(result.startswith("false red"), result)
        self.assertEqual(
            self.classify(self.CONTROL, (1, [stale, stale], None, {}, self.CONTROL), both_languages), "agree"
        )
        far = lint.Finding("MARKER", "x/i18n/es.po", "", self.KEY, 40)
        self.assertTrue(
            self.classify(self.CONTROL, (1, [far], None, {}, self.CONTROL), meant).startswith("wrong entry")
        )
        bare = lint.Finding("MARKER", "x/i18n/es.po", "key ('', 'Second term')")
        self.assertTrue(
            self.classify(self.CONTROL, (1, [bare], None, {}, self.CONTROL), meant).startswith("unverified")
        )
        absent = differential.accept(findings={("KEY-MISSING", self.ES, self.KEY)})
        missing = lint.Finding("KEY-MISSING", "x/i18n/es.po", "", self.KEY)
        self.assertEqual(self.classify(self.CONTROL, (1, [missing], None, {}, self.CONTROL), absent), "agree")
        other = differential.accept(findings={("KEY-MISSING", self.ES, ("", "Other"))})
        result = self.classify(self.CONTROL, (1, [missing], None, {}, self.CONTROL), other)
        self.assertTrue(result.startswith("wrong entry"), result)

    def test_findings_are_bound_to_their_entry(self):
        """The review's r9 probes: two entries of es.po touched, one MARKER meant on the first.

        A spurious JS marker on ``First term`` and a new translation of ``Second term``: Odoo keeps both,
        the lint gives one MARKER, key ``First term``, at its block. The same finding on ``Second term``
        (also touched), ``First term``'s key at ``Second term``'s line, and, where two MARKERs are meant,
        the first one twice, are no agreement; each finding's key and locus are of its own entry.
        """
        ref = "model_terms:ir.ui.view,arch_db:probe.page"
        head = ['msgid ""', 'msgstr ""', '"Content-Type: text/plain; charset=UTF-8\\n"', ""]

        def entry(src, value, marker=False):
            return [
                "#. module: probe",
                *(["#. odoo-javascript"] if marker else []),
                f"#: {ref}",
                f'msgid "{src}"',
                f'msgstr "{value}"',
                "",
            ]

        before = {self.ES: regenerate.text([*head, *entry("First term", "Primero"), *entry("Second term", "Segundo")])}
        after = {
            self.ES: regenerate.text([
                *head,
                *entry("First term", "Primero", marker=True),
                *entry("Second term", "Segundo editado"),
            ])
        }
        seen = differential.witness(before, after, addon="x")
        (first, _end, first_key), (second, _end2, second_key) = seen["entries"][self.ES]
        self.assertEqual((first_key, second_key), (("", "First term"), ("", "Second term")))
        meant = {
            **differential.accept(findings=[("MARKER", self.ES, first_key)]),
            "changed": {self.ES},
            "witness": seen,
        }

        def verdict(findings, expect=None):
            expect = meant if expect is None else expect
            return differential.classify(self.EDITED, None, (1, findings, None, {}, self.EDITED), expect, False)

        correct = lint.Finding("MARKER", "x/i18n/es.po", "", first_key, first)
        self.assertEqual(verdict([correct]), "agree")
        # The review of r11: the same finding on another addon's file with the same path inside it.
        other = lint.Finding("MARKER", "other_addon/i18n/es.po", "", first_key, first)
        self.assertTrue(verdict([other]).startswith("false red"), verdict([other]))
        # The review of r12: the same finding on a path that names no addon is not the case's file either.
        addonless = lint.Finding("MARKER", self.ES, "", first_key, first)
        self.assertTrue(verdict([addonless]).startswith("false red"), verdict([addonless]))
        on_second = lint.Finding("MARKER", "x/i18n/es.po", "", second_key, second)
        self.assertNotEqual(verdict([on_second]), "agree")
        wrong_line = lint.Finding("MARKER", "x/i18n/es.po", "", first_key, second)
        self.assertTrue(verdict([wrong_line]).startswith("wrong entry"), verdict([wrong_line]))
        both = {**meant, "findings": [("MARKER", self.ES, first_key), ("MARKER", self.ES, second_key)]}
        self.assertTrue(verdict([correct, correct], both).startswith("wrong entry"), verdict([correct, correct], both))
        self.assertEqual(verdict([correct, on_second], both), "agree")
        # A case that declares an entry finding without its key is an error of the case, never a verdict.
        with self.assertRaisesRegex(ValueError, "without the key"):
            verdict([correct], {**meant, "findings": [("MARKER", self.ES)]})
        # An input error binds its key, destination and line to one entry: not First's key with Second's term.
        rejected = {**differential.reject("NATIVE-DIFF", self.ES), "changed": {self.ES}, "witness": seen}
        cause = {"code": "NATIVE-DIFF", "file": "x/i18n/es.po", "line": first, "key": list(first_key)}

        def error(**changes):
            result = (2, [], "synthetic", {**cause, **changes}, None)
            return differential.classify({"native": "changed"}, None, result, rejected, False)

        self.assertEqual(error(destination=f"ir.ui.view,arch_db:probe.page|{first_key[1]}"), "agree")
        mixed = error(destination=f"ir.ui.view,arch_db:probe.page|{second_key[1]}")
        self.assertTrue(mixed.startswith("wrong locus"), mixed)
        moved = error(destination=f"ir.ui.view,arch_db:probe.page|{first_key[1]}", line=second)
        self.assertTrue(moved.startswith("wrong locus"), moved)

    def test_term_is_the_destination(self):
        """The review's r8 probe: two terms of one XMLID, an obsolete twin of the first; the second is untouched.

        The lint's NATIVE-DIFF names the first term (destination ``...|First term`` and its key); the same
        error moved to the untouched second term, by key or by destination, is no agreement.
        """
        ref = "model_terms:ir.ui.view,arch_db:probe.page"
        head = ['msgid ""', 'msgstr ""', '"Content-Type: text/plain; charset=UTF-8\\n"', ""]

        def entry(src, value):
            return ["#. module: probe", f"#: {ref}", f'msgid "{src}"', f'msgstr "{value}"', ""]

        original = {
            name: [*head, *entry("First term", first), *entry("Second term", second)]
            for name, first, second in (
                ("probe.pot", "", ""),
                ("es.po", "Primero", "Segundo"),
                ("fr.po", "Premier", "Deuxième"),
            )
        }
        mutated = {**original, "es.po": [*original["es.po"], '#~ msgid "First term"', '#~ msgstr "Anterior"']}
        code, findings, error, cause, _view = run_lint(mutated)
        self.assertEqual((code, findings, cause["code"]), (2, [], "NATIVE-DIFF"), error)
        self.assertEqual(
            (cause["destination"], tuple(cause["key"])),
            ("ir.ui.view,arch_db:probe.page|First term", ("", "First term")),
        )
        texts = {regenerate.addon_path(name): regenerate.text(lines) for name, lines in mutated.items()}
        before = {regenerate.addon_path(name): regenerate.text(lines) for name, lines in original.items()}
        seen = differential.witness(before, texts, addon=regenerate.ADDON)
        expect = {**differential.reject("NATIVE-DIFF", self.ES), "witness": seen}
        native = {"native": "kept the obsolete value"}

        def verdict(**changes):
            return differential.classify(native, None, (2, [], error, {**cause, **changes}, None), expect, False)

        self.assertEqual(verdict(), "agree")
        self.assertTrue(verdict(key=["", "Second term"], line=10).startswith("wrong locus"))
        moved = verdict(destination="ir.ui.view,arch_db:probe.page|Second term")
        self.assertTrue(moved.startswith("wrong destination"), moved)
        field_level = verdict(destination="ir.ui.view,arch_db:probe.page")
        self.assertTrue(field_level.startswith("wrong destination"), field_level)

    def test_input_error_is_bound_to_its_block(self):
        """The review's r10 probe: an obsolete shadow of ``First term`` beside the live First and Second terms.

        Odoo keeps the shadow's value; the lint's NATIVE-DIFF names First's term, its key and the line of
        the touched obsolete entry, which agrees, as does the line of First's live entry. The same key
        and destination at the line of the untouched ``Second term`` entry, or with neither key nor
        line, is not agreement: the line must be in an entry of that key of the file (the live twin of
        the touched obsolete entry is one), and a term's destination without its entry cannot be checked.
        """
        ref = "model_terms:ir.ui.view,arch_db:probe.page"
        head = ['msgid ""', 'msgstr ""', '"Content-Type: text/plain; charset=UTF-8\\n"', ""]

        def entry(src, value):
            return ["#. module: probe", f"#: {ref}", f'msgid "{src}"', f'msgstr "{value}"', ""]

        original = {
            name: [*head, *entry("First term", first), *entry("Second term", second)]
            for name, first, second in (
                ("probe.pot", "", ""),
                ("es.po", "Primero", "Segundo"),
                ("fr.po", "Premier", "Deuxième"),
            )
        }
        mutated = {**original, "es.po": [*original["es.po"], '#~ msgid "First term"', '#~ msgstr "Anterior"']}
        code, findings, error, cause, _view = run_lint(mutated)
        self.assertEqual((code, findings, cause["code"]), (2, [], "NATIVE-DIFF"), error)
        texts = {regenerate.addon_path(name): regenerate.text(lines) for name, lines in mutated.items()}
        before = {regenerate.addon_path(name): regenerate.text(lines) for name, lines in original.items()}
        seen = differential.witness(before, texts, addon=regenerate.ADDON)
        lines = texts[self.ES].splitlines()
        first, second = (lines.index(f'msgid "{src}"') + 1 for src in ("First term", "Second term"))
        self.assertEqual(differential.block_at(seen, self.ES, first), ("", "First term"))
        self.assertEqual(differential.block_at(seen, self.ES, second), ("", "Second term"))
        expect = {**differential.reject("NATIVE-DIFF", self.ES), "witness": seen}

        def verdict(**changes):
            result = (2, [], error, {**cause, **changes}, None)
            return differential.classify({"native": "changed"}, None, result, expect, False)

        shadow = len(lines) - 1  # the touched obsolete entry of the same key
        self.assertEqual((cause["line"], tuple(cause["key"])), (shadow, ("", "First term")))
        self.assertEqual(verdict(), "agree")
        # The live entry of that key is untouched, but it is the same entry for Odoo's merge.
        self.assertEqual(verdict(line=first), "agree")
        unrelated = verdict(line=second)
        self.assertTrue(unrelated.startswith("wrong locus"), unrelated)
        bare = verdict(key=None, line=None)
        self.assertTrue(bare.startswith("unverified"), bare)
        no_line = verdict(line=None)
        self.assertTrue(no_line.startswith("unverified"), no_line)
        # The review of r11: the same error on another addon's file with the same path inside it, whose
        # line 15 the witness of this addon's file would find in First's entry.
        other = "other_addon/i18n/es.po"
        for changes in ({"file": other}, {"file": other, "files": [other]}, {"file": other, "line": first}):
            moved = verdict(**changes)
            self.assertTrue(moved.startswith("wrong place"), (changes, moved))
        # The review of r12: the same error on a path that names no addon, which is the case's path inside
        # its addon, is not the case's file either: the comparison never supplies a missing addon.
        for changes in ({"file": self.ES}, {"file": self.ES, "files": [self.ES]}, {"file": self.ES, "line": first}):
            bare_path = verdict(**changes)
            self.assertTrue(bare_path.startswith("wrong place"), (changes, bare_path))
        # A witness without the addon of the case binds no file: nothing is compared against a bare path.
        anonymous = {**expect, "witness": {key: value for key, value in seen.items() if key != "addon"}}
        result = differential.classify({"native": "changed"}, None, (2, [], error, cause, None), anonymous, False)
        self.assertTrue(result.startswith("wrong place"), result)

    def test_destination_is_compared(self):
        """The review's r7 probe: NATIVE-DIFF of the right class and file but another destination is a divergence."""
        twin = differential.unless_inert({self.ES: "without the twin"}, "NATIVE-DIFF", self.ES)
        self.assertEqual(self.classify(self.EDITED, self.error("NATIVE-DIFF", key=self.KEY), twin), "agree")
        # The destination of an entry without the key and line of that entry cannot be bound to it.
        keyless = self.classify(self.EDITED, self.error("NATIVE-DIFF"), twin)
        self.assertTrue(keyless.startswith("unverified"), keyless)
        manifest = self.error("NATIVE-DIFF", destination="manifest:summary")
        self.assertEqual(self.classify(self.EDITED, manifest, twin), "agree")
        wrong = self.classify(
            self.EDITED, self.error("NATIVE-DIFF", destination="res.partner,name:probe.unrelated"), twin
        )
        self.assertTrue(wrong.startswith("wrong destination"), wrong)
        none = self.classify(self.EDITED, self.error("NATIVE-DIFF", destination=None), twin)
        self.assertTrue(none.startswith("wrong destination"), none)
        unstructured = (2, [], "wrong destination res.partner,name:probe.unrelated", {"code": "NATIVE-DIFF"}, None)
        self.assertNotEqual(self.classify(self.EDITED, unstructured, twin), "agree")
        self.assertTrue(self.classify(self.EDITED, unstructured[:3] + (None, None), twin).startswith("unverified"))

    def test_locus_without_destination(self):
        """Odoo's failure is a READER error at a touched entry: its key, else its line."""
        self.assertEqual(
            self.classify(None, self.error("READER", destination=None, key=self.KEY), differential.accept()), "agree"
        )
        other = self.classify(None, self.error("READER", destination=None, key=("", "Other")), differential.accept())
        self.assertTrue(other.startswith("wrong locus"), other)
        self.assertEqual(
            self.classify(None, self.error("READER", destination=None, line=7), differential.accept()), "agree"
        )
        far = self.classify(None, self.error("READER", destination=None, line=40), differential.accept())
        self.assertTrue(far.startswith("wrong locus"), far)
        # The key of an untouched entry at its own line: the line is in that entry, the key is not touched.
        untouched = self.classify(
            None, self.error("READER", destination=None, key=("", "Other"), line=11), differential.accept()
        )
        self.assertTrue(untouched.startswith("wrong locus"), untouched)
        # A key the mutation does not touch, at a line outside every touched block.
        stray = self.classify(
            None, self.error("READER", destination=None, key=("", "Other"), line=40), differential.accept()
        )
        self.assertTrue(stray.startswith("wrong locus"), stray)

    def test_ambiguity_is_taken_from_odoo_not_from_the_message(self):
        """An ambiguity error agrees only where swapping the values changes Odoo's result."""
        claimed = self.error("AMBIGUOUS")
        self.assertTrue(
            self.classify(self.CONTROL, self.error("INPUT"), differential.accept()).startswith("false red")
        )
        self.assertTrue(self.classify(self.CONTROL, claimed, differential.accept()).startswith("false red"))
        pair = differential.ambiguous({self.ES: "values swapped"}, self.ES)
        same = self.classify(self.EDITED, claimed, pair, lambda files: self.EDITED)
        self.assertTrue(same.startswith("false red"), same)
        self.assertEqual(
            self.classify(self.EDITED, self.error("AMBIGUOUS", key=self.KEY), pair, lambda files: self.CONTROL),
            "agree",
        )
        wrong = self.classify(self.EDITED, self.error("NATIVE-DIFF"), pair, lambda files: self.CONTROL)
        self.assertTrue(wrong.startswith("wrong cause"), wrong)

    def test_merge_loss_and_failure_controls(self):
        """A merge that changes the entries' values must be its input error, at its file; Odoo's failure a READER one."""
        twin = differential.unless_inert({self.ES: "without the twin"}, "NATIVE-DIFF", self.ES)
        elsewhere = self.classify(self.EDITED, self.error("NATIVE-DIFF", "i18n/fr.po"), twin)
        self.assertTrue(elsewhere.startswith("wrong place"), elsewhere)
        self.assertTrue(self.classify(self.EDITED, (0, [], None, {}, self.EDITED), twin).startswith("false green"))
        self.assertEqual(self.classify(self.CONTROL, (0, [], None, {}, self.CONTROL), twin), "agree")
        missed = self.classify(None, (0, [], None, {}, self.CONTROL), differential.accept())
        self.assertTrue(missed.startswith("false green"), missed)
        other = self.classify(None, self.error("NATIVE-DIFF"), differential.accept())
        self.assertTrue(other.startswith("wrong cause"), other)


if __name__ == "__main__":
    unittest.main()
