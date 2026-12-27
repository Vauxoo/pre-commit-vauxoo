"""Negative controls of the catalogue lint hook (pre_commit_vauxoo.hooks.check_catalogues).

Run with ``pytest tests/``. The catalogue cases mutate the fixture project catalogues in memory
only (``Source`` overrides), so each one proves the exact finding a real change of that kind
produces; the dependency cases build small synthetic repositories.
"""

import ast
import contextlib
import errno
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_catalogues_support import PROJECT  # noqa: E402

from pre_commit_vauxoo.hooks import check_catalogues as lint  # noqa: E402

lint.REPO = PROJECT
REPO = PROJECT
CONFIG = lint.CATALOGUE_CONFIG
COMPOSED = "Create a Customer"
COMPOSED_REF = "model:ir.model,website_form_label:club.model_res_partner"


def read(path):
    return (REPO / path).read_text(encoding="utf-8")


def edit_entry(text, msgid, change):
    """Apply ``change`` to the lines of the one catalogue entry whose msgid is ``msgid``."""
    blocks = text.split("\n\n")
    hits = [
        i for i, block in enumerate(blocks) if f"msgid {json.dumps(msgid, ensure_ascii=False)}" in block.split("\n")
    ]
    if len(hits) != 1:
        raise AssertionError(f"{msgid!r} found {len(hits)} times")
    blocks[hits[0]] = "\n".join(change(blocks[hits[0]].split("\n")))
    return "\n\n".join(blocks)


def entry_line(text, msgid):
    """The line polib (and so the lint) reports for the entry of ``msgid``: the first line of its block."""
    lines = text.split("\n")
    index = lines.index(f"msgid {json.dumps(msgid, ensure_ascii=False)}")
    while index and lines[index - 1]:
        index -= 1
    return index + 1


BILLING = [f"billing/i18n/{name}" for name in ("billing.pot", "es.po", "fr.po")]
DISPLAY = '\nmsgid "Display Name"\n'


def review_r4_cases():
    """The reviewer's r4 mutations of billing: (name, overrides, expected input error or None)."""
    es = BILLING[1]
    blank = read(es).replace(DISPLAY + "msgstr ", DISPLAY + "\nmsgstr ", 1)
    lines = read(es).split("\n")
    marker = lines.index("#. odoo-python")
    spaced = "\n".join([*lines[:marker], "#.  odoo-python", *lines[marker + 1 :]])
    readme = "code:addons/billing/README.rst:bad"
    python = "code:addons/billing/models/billing_transaction.py:bad"

    def prefixed(prefix):
        return {path: read(path).replace(DISPLAY, f"\n{prefix}{DISPLAY}", 1) for path in BILLING}

    return (
        ("blank line between msgid and msgstr", {es: blank}, None),
        ("two spaces before odoo-python", {es: spaced}, None),
        ("#~ #: before an active entry", prefixed(f"#~ #: {readme}"), f"malformed occurrence {readme!r}"),
        (
            "#. odoo-python and #~ #: before an active entry",
            prefixed(f"#. odoo-python\n#~ #: {python}"),
            f"malformed occurrence {python!r}",
        ),
    )


def config(change):
    data = json.loads(read(CONFIG))
    change(data)
    return json.dumps(data)


EXTRA_POT = "core/i18n_extra/core.pot"
OPEN_TAB = "(Open in new tab)"


def review_r5_cases():
    """The reviewer's r5 probes: (name, overrides, None for exit 0, a list of findings, or the input error).

    An input error is (path, msgid of the entry whose line it names, text after ``<path>:<line>: ``).
    """
    pot, es, _fr = BILLING
    display = "model:ir.model.fields,field_description:billing.field_billing_record__display_name"
    merged = f"{es} read beside {pot}, as Odoo loads it, the importer destination {display}"

    def shadow(value):
        return f'\n#~ msgid "Display Name"\n#~ msgstr "{value}"\n'

    extra = lint.polib.pofile(read("core/i18n_extra/es.po"))
    first = next(item for item in extra if not item.obsolete)
    subset = lint.polib.POFile()
    subset.metadata = {key: value for key, value in extra.metadata.items() if key not in ("Language", "Plural-Forms")}
    subset.append(lint.polib.POEntry(msgid=first.msgid, comment=first.comment, occurrences=first.occurrences))
    python = next(item for item in lint.polib.pofile(str(REPO / pot)) if "odoo-python" in item.comment)
    static = "code:addons/billing/static/src/synthetic.js:0"
    second = read(pot).replace(
        f"#: {python.occurrences[0][0]}:0\nmsgid {json.dumps(python.msgid)}",
        f"#: {python.occurrences[0][0]}:0\n#: {static}\nmsgid {json.dumps(python.msgid)}",
        1,
    )
    marker = f"{python.msgid[:60]!r} has comments ['odoo-python'], its code references need ['odoo-javascript', 'odoo-python']"
    return (
        (
            "obsolete entry of an active key in the .pot",
            {pot: read(pot) + shadow("")},
            (es, "Display Name", f"{merged} gets nothing, though this entry gives 'Nombre mostrado'"),
        ),
        (
            "obsolete entry of an active key with another msgstr in es.po",
            {es: read(es) + shadow("Stale synthetic value")},
            (es, None, f"{merged} gets 'Stale synthetic value' here, but the catalogue entry at {es}:"),
        ),
        ("obsolete entry of an active key with an empty msgstr in es.po", {es: read(es) + shadow("")}, None),
        (
            "obsolete entry of another key in the .pot",
            {pot: read(pot) + '\n#~ msgid "Unrelated retired label"\n#~ msgstr ""\n'},
            None,
        ),
        (
            "malformed core.pot beside i18n_extra",
            {EXTRA_POT: f'#. module: core\n#: code:addons/core/README.rst:bad\nmsgid "{OPEN_TAB}"\nmsgstr ""\n'},
            (EXTRA_POT, OPEN_TAB, "malformed occurrence 'code:addons/core/README.rst:bad' of '(Open in new tab)'"),
        ),
        (
            "valid core.pot beside i18n_extra with one key",
            {EXTRA_POT: str(subset)},
            (
                "core/i18n_extra/es.po",
                None,
                "core/i18n_extra/es.po read beside core/i18n_extra/core.pot, as Odoo loads it",
            ),
        ),
        (
            "second, static code reference after a Python one",
            {pot: second, "billing/static/src/synthetic.js": ""},
            [("MARKER", path, marker) for path in BILLING],
        ),
    )


REGIONAL = "core/i18n_extra/es_419.po"


