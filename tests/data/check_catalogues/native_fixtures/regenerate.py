"""Record what Odoo's own readers do with each fixture of this directory, in native_outcomes.json.

Each ``<case>.json`` describes one variation of a small catalogue set of an addon ``probe``: the
catalogues it changes (one string per line; the others are those of ``clean.json``; a name without
a directory is in ``i18n/``), the case it is to be compared with (``reference``) and the lint result
it expects. The fixtures are JSON, not ``.po`` files, because the precommit hooks rewrite or reject
malformed ``.po`` files, tabs and trailing spaces wherever they are.

The outcome is recorded by ``native_oracle.Oracle``: the readers and consumers of Odoo 20 run
unmodified from ``odoo/tools/translate.py`` and ``odoo/modules/module.py`` at the commit below
(sha256 checked), with polib 1.2.0, without a database or server, and the field kinds record. For
each configured language and each language a ``.po`` of the case is named after it records
the module load (``TranslationImporter`` over the files of ``get_po_paths``, ``CodeTranslations``
for Python and JavaScript, ``Manifest.get_translations``) and each ``.po`` read on its own, beside
its sibling ``.pot`` if any (``in_place``) and alone (``standalone``): per consumer, the exception it raises
or the errors it logs and the value it keeps for each destination, after its own overwrites in
the order it reads the rows. Regenerate it in the precommit image after changing a fixture::

    for f in odoo/tools/translate.py odoo/modules/module.py; do
        git -C <odoo checkout> show 76809808d9536551bbe2988701b35a58ffe51729:$f > /tmp/$(basename $f)
    done
    python3 tests/data/check_catalogues/native_fixtures/regenerate.py /tmp/translate.py /tmp/module.py

``test_native_fixtures.py`` compares the lint with this record; ``differential.py`` compares it on
generated mutations of the repository catalogues.
"""

import hashlib
import json
import sys
from pathlib import Path

import native_oracle

HERE = Path(__file__).resolve().parent
OUTCOMES = HERE / "native_outcomes.json"
ADDON = "probe"
LANGUAGES = ("es", "fr")
UNKNOWN = "unknown kind"


def cases():
    """{name: case} of every fixture, ``files`` completed with the clean catalogues."""
    clean = json.loads((HERE / "clean.json").read_text(encoding="utf-8"))["files"]
    result = {}
    for path in sorted(HERE.glob("*.json")):
        if path == OUTCOMES:
            continue
        case = json.loads(path.read_text(encoding="utf-8"))
        case["files"] = {**clean, **case["files"]}
        result[path.stem] = case
    return result


def text(lines):
    return "\n".join(lines) + "\n"


def addon_path(name):
    """The path of a fixture catalogue in the addon: ``i18n/`` unless the name has a directory."""
    return name if "/" in name else f"i18n/{name}"


def kinds_digest():
    """The sha256 of the field kinds record the oracle reads, to notice a record changed after the outcomes."""
    return hashlib.sha256(native_oracle.KINDS.read_bytes()).hexdigest()


def digest(files, depends=("base",)):
    """The sha256 of the catalogues (and the dependencies) of a case, to notice a fixture changed after its outcome."""
    data = files if list(depends) == ["base"] else {"files": files, "depends": list(depends)}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def languages(names, configured=LANGUAGES):
    """The languages whose module load is recorded: the configured ones, then each a ``.po`` is named after."""
    found = {Path(name).stem for name in names if name.endswith(".po")}
    return [*configured, *sorted(found - set(configured))]


def kinds(depends):
    """The field kinds Odoo gives the addon of a case, which depends on ``depends`` (``base`` by default)."""
    return native_oracle.field_kinds(loaded=native_oracle.loaded_addons(ADDON, depends))


def native(oracle, files, depends=("base",)):
    files = {addon_path(name): text(lines) for name, lines in files.items()}
    return oracle.run(files, ADDON, languages(files), kinds(depends))


def values(outcome):
    """The value each consumer keeps per destination in each reading, or None where Odoo fails (UNKNOWN where the
    field kinds record holds no kind of a field the case names, with its dependencies)."""
    if UNKNOWN in outcome:
        return UNKNOWN
    if native_oracle.fails(outcome):
        return None
    return {
        "module": {
            lang: {name: c["value"] for name, c in consumers.items()} for lang, consumers in outcome["module"].items()
        },
        "files": {
            path: {mode: {name: c["value"] for name, c in consumers.items()} for mode, consumers in modes.items()}
            for path, modes in outcome["files"].items()
        },
    }


def main(translate_py, module_py):
    oracle = native_oracle.Oracle(translate_py, module_py)
    outcomes = {
        "reader": {
            "odoo": native_oracle.ODOO_COMMIT,
            "translate_py_sha256": native_oracle.TRANSLATE_SHA256,
            "module_py_sha256": native_oracle.MODULE_SHA256,
            "polib": native_oracle.POLIB_VERSION,
            "field_kinds_sha256": kinds_digest(),
            "python": sys.version.split()[0],
        },
        "cases": {},
    }
    for name, case in cases().items():
        depends = case.get("depends", ["base"])
        try:
            outcome = native(oracle, case["files"], depends)
        except native_oracle.UnknownField as error:
            outcome = {UNKNOWN: str(error)}  # the record holds no kind of this composition
        outcomes["cases"][name] = {"sha256": digest(case["files"], depends), **outcome}
    OUTCOMES.write_text(dump(outcomes), encoding="utf-8")
    sys.stdout.write(f"{OUTCOMES.name}: {len(outcomes['cases'])} cases\n")


def dump(outcomes):
    """The outcomes as JSON with one line per case, reading and consumer, so a regeneration diffs by line."""

    def compact(value):
        return json.dumps(value, ensure_ascii=False)

    def reading(indent, consumers):
        return (
            "{\n" + ",\n".join(f"{indent} {compact(n)}: {compact(c)}" for n, c in consumers.items()) + f"\n{indent}}}"
        )

    blocks = []
    for name, record in outcomes["cases"].items():
        if UNKNOWN in record:
            blocks.append(
                f'  {compact(name)}: {{\n   "sha256": {compact(record["sha256"])},\n   "{UNKNOWN}": '
                f"{compact(record[UNKNOWN])}\n  }}"
            )
            continue
        module = ",\n".join(f"    {compact(lang)}: {reading('    ', c)}" for lang, c in record["module"].items())
        files = ",\n".join(
            f"    {compact(path)}: {{\n"
            + ",\n".join(f"     {compact(mode)}: {reading('     ', c)}" for mode, c in modes.items())
            + "\n    }"
            for path, modes in record["files"].items()
        )
        blocks.append(
            f'  {compact(name)}: {{\n   "sha256": {compact(record["sha256"])},\n'
            f'   "module": {{\n{module}\n   }},\n   "files": {{\n{files}\n   }}\n  }}'
        )
    return f'{{\n "reader": {compact(outcomes["reader"])},\n "cases": {{\n' + ",\n".join(blocks) + "\n }\n}\n"


if __name__ == "__main__":
    main(*sys.argv[1:])