def review_r6_cases():
    """The reviewer's r6 probes on the repository: (name, overrides, None for exit 0, or an input error as in r5).

    An optional regional catalogue Odoo loads for es (``get_base_langs('es')`` is es, es_419), and the
    kind of a field, which is its definition and not the prefix of an obsolete occurrence.
    """
    _pot, es, _fr = BILLING
    header = read("core/i18n_extra/es.po").split("\n\n", 1)[0].replace('"Language: es\\n"', '"Language: es_419\\n"')
    regional = (
        "#. module: core\n#: model_terms:ir.ui.view,arch_db:core.sign_in_label\n"
        'msgid "Log in"\nmsgstr "Entrada regional"\n'
    )
    malformed = '#. module: core\n#: code:addons/core/README.rst:bad\nmsgid "Log in"\nmsgstr "Entrada regional"\n'
    summary = next(
        item for item in lint.polib.pofile(read(es)) if "summary:base.module_billing" in item.occurrences[0][0]
    )
    hint = (
        "\n#. module: billing\n#: model_terms:ir.module.module,summary:base.module_billing\n"
        '#~ msgid "Retired"\n#~ msgstr "Retirado"\n'
    )
    twin = f'\n#~ msgid {json.dumps(summary.msgid, ensure_ascii=False)}\n#~ msgstr "Resumen antiguo"\n'
    unknown = "".join(
        f'\n#. module: billing\n#: {kind}:synthetic.model,label:billing.synthetic\n#~ msgid "{msgid}"\n#~ msgstr "x"\n'
        for kind, msgid in (("model", "Retired one"), ("model_terms", "Retired two"))
    )
    destination = "model:ir.module.module,summary:base.module_billing"
    return (
        ("valid es_419 catalogue in i18n_extra", {REGIONAL: f"{header}\n\n{regional}"}, None),
        (
            "malformed es_419 catalogue in i18n_extra",
            {REGIONAL: f"{header}\n\n{malformed}"},
            (REGIONAL, "Log in", "malformed occurrence 'code:addons/core/README.rst:bad' of 'Log in'"),
        ),
        ("obsolete entry naming a scalar field model_terms:", {es: read(es) + hint}, None),
        (
            "the same, with an obsolete twin of the live summary",
            {es: read(es) + twin + hint},
            (es, None, f"{es} read beside {BILLING[0]}, as Odoo loads it, the importer destination {destination}"),
        ),
        (
            "a field outside the record named model: and model_terms:",
            {es: read(es) + unknown},
            (es, None, f"synthetic.model,label is not in {lint.FIELD_KINDS}, so its kind"),
        ),
    )


def review_r7_cases():
    """The reviewer's r7 probes on the repository, as ``review_r6_cases``: a unanimous prefix is not a definition.

    A field the record lacks, named ``model:`` alike in the .pot, es.po and fr.po, has no kind the lint
    can vouch for; ``hr.job,description`` is plain HTML in ``hr`` and ``html_translate`` once
    ``website_hr_recruitment`` is loaded, which billing does not depend on.
    """

    def appended(ref, values):
        return {
            path: read(path) + f'\n#. module: billing\n#: {ref}\nmsgid "Job summary source"\nmsgstr "{value}"\n'
            for path, value in zip(BILLING, values, strict=True)
        }

    values = ("", "Resumen", "Résumé")
    regenerate = "generate the record again from the registry of a database where Odoo installed the modules"
    return (
        (
            "a field outside the record named model: in the .pot, es.po and fr.po alike",
            appended("model:synthetic.job,summary:billing.probe_job", values),
            (BILLING[0], "Job summary source", f"synthetic.job,summary is not in {lint.FIELD_KINDS}"),
        ),
        (
            "the same with the field kinds record lacking it: how to regenerate the record",
            appended("model:synthetic.job,summary:billing.probe_job", values),
            (BILLING[0], "Job summary source", regenerate),
        ),
        (
            "a field an addon outside the dependencies of billing makes translatable",
            appended("model_terms:hr.job,description:billing.probe_job", values),
            (
                BILLING[0],
                "Job summary source",
                "hr.job,description is not a stored translated field with the dependencies of billing, and "
                "translated by terms (model_terms:) once website_hr_recruitment is loaded",
            ),
        ),
    )


class TestCatalogueLint(unittest.TestCase):
    def run_lint(self, overrides):
        return lint.lint_catalogues(REPO, overrides)

    def assert_findings(self, overrides, *expected):
        """The exact findings (code, path, detail); each one about an entry names it (its key)."""
        code, findings, _stats, error = self.run_lint(overrides)
        self.assertIsNone(error)
        self.assertEqual([tuple(finding[:3]) for finding in findings], [tuple(item) for item in expected])
        for finding in findings:
            if finding.code not in {"CAT-MISSING", "CAT-EMPTY", "EXTRA-UNDECLARED"} and not finding.code.startswith(
                "EXC-"
            ):
                self.assertIsNotNone(finding.key, finding)
        self.assertEqual(code, 1 if expected else 0)
        return findings

    def assert_input_error(self, overrides, fragment):
        code, findings, _stats, error = self.run_lint(overrides)
        self.assertEqual((code, findings), (2, []))
        self.assertIn(fragment, error)

    def test_repository_is_clean(self):
        code, findings, stats, error = self.run_lint({})
        self.assertEqual((code, findings, error), (0, [], None))
        self.assertEqual(stats["composed_only"], 2)
        self.assertGreater(stats["pot_keys"], 0)

    def test_missing_pot(self):
        path = "billing/i18n/billing.pot"
        self.assert_findings({path: None}, ("CAT-MISSING", path, "expected catalogue is missing"))

    def test_missing_po(self):
        for path in ("billing/i18n/es.po", "core/i18n_extra/fr.po"):
            with self.subTest(path=path):
                self.assert_findings({path: None}, ("CAT-MISSING", path, "expected catalogue is missing"))

    def test_scope_does_not_come_from_existing_catalogues(self):
        """An addon with terms but no catalogue at all is still expected to have all three."""
        removed = {f"mailer/i18n/{name}": None for name in ("mailer.pot", "es.po", "fr.po")}
        removed["mailer/i18n/identity_terms.json"] = None
        self.assert_findings(
            removed,
            *(
                ("CAT-MISSING", f"mailer/i18n/{name}", "expected catalogue is missing")
                for name in ("mailer.pot", "es.po", "fr.po")
            ),
        )

    def test_scope_from_python_terms(self):
        """An addon without metadata nor data files is in scope by its fields or _() calls, and only then."""
        manifest = {"zz_probe/__manifest__.py": repr({"depends": ["base"], "data": []})}
        for code, expected in (
            ("name = fields.Char()", True),
            ("label = _('Probe')", True),
            ("label = _ \\\n    ('Probe')", True),
            ("x = 1", False),
        ):
            with self.subTest(code=code):
                overrides = dict(manifest, **{"zz_probe/models/probe.py": f"{code}\n"})
                self.assert_findings(overrides, *(self.missing_probe() if expected else []))

    @staticmethod
    def missing_probe():
        return [
            ("CAT-MISSING", f"zz_probe/i18n/{name}", "expected catalogue is missing")
            for name in ("zz_probe.pot", "es.po", "fr.po")
        ]

    def test_scope_from_module_metadata(self):
        """Odoo translates the name, summary and description of every module (or its README), and demo records."""
        cases = [({key: f"Synthetic {key}", "depends": ["base"]}, {}) for key in lint.MANIFEST_TERMS]
        cases.append(({"depends": ["base"]}, {"zz_probe/README.rst": "Synthetic description\n"}))
        cases.append(({"depends": ["base"], "demo": ["demo/terms.xml"]}, {"zz_probe/demo/terms.xml": "<odoo/>"}))
        for manifest, files in cases:
            with self.subTest(manifest=manifest, files=sorted(files)):
                overrides = {"zz_probe/__manifest__.py": repr(manifest), **files}
                self.assert_findings(overrides, *self.missing_probe())

    def test_no_default_languages(self):
        """The configuration chooses the languages: none is required unless the caller asks for it."""
        identity = "billing/i18n/identity_terms.json"
        overrides = {
            CONFIG: config(
                lambda data: data.update(
                    languages=["es"], composed_only=[item for item in data["composed_only"] if item["lang"] == "es"]
                )
            ),
            identity: json.dumps([item for item in json.loads(read(identity)) if item["lang"] == "es"]),
        }
        code, _findings, _stats, error = self.run_lint(overrides)
        self.assertIsNone(error)
        self.assertEqual(code, 0)
        code, findings, _stats, error = self.run_lint({
            CONFIG: config(lambda data: data.update(languages=[], composed_only=[]))
        })
        self.assertEqual((code, findings), (2, []))
        self.assertIn("'languages' is empty", error)
        code, findings, _stats, error = lint.lint_catalogues(REPO, overrides, required=("fr",))
        self.assertEqual((code, findings), (2, []))
        self.assertIn("'languages' must include ['fr']", error)

    def test_malformed_manifest_file_lists(self):
        """A malformed data or demo list is an input error even when another term already puts the addon in scope."""
        path = "billing/__manifest__.py"
        manifest = ast.literal_eval(read(path))
        self.assertTrue(manifest["name"] and any(item.endswith(".xml") for item in manifest["data"]))
        for field, value in (("data", 42), ("data", [manifest["data"][0], 42]), ("demo", 42)):
            with self.subTest(field=field, value=value):
                code, findings, _stats, error = self.run_lint({path: repr(dict(manifest, **{field: value}))})
                self.assertEqual((code, findings, error), (2, [], f"{path}: {field!r} must be a list of paths"))

    def test_key_missing_from_one_po(self):
        path = "billing/i18n/es.po"
        mutated = edit_entry(read(path), "Display Name", lambda lines: [])
        self.assert_findings({path: mutated}, ("KEY-MISSING", path, "'Display Name' of the .pot is missing"))

    def test_untranslated_and_fuzzy_keys(self):
        path = "billing/i18n/fr.po"
        empty = edit_entry(read(path), "Display Name", lambda lines: [*lines[:-1], 'msgstr ""'])
        self.assert_findings({path: empty}, ("KEY-EMPTY", path, "'Display Name' has an empty msgstr"))
        fuzzy = edit_entry(read(path), "Display Name", lambda lines: ["#, fuzzy", *lines])
        self.assert_findings({path: fuzzy}, ("KEY-FUZZY", path, "'Display Name' is fuzzy"))

    def test_stale_identity_term(self):
        path = "billing/i18n/identity_terms.json"
        records = json.loads(read(path))
        records.append({"lang": "es", "msgctxt": "", "msgid": "No such term"})
        self.assert_findings(
            {path: json.dumps(records)},
            ("IDENTITY-STALE", path, "es:'No such term' is not a key of the .pot"),
        )

    def test_untracked_extra_key(self):
        overrides = {CONFIG: config(lambda data: data.update(composed_only=[]))}
        self.assert_findings(
            overrides,
            *(
                (
                    "KEY-EXTRA",
                    f"club/i18n/{lang}.po",
                    f"{COMPOSED!r} is not a key of the .pot nor a composed_only exception",
                )
                for lang in ("es", "fr")
            ),
        )

    def test_stale_exception(self):
        path = "club/i18n/es.po"
        mutated = edit_entry(read(path), COMPOSED, lambda lines: [])
        self.assert_findings(
            {path: mutated},
            ("EXC-STALE", CONFIG, f"club/es:{COMPOSED!r} is no longer an active key of the .po"),
        )

    def test_exception_of_a_foreign_addon(self):
        def change(data):
            data["composed_only"].append(dict(data["composed_only"][0], module="website_sale"))

        self.assert_findings(
            {CONFIG: config(change)},
            ("EXC-ADDON", CONFIG, f"website_sale/es:{COMPOSED!r} names no catalogue addon of this repository"),
        )

    def test_exception_with_empty_metadata(self):
        for field in ("origin", "why"):
            with self.subTest(field=field):
                overrides = {CONFIG: config(lambda data, field=field: data["composed_only"][1].update({field: " "}))}
                self.assert_findings(
                    overrides,
                    ("EXC-METADATA", CONFIG, f"club/fr:{COMPOSED!r} needs a non-empty origin and why"),
                )

    def test_exception_with_an_extra_occurrence(self):
        path = "club/i18n/es.po"
        extra = "model:ir.model,website_form_label:base.model_res_partner"
        mutated = edit_entry(read(path), COMPOSED, lambda lines: [*lines[:2], f"#: {extra}", *lines[2:]])
        self.assert_findings(
            {path: mutated},
            (
                "EXC-OCCURRENCES",
                CONFIG,
                f"club/es:{COMPOSED!r} occurrences differ: only in the .po [{extra!r}], only in the exception []",
            ),
        )
        overrides = {CONFIG: config(lambda data: data["composed_only"][1]["occurrences"].append(extra))}
        self.assert_findings(
            overrides,
            (
                "EXC-OCCURRENCES",
                CONFIG,
                f"club/fr:{COMPOSED!r} occurrences differ: only in the .po [], only in the exception [{extra!r}]",
            ),
        )

    def test_duplicate_and_redundant_exceptions(self):
        overrides = {CONFIG: config(lambda data: data["composed_only"].append(data["composed_only"][0]))}
        self.assert_findings(overrides, ("EXC-DUPLICATE", CONFIG, f"club/es:{COMPOSED!r} is listed twice"))
        pot = "club/i18n/club.pot"
        added = read(pot) + f'\n#. module: club\n#: {COMPOSED_REF}\nmsgid "{COMPOSED}"\nmsgstr ""\n'
        self.assert_findings(
            {pot: added},
            *(("EXC-REDUNDANT", CONFIG, f"club/{lang}:{COMPOSED!r} is a key of the .pot") for lang in ("es", "fr")),
        )

    def test_python_marker_removed(self):
        msgid = "Monthly instalment"
        expected = f"{msgid!r} has comments [], its code references need ['odoo-python']"
        for path in ("school/i18n/school.pot", "school/i18n/es.po"):
            with self.subTest(path=path):
                mutated = edit_entry(read(path), msgid, lambda lines: [ln for ln in lines if ln != "#. odoo-python"])
                self.assert_findings({path: mutated}, ("MARKER", path, expected))

    def test_record_reference_drift_in_a_po(self):
        """Require record references to agree even when the native importer would repair them from a sibling POT."""
        path = "billing/i18n/fr.po"
        dropped = "model:ir.model.fields,field_description:billing.field_billing_transaction__display_name"
        mutated = edit_entry(read(path), "Display Name", lambda lines: [ln for ln in lines if ln != f"#: {dropped}"])
        self.assert_findings(
            {path: mutated},
            (
                "REF-DRIFT",
                path,
                f"'Display Name' occurrences differ from the .pot: only in the .po [], only in the .pot {[dropped]}",
            ),
        )

    def test_code_reference_drift_in_one_po(self):
        """The odoo-python comment stays, so only the comparison with the .pot sees the lost occurrence."""
        msgid = "Monthly instalment"
        dropped = "code:addons/school/controllers/enrollment/portal.py:0"

        def drop(lines):
            self.assertIn("#. odoo-python", lines)
            return [line for line in lines if line != f"#: {dropped}"]

        for lang in ("es", "fr"):
            path = f"school/i18n/{lang}.po"
            with self.subTest(path=path):
                mutated = edit_entry(read(path), msgid, drop)
                self.assert_findings(
                    {path: mutated},
                    (
                        "REF-DRIFT",
                        path,
                        f"{msgid!r} occurrences differ from the .pot: only in the .po [], only in the .pot {[dropped]}",
                    ),
                )

    def test_loader_metadata_shared_by_all_catalogues(self):
        """A defect present in the .pot and both .po is no drift: Odoo's loader rejects each of them."""
        msgid, code_ref = "Monthly instalment", "code:addons/school/controllers/enrollment/portal.py:0"
        bad = code_ref.replace(":0", ":bad")
        school = [f"school/i18n/{name}" for name in ("school.pot", "es.po", "fr.po")]
        billing_paths = [f"billing/i18n/{name}" for name in ("billing.pot", "es.po", "fr.po")]
        cases = (
            (
                school,
                msgid,
                lambda ln: [f"#: {bad}" if line == f"#: {code_ref}" else line for line in ln],
                f"malformed occurrence {bad!r}",
            ),
            (
                billing_paths,
                "Display Name",
                lambda ln: [line for line in ln if not line.startswith("#. module:")],
                "active entry 'Display Name' without a first '#. module:' comment",
            ),
        )
        for paths, key, change, reason in cases:
            with self.subTest(reason=reason):
                overrides = {path: edit_entry(read(path), key, change) for path in paths}
                line = entry_line(overrides[paths[0]], key)
                self.assert_input_error(overrides, f"{paths[0]}:{line}: {reason}")

    def test_review_r4_native_parity(self):
        """Valid native input passes; a malformed occurrence polib attaches to an active entry is an input error."""
        for name, overrides, error in review_r4_cases():
            with self.subTest(name=name):
                if error is None:
                    self.assert_findings(overrides)
                else:
                    line = entry_line(overrides[BILLING[0]], "Display Name")
                    self.assert_input_error(overrides, f"{BILLING[0]}:{line}: {error}")

    def test_review_r5_native_parity(self):
        """Collisions in polib's merge and a .pot beside i18n_extra change what Odoo loads: input errors."""
        for name, overrides, expected in review_r5_cases():
            with self.subTest(name=name):
                if expected is None or isinstance(expected, list):
                    self.assert_findings(overrides, *(expected or []))
                    continue
                path, msgid, error = expected
                line = str(entry_line(overrides.get(path) or read(path), msgid)) if msgid else r"\d+"
                code, findings, _stats, message = self.run_lint(overrides)
                self.assertEqual((code, findings), (2, []))
                self.assertRegex(message, rf"^{re.escape(path)}:{line}: ")
                self.assertIn(error, message)

    def test_review_r6_native_parity(self):
        """Every catalogue Odoo loads for a language is read, and a field has the kind of its definition."""
        for name, overrides, expected in review_r6_cases() + review_r7_cases():
            with self.subTest(name=name):
                if expected is None:
                    self.assert_findings(overrides)
                    continue
                path, msgid, error = expected
                line = str(entry_line(overrides.get(path) or read(path), msgid)) if msgid else r"\d+"
                code, findings, _stats, message = self.run_lint(overrides)
                self.assertEqual((code, findings), (2, []))
                self.assertRegex(message, rf"^{re.escape(path)}:{line}: ")
                self.assertIn(error, message)

    def test_regional_catalogue_value_is_the_one_odoo_keeps(self):
        """A valid es_419 catalogue overrides es at module load: the lint reads the value Odoo selects."""
        overrides = dict(review_r6_cases()[0][1])
        for regional in (overrides, {}):
            with self.subTest(regional=bool(regional)):
                views = {}
                code, findings, _stats, error = lint.lint_catalogues(REPO, regional, views=views)
                self.assertEqual((code, findings, error), (0, [], None))
                module = views["core"]["module"]
                rows = [row for row in module["es"]["importer"] if row[3] == "core.sign_in_label"]
                self.assertEqual(
                    rows,
                    [
                        [
                            "model_terms",
                            "ir.ui.view",
                            "arch_db",
                            "core.sign_in_label",
                            "Log in",
                            "Entrada regional" if regional else "Ingresar",
                        ]
                    ],
                )
                self.assertEqual("es_419" in module, bool(regional))
                self.assertEqual("i18n_extra/es_419.po" in views["core"]["files"], bool(regional))

    def test_field_kinds_record(self):
        """The field kinds record must be there and well formed; a translation Odoo drops for its kind is an input error."""
        self.assert_input_error({lint.FIELD_KINDS: None}, f"{lint.FIELD_KINDS}: missing file")
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps({"fields": {"ir.ui.view,arch_db": "terms"}})},
            "expected an object with 'fields', 'targets' and 'depends'",
        )
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps({"fields": {"ir.ui.view,arch_db": "terms"}, "targets": {}, "depends": {}})},
            "'ir.ui.view,arch_db': 'terms' is not a chain of [addon, model, model_terms or null]",
        )
        record = json.loads(read(lint.FIELD_KINDS))
        record["fields"]["ir.ui.view,arch_db"] = [["base", "model"]]
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps(record)},
            "Odoo drops the translation of model_terms:ir.ui.view,arch_db:",
        )
        # The last definition of the chain among the dependencies holds, not the final one of every addon.
        record["fields"]["ir.ui.view,arch_db"] = [["base", "model_terms"], ["synthetic_extension", "model"]]
        record["depends"]["synthetic_extension"] = ["base"]
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps(record)},
            "once synthetic_extension is loaded, which is not loaded with the dependencies of",
        )
        manifest = "billing/__manifest__.py"
        parsed = ast.literal_eval(read(manifest))
        parsed["depends"] = ["synthetic_extension", *parsed["depends"]]
        depends = repr(parsed)
        self.assertNotEqual(depends, read(manifest))
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps(record), manifest: depends},
            "ir.ui.view,arch_db is translated as a whole (model:)",  # core depends on billing
        )
        del record["depends"]["synthetic_extension"]
        self.assert_input_error(
            {lint.FIELD_KINDS: json.dumps(record), manifest: depends},
            "billing depends on synthetic_extension, which is not an addon of the repository nor of",
        )

    def test_field_kinds_record_is_bound_to_its_inputs(self):
        """Without Odoo a stale record is a warning, never a kind or a verdict.

        Only ``school.grade,name``'s definition changes (``translate=False``); the record still says
        ``model``. The registry decides when the project checks it there, the lint only warns. The
        header holds the sha256 of each repository file whose definitions the registry read; a
        mismatch or a removed file warns, naming how to generate the record again, and the lint's
        verdict does not change. A model class that defines a field the record holds without being an
        input, or a translated field the record lacks, warns too. A header without them is still an
        input error.
        """
        grade = "school/models/school.py"
        record = json.loads(read(lint.FIELD_KINDS))
        self.assertIn(grade, record["header"]["inputs"])
        self.assertEqual(lint.field_kinds_warnings(REPO), [])
        untranslated = read(grade).replace("translate=True", "translate=False")
        self.assertNotEqual(untranslated, read(grade))
        stale = f"{grade}: {lint.FIELD_KINDS} was read from another version of this file"
        for text in (untranslated, None):
            with self.subTest(grade=text is not None):
                warnings = lint.field_kinds_warnings(REPO, {grade: text})
                self.assertEqual(len(warnings), 1)
                self.assertIn(stale, warnings[0])
                self.assertIn(lint.REGENERATE, warnings[0])
                self.assertEqual(self.run_lint({grade: text})[:2], (0, []))
        extension = "club/models/extension.py"
        text = (
            "from odoo import fields, models\n\n\nclass Grade(models.Model):\n"
            '    _inherit = "school.grade"\n\n    name = fields.Text()\n    motto = fields.Char(translate=True)\n'
        )
        self.assertEqual(
            [warning.split(";", maxsplit=1)[0] for warning in lint.field_kinds_warnings(REPO, {extension: text})],
            [
                f"{extension}: defines the translated field school.grade,motto, which {lint.FIELD_KINDS} lacks",
                f"{extension}: defines school.grade,name, which {lint.FIELD_KINDS} holds without having read this file",
            ],
        )
        for name in ("inputs", "odoo", "generated"):
            header = {key: value for key, value in record["header"].items() if key != name}
            self.assert_input_error(
                {lint.FIELD_KINDS: json.dumps({**record, "header": header})},
                "expected a header with 'generated', 'odoo' and 'inputs'",
            )
        # A tree without the addon of an input (some addons copied alone) does not compare it.
        probe = "probes/probe_base/models/probe.py"
        self.assertIn(probe, record["header"]["inputs"])
        manifest = "probes/probe_base/__manifest__.py"
        self.assertEqual(lint.field_kinds_warnings(REPO, {manifest: None, probe: "changed"}), [])
        self.assertEqual(len(lint.field_kinds_warnings(REPO, {probe: "changed"})), 1)

    def test_i18n_and_i18n_extra_agree(self):
        """A destination i18n and i18n_extra both translate takes the later value at module load: they must agree."""
        path = "core/i18n/es.po"
        changed = edit_entry(read(path), "Log in", lambda lines: [*lines[:-1], 'msgstr "Iniciar sesión"'])
        line = entry_line(changed, "Log in")
        extra_line = entry_line(read("core/i18n_extra/es.po"), "Log in")
        self.assert_input_error(
            {path: changed},
            f"core/i18n_extra/es.po:{extra_line}: the module load of core in es, the importer destination "
            "model_terms:ir.ui.view,arch_db:core.sign_in_label 'Log in' gets 'Ingresar' here and "
            f"'Iniciar sesión' at {path}:{line}; Odoo keeps the one it reads last",
        )

    def test_malformed_gettext_syntax(self):
        """Odoo's loader fails on a trailing msgctxt and polib rejects a repeated field; the lint names file and line."""
        for lang in ("es", "fr"):
            path = f"billing/i18n/{lang}.po"
            text = read(path)
            orphan = f'{text}\nmsgctxt "Orphan context"\n'
            twice = edit_entry(text, "Display Name", lambda lines: [*lines, 'msgstr "Repeated value"'])
            for mutated, anchor, reason in (
                (
                    orphan,
                    'msgctxt "Orphan context"',
                    "active entry Orphan context|'' without a first '#. module:' comment",
                ),
                (twice, 'msgstr "Repeated value"', "polib, Odoo's reader, rejects it (Syntax error in po file (line"),
            ):
                with self.subTest(path=path, reason=reason):
                    line = mutated.split("\n").index(anchor) + 1
                    self.assert_input_error({path: mutated}, f"{path}:{line}: {reason}")

    def test_python_string_forms(self):
        """polib rejects a second quote inside a token; single quotes give Odoo's reader the same key."""
        path = "billing/i18n/es.po"
        lines = read(path).split("\n")
        index = lines.index('msgid "Display Name"')
        self.assertEqual(lines[index + 1], 'msgstr "Nombre mostrado"')
        cases = (
            (['msgid "Display " "Name"'], index + 1),
            (['msgid r"Display Name"'], index + 1),
            (['msgid """Display Name"""'], index + 1),
            (['msgid ""', '"Display " "Name"'], index + 2),
        )
        for replacement, line in cases:
            with self.subTest(replacement=replacement):
                mutated = "\n".join([*lines[:index], *replacement, *lines[index + 1 :]])
                self.assert_input_error(
                    {path: mutated}, f"{path}:{line}: polib, Odoo's reader, rejects it (unescaped double quote found)"
                )
        self.assert_findings({path: "\n".join([*lines[:index], "msgid 'Display Name'", *lines[index + 1 :]])})

    def test_cli_on_malformed_syntax(self):
        """The command line prints the input error alone and exits 2, without a traceback."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(REPO / "billing", root / "billing")
        (root / ".gitlab").mkdir()
        (root / CONFIG).write_text(config(lambda data: data.update(i18n_extra=[], composed_only=[])), encoding="utf-8")
        (root / lint.FIELD_KINDS).write_text(read(lint.FIELD_KINDS), encoding="utf-8")
        command = [sys.executable, lint.__file__, "catalogues", "--root", str(root)]
        clean = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual((clean.returncode, clean.stderr), (0, ""))
        orphan = read("billing/i18n/fr.po")
        joined = read("billing/i18n/es.po").split("\n")
        index = joined.index('msgid "Display Name"')
        joined[index] = 'msgid "Display " "Name"'
        cases = (
            (
                "billing/i18n/fr.po",
                f'{orphan}\nmsgctxt "Orphan context"\n',
                f"{len(orphan.split(chr(10))) + 1}: active entry Orphan context|'' without a first '#. module:' "
                "comment, which Odoo's loader needs",
            ),
            (
                "billing/i18n/es.po",
                "\n".join(joined),
                f"{index + 1}: polib, Odoo's reader, rejects it (unescaped double quote found)",
            ),
        )
        for path, text, error in cases:
            with self.subTest(path=path):
                original = (root / path).read_text(encoding="utf-8")
                (root / path).write_text(text, encoding="utf-8")
                run = subprocess.run(command, capture_output=True, text=True, check=False)
                (root / path).write_text(original, encoding="utf-8")
                self.assertEqual((run.returncode, run.stderr), (2, ""))
                self.assertEqual(
                    run.stdout.splitlines(),
                    [
                        f"INPUT ERROR: {path}:{error}",
                        'catalogue lint: {"addons": 0, "composed_only": 0, "i18n_extra_keys": 0, "pot_keys": 0}, 0 findings',
                    ],
                )

    def test_cli_on_review_r4_cases(self):
        """The command line on the reviewer's r4 mutations: exit 0 alone, or the input error alone and exit 2."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(REPO / "billing", root / "billing")
        (root / ".gitlab").mkdir()
        (root / CONFIG).write_text(config(lambda data: data.update(i18n_extra=[], composed_only=[])), encoding="utf-8")
        (root / lint.FIELD_KINDS).write_text(read(lint.FIELD_KINDS), encoding="utf-8")
        command = [sys.executable, lint.__file__, "catalogues", "--root", str(root)]
        for name, mutated, error in review_r4_cases():
            with self.subTest(name=name):
                for path, text in mutated.items():
                    (root / path).write_text(text, encoding="utf-8")
                run = subprocess.run(command, capture_output=True, text=True, check=False)
                for path in mutated:
                    shutil.copyfile(REPO / path, root / path)
                self.assertEqual(run.stderr, "")
                lines = run.stdout.splitlines()
                if error is None:
                    self.assertEqual((run.returncode, len(lines)), (0, 1))
                    self.assertTrue(lines[0].endswith(", 0 findings"), lines)
                    continue
                line = entry_line(mutated[BILLING[0]], "Display Name")
                self.assertEqual(run.returncode, 2)
                self.assertTrue(lines[0].startswith(f"INPUT ERROR: {BILLING[0]}:{line}: {error}"), lines)
                self.assertEqual(
                    lines[1:],
                    [
                        'catalogue lint: {"addons": 0, "composed_only": 0, "i18n_extra_keys": 0, "pot_keys": 0}, 0 findings'
                    ],
                )

    def read_entries(self, text):
        """The entries the lint reads from a synthetic catalogue; an input error fails the test."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        try:
            return lint.parse_po(lint.Source(root, {"probe/i18n/es.po": text}), "probe/i18n/es.po")
        except lint.InputError as error:
            self.fail(f"input error: {error}")

    def test_valid_multiline_and_obsolete_entries(self):
        path = "billing/i18n/es.po"
        obsolete = '\n#~ msgctxt "Old"\n#~ msgid "Retired term"\n#~ msgstr "Término retirado"\n'
        self.assertIn('msgid ""\n"', read(path))
        self.assert_findings({path: read(path) + obsolete})
        self.assert_findings({path: "\ufeff" + read(path)})  # polib drops a byte order mark
        escaped = r"""#. module: probe
#: code:addons/probe/models/probe.py:0
msgid ""
"Say \"hi\"\n"
"C:\\temp \\n"
msgstr "x"
"""
        self.assertEqual(list(self.read_entries(escaped)), [("", 'Say "hi"\nC:\\temp \\n')])

    def test_escapes_are_decoded_as_polib_reads_them(self):
        """Every escape polib decodes (and the ones it keeps as written) gives the key Odoo's reader gives."""
        bs = "\\"
        for escape in ("\\", '"', "n", "t", "r", "v", "b", "f", "a", "0", "x41", "u00e9", "q"):
            with self.subTest(escape=escape):
                raw = f"left{bs}{escape}right"
                text = f'#. module: probe\n#: code:addons/probe/models/probe.py:0\nmsgid "{raw}"\nmsgstr "x"\n'
                self.assertEqual(list(self.read_entries(text)), [("", lint.polib.unescape(raw))])
                self.assertEqual([entry.msgid for entry in lint.polib.pofile(text)], [lint.polib.unescape(raw)])
        self.assertEqual(lint.polib.unescape(f"a{bs}vb{bs}bc{bs}fd"), "a\vb\bc\fd")
        self.assertEqual(lint.polib.unescape(f"a{bs}qb"), f"a{bs}qb")

    def test_keyword_separated_by_whitespace(self):
        """gettext and polib accept any whitespace between the keyword and its string."""
        lines = read("billing/i18n/es.po").split("\n")
        index = lines.index('msgid "Display Name"')
        self.assertEqual(lines[index : index + 2], ['msgid "Display Name"', 'msgstr "Nombre mostrado"'])
        for separator in ("   ", "\t", " \t "):
            with self.subTest(separator=separator):
                spaced = [
                    f"msgid{separator}{lines[index][6:]}",
                    f"msgstr{separator}{lines[index + 1][7:]}",
                ]
                self.assert_findings({"billing/i18n/es.po": "\n".join([*lines[:index], *spaced, *lines[index + 2 :]])})

    def test_control_escapes_against_literal_backslashes(self):
        r"""``\v``, ``\b`` and ``\f`` are control characters for polib: two keys differ from ``\\v``, ``\\b``, ``\\f``."""
        paths = [f"billing/i18n/{name}" for name in ("billing.pot", "es.po", "fr.po")]
        bs = "\\"

        def keyed(path, msgid):
            text = read(path)
            self.assertEqual(text.count('\nmsgid "Display Name"\n'), 1)
            return text.replace('\nmsgid "Display Name"\n', f'\nmsgid "{msgid}"\n')

        es = paths[1]
        for escape, control in (("v", "\v"), ("b", "\b"), ("f", "\f")):
            literal, escaped = f"Display{bs}{bs}{escape}Name", f"Display{bs}{escape}Name"
            with self.subTest(escape=escape, case="aligned literal"):
                self.assert_findings({path: keyed(path, literal) for path in paths})
            with self.subTest(escape=escape, case="aligned control"):
                self.assert_findings({path: keyed(path, escaped) for path in paths})
            with self.subTest(escape=escape, case="Spanish control, others literal"):
                overrides = {path: keyed(path, literal) for path in paths}
                overrides[es] = keyed(es, escaped)
                pot_key, es_key = f"Display{bs}{escape}Name", f"Display{control}Name"
                self.assert_findings(
                    overrides,
                    ("KEY-MISSING", es, f"{pot_key!r} of the .pot is missing"),
                    ("KEY-EXTRA", es, f"{es_key!r} is not a key of the .pot nor a composed_only exception"),
                )

    def test_polib_is_required(self):
        """Without polib nothing is read as Odoo reads it: an input error, not a traceback nor a pass."""
        with mock.patch.object(lint, "polib", None):
            try:
                result = self.run_lint({})
            except AttributeError as error:  # polib used as None: the traceback is the defect under test
                self.fail(f"traceback instead of an input error: {error!r}")
        self.assertEqual(result[:2], (2, []))
        self.assertIn("polib, the reader Odoo loads catalogues with, is not installed", result[3])

    def test_entry_without_a_loadable_occurrence(self):
        """Odoo's reader drops a translation without occurrences, also beside a .pot entry without any."""
        billing_paths = [f"billing/i18n/{name}" for name in ("billing.pot", "es.po", "fr.po")]
        deprecated = "#: selection:payment.provider,code"
        es = billing_paths[1]
        line_es = entry_line(read(es), "Display Name")
        cases = (
            (
                "removed",
                "Display Name",
                billing_paths,
                lambda lines: [ln for ln in lines if not ln.startswith("#:")],
                es,
                "",
            ),
            (
                "deprecated",
                "Display Name",
                billing_paths,
                lambda lines: [deprecated if ln[:2] == "#:" else ln for ln in lines],
                es,
                "",
            ),
            (
                "only in the .pot",
                "Display Name",
                billing_paths[:1],
                lambda lines: [ln for ln in lines if not ln.startswith("#:")],
                billing_paths[0],
                f", so Odoo drops its translation at {es}:{line_es}",
            ),
            (
                "composed_only",
                COMPOSED,
                ["club/i18n/es.po"],
                lambda lines: [ln for ln in lines if ln[:2] != "#:"],
                None,
                "",
            ),
        )
        for case, msgid, paths, change, where, tail in cases:
            with self.subTest(case=case):
                overrides = {path: edit_entry(read(path), msgid, change) for path in paths}
                where = where or paths[0]
                line = entry_line(overrides.get(where) or read(where), msgid)
                self.assert_input_error(
                    overrides,
                    f"{where}:{line}: active entry {msgid!r} has no model:, model_terms: or code: occurrence to load{tail}",
                )

    def test_catalogues_without_entries(self):
        """Empty catalogues agree on every key; the lint reports the empty set instead of that agreement."""

        def header(path):
            return read(path).split("\n\n", 1)[0] + "\n"

        names = ("billing.pot", "es.po", "fr.po")
        emptied = {f"billing/i18n/{name}": header(f"billing/i18n/{name}") for name in names}
        emptied["billing/i18n/identity_terms.json"] = "[]"
        pot = "billing/i18n/billing.pot"
        self.assert_findings(emptied, ("CAT-EMPTY", pot, "the .pot has no active entry to compare the .po with"))
        extra = "core/i18n_extra/fr.po"
        self.assert_findings(
            {extra: header(extra)}, ("CAT-EMPTY", extra, "the declared i18n_extra catalogue has no active entry")
        )

    def test_undeclared_i18n_extra(self):
        path = "club/i18n_extra/es.po"
        self.assert_findings(
            {path: read("core/i18n_extra/es.po")},
            ("EXTRA-UNDECLARED", "club/i18n_extra", "i18n_extra of an addon not declared in the configuration"),
        )

    def test_malformed_inputs_are_input_errors(self):
        cases = (
            ({CONFIG: config(lambda data: data["composed_only"].insert(0, None))}, "composed_only entry None"),
            ({CONFIG: "{not json"}, "invalid JSON"),
            (
                {CONFIG: config(lambda data: data["composed_only"][0].update(occurrences=COMPOSED_REF))},
                "'occurrences' must be a non-empty list",
            ),
            (
                {CONFIG: config(lambda data: data["composed_only"][0].update(occurrences=[]))},
                "'occurrences' must be a non-empty list",
            ),
            ({CONFIG: config(lambda data: data["composed_only"][0].pop("why"))}, "needs exactly"),
            ({"billing/i18n/identity_terms.json": "{}"}, "expected a list"),
            (
                {"billing/i18n/es.po": read("billing/i18n/es.po") + "\nbogus line\n"},
                "polib, Odoo's reader, rejects it (Syntax error in po file",
            ),
            ({"billing/__manifest__.py": "{'name': "}, "not a Python literal"),
        )
        for overrides, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_input_error(overrides, fragment)


class TestDependencyLanguages(unittest.TestCase):
    """``main -> first -> second -> third``; ``first`` and ``second`` lack French."""

    def setUp(self):
        super().setUp()
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base)
        self.root, self.deps = base / "proj", base / "deps"
        self.config = {
            "main_app": {"repo": "proj", "module": "main"},
            "first_party_repos": ["dep-a"],
            "external_modules": ["base"],
        }
        self.put(self.root / "variables.sh", 'export VERSION="20.0"\nexport MAIN_APP="main"\n')
        self.addCleanup(os.environ.pop, "CI_PROJECT_NAME", None)
        os.environ.pop("CI_PROJECT_NAME", None)
        self.put(
            self.root / "oca_dependencies.txt",
            "dep-a https://git.vauxoo.com/vauxoo/dep-a.git 20.0\noca-x https://github.com/OCA/x.git 20.0\n",
        )
        self.module(self.root, "main", ["first", "base"], ["es_CR", "fr"])
        self.module(self.deps / "dep-a", "first", ["second"], ["es"])
        self.module(self.deps / "dep-a", "second", ["third"], ["es"])
        self.module(self.deps / "dep-a", "third", [], ["es", "fr"])

    @staticmethod
    def put(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def module(self, repo, name, depends, langs):
        self.put(repo / name / "__manifest__.py", repr({"name": name, "depends": depends}))
        for lang in langs:
            self.put(repo / name / "i18n" / f"{lang}.po", "")

    def run_gate(self, scope):
        self.put(self.root / lint.DEPENDENCY_CONFIG, json.dumps(self.config))
        return lint.dependency_languages(self.root, self.deps, scope)

    def test_direct_stops_at_the_children_of_main_app(self):
        code, lines = self.run_gate("direct")
        self.assertEqual(code, 1)
        self.assertIn("first-party modules in scope=2;", lines[0])
        self.assertEqual(lines[1:], ["OFFENDER first [dep-a] lacks fr; path: main -> first", "offenders: 1"])

    def test_transitive_follows_the_whole_chain(self):
        code, lines = self.run_gate("transitive")
        self.assertEqual(code, 1)
        self.assertIn("requires es_CR,fr;", lines[0])
        self.assertEqual(
            lines[1:],
            [
                "OFFENDER first [dep-a] lacks fr; path: main -> first",
                "OFFENDER second [dep-a] lacks fr; path: main -> first -> second",
                "offenders: 2",
            ],
        )

    def test_clean_chain(self):
        for name in ("first", "second"):
            self.put(self.deps / "dep-a" / name / "i18n" / "fr.po", "")
        self.assertEqual(self.run_gate("transitive")[0], 0)

    def test_main_app_without_languages(self):
        """With no language to require every dependency would pass; the report says it cannot vouch."""
        for po in (self.root / "main" / "i18n").glob("*.po"):
            po.unlink()
        self.assert_input_error("MAIN_APP main has no .po catalogue, so there is no language to require")

    def assert_input_error(self, fragment):
        code, lines = self.run_gate("transitive")
        self.assertEqual(code, 2)
        self.assertEqual(len(lines), 1)
        self.assertIn(fragment, lines[0])

    def test_unresolved_dependency(self):
        self.module(self.deps / "dep-a", "third", ["mystery"], ["es", "fr"])
        self.assert_input_error("mystery (required by third)")

    def test_first_party_repo_left_out(self):
        """Dropping a declared Vauxoo repository must not turn its modules into exemptions."""
        self.config.update(first_party_repos=[])
        self.assert_input_error("differ from the vauxoo repositories")

    def test_malformed_config(self):
        self.config.update(first_party_repos=None)
        self.assert_input_error("must be a list")

    def test_main_app_pinned_to_its_module(self):
        self.config["main_app"].update(module="other")
        self.assert_input_error("pins 'other'")

    def test_repository_name_agrees_with_ci_project_name(self):
        """The configured repository name needs no template answers file; CI_PROJECT_NAME must agree when set."""
        self.assertFalse((self.root / ".copier-answers.yml").exists())
        with mock.patch.dict(os.environ, {"CI_PROJECT_NAME": "proj"}):
            self.assertEqual(self.run_gate("direct")[0], 1)
        with mock.patch.dict(os.environ, {"CI_PROJECT_NAME": "not-the-repository"}):
            self.assert_input_error(
                "the repository is 'not-the-repository' (CI_PROJECT_NAME) but .gitlab/i18n_dependency_languages.json pins 'proj'"
            )

    def test_main_app_declared_twice(self):
        """Sourcing variables.sh keeps the last assignment; any second mention is ambiguous."""
        variables = self.root / "variables.sh"
        self.put(variables, variables.read_text(encoding="utf-8") + 'export MAIN_APP="other"\n')
        self.assert_input_error('expected one line export MAIN_APP="<module>", found 2')

    def test_main_app_defined_twice(self):
        self.module(self.deps / "dep-a", "main", [], ["es"])
        self.assert_input_error("module main is defined in")

    def test_external_module_is_first_party(self):
        self.config.update(external_modules=["base", "second"])
        self.assert_input_error("are first-party")

    def test_missing_checkout(self):
        (self.deps / "dep-a").rename(self.deps / "elsewhere")
        self.assert_input_error("is not checked out")

    def test_unreadable_checkout_path(self):
        """A failed checkout stat is an input error, not absence or a traceback."""
        if sys.platform == "win32":
            # An overlong --deps-dir need not reach checkout stat on Windows.
            # Keep the path valid and inject access denial only at the checkout.
            self.deps = self.deps.resolve()
            checkout = self.deps / "dep-a"
            stat_path = Path.stat

            def deny_checkout(path, **kwargs):
                if path == checkout:
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return stat_path(path, **kwargs)

            stat_context = mock.patch.object(Path, "stat", deny_checkout)
        else:
            self.deps /= "x" * 300
            stat_context = contextlib.nullcontext()

        with stat_context:
            self.assert_input_error("first-party repository dep-a: unreadable checkout path")
            args = ["dependencies", "--root", str(self.root), "--deps-dir", str(self.deps), "--scope", "direct"]
            if sys.platform == "win32":
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = lint.main(args)
                stdout, stderr = out.getvalue(), err.getvalue()
            else:
                run = subprocess.run(
                    [sys.executable, lint.__file__, *args], capture_output=True, text=True, check=False
                )
                code, stdout, stderr = run.returncode, run.stdout, run.stderr

        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(len(stdout.splitlines()), 1)
        self.assertIn("INPUT ERROR: first-party repository dep-a: unreadable checkout path", stdout)

    def test_malformed_manifest(self):
        self.put(self.deps / "dep-a" / "first" / "__manifest__.py", "{'depends': 'second'}")
        self.assert_input_error("'depends' must be a list")


if __name__ == "__main__":
    unittest.main()
