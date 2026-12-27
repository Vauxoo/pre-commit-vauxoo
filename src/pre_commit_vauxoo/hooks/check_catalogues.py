#!/usr/bin/env python3
"""Static checks of the translation catalogues and of the languages of the MAIN_APP dependencies.

Neither check needs Odoo or a database; both read the sources only. The project opts in with its
configuration files under ``.gitlab``: ``i18n_lint.json``, ``i18n_field_kinds.json`` and
``i18n_dependency_languages.json``.

``catalogues`` (layer A, blocking):

- Which catalogues must exist is derived from the sources, not from the catalogues already in the
  tree: every installable addon with translatable terms keeps ``i18n/<addon>.pot`` and one
  ``i18n/<lang>.po`` for each configured language. Its terms are the module metadata Odoo
  translates (``name``, ``summary`` and ``description`` of the manifest, the README when the
  description is empty), a data or demo XML file, a field or a ``_()``/``_lt()`` call in its
  Python, or an OWL template or ``_t()`` in its static files. The languages come from the project
  configuration; there is no default language. The addons that load core terms from
  ``i18n_extra`` are declared in the configuration and keep one file per configured language
  there.
- Each catalogue is read by polib, the parser of Odoo's loader, called as the loader calls it; the
  module metadata is also read from the raw bytes, as Odoo's own metadata reader does.
- The catalogues must give Odoo 20 the result their entries say (native equivalence): the lint
  replays polib's merge of each ``.po`` with the ``<addon>.pot`` beside it (in ``i18n`` and in
  ``i18n_extra``, as ``PoFileReader`` does), the rows ``PoFileReader`` yields, and their consumers
  in their overwrite order (``TranslationImporter`` per record field and term, ``CodeTranslations``
  per Python or JavaScript source, ``Manifest.get_translations`` per module metadata field), for
  each ``.po`` of ``i18n`` and ``i18n_extra`` imported alone and for the module load of each
  configured language and each language a ``.po`` is named after, with the files of its base
  languages in ``get_po_paths`` order (``es`` loads ``es`` then ``es_419``; ``es_CR`` loads ``es``,
  ``es_419``, ``es_CR``), required or not. A field keeps the kind Odoo's registry gives it, read
  from the field kinds record (``.gitlab/i18n_field_kinds.json``, which the project generates from
  the registry of a database where Odoo installed the modules), never from an occurrence: the chain
  of the modules that define it, up to the last one the addon depends on (Odoo loads an addon's
  terms with the addons loaded so far). A field the
  record lacks, or whose chain has a module outside the dependencies before the last module of
  them (``history_gap``), whatever its kind or type, is an input error at its first occurrence,
  active or obsolete, however unanimous the occurrences. So is a stored related field whose
  related path a module outside the dependencies defines (the record's ``targets``): the registry
  set its kinds up with that module loaded, so the record does not hold the history of this
  composition. Those two are declared conservative rejections that name the module, not claims
  about what Odoo drops. Declared limit: the record and these rules see only modules
  that define a field in the chain or the related path. A module outside the addon's dependency
  closure that changes a model structure through ``_inherit`` (a mixin) or ``_inherits``
  (delegation) is not seen: the lint does not reject it, and neither the lint nor the current Odoo
  jobs guarantee that case. Whether the record is still
  the registry's is not decided here:
  the project's registry freshness check reads it again from the registry of its database and
  fails when it differs; that check compares the registry with the record and
  does not cover the structural case either; without Odoo, ``field_kinds_warnings`` only warns
  (a repository file the record was read from changed, a repository class defines a field the
  record holds or a translated field it lacks), and never gives a kind.
  What polib rejects or the reader fails on (no first ``#. module:`` comment, a ``code:``
  occurrence without line number, an unknown occurrence) is an input error, and so is a reading
  that differs from the entries: an obsolete entry of a live key in the merge, a ``.pot`` beside
  ``i18n_extra`` that drops or changes its entries, a translated entry the reader loads nothing
  from or whose occurrence does not match the kind of its field, a destination two entries give
  different values (Odoo keeps the one it reads last), a field whose kind the record does not
  establish. Each input error has a class and a locus (``InputError.as_cause``). What this lint and
  Odoo's own code do on each case is pinned in the fixtures of
  ``tests/data/check_catalogues/native_fixtures``, whose
  ``differential.py`` compares both on mutations of the repository catalogues. A ``.pot`` or
  declared ``i18n_extra`` catalogue without active entries is a finding.
- Each ``.po`` holds exactly the active keys ``(msgctxt, msgid)`` of the ``.pot``, with a non-empty,
  non-fuzzy ``msgstr``; an empty one only for a key listed in ``i18n/identity_terms.json``, and
  then it must be empty.
- A ``.po`` key absent from the ``.pot`` is accepted only when the configuration tracks it as
  ``composed_only`` (a term that only the production composition exports), and that
  exception is validated exactly: non-empty ``origin`` and ``why``, a repository addon and a
  catalogue language, unique, still a live ``.po`` key absent from the ``.pot``, translated, and
  with exactly the occurrences of the ``.po`` entry.
- Odoo loads code terms by their ``#. odoo-python`` / ``#. odoo-javascript`` comment and record
  terms by their ``model:``/``model_terms:`` reference, so the ``.pot`` and both ``.po`` must carry
  the comment each ``code:`` reference implies, and each ``.po`` the ``code:``, ``model:`` and
  ``model_terms:`` occurrences of the ``.pot``. The ordinary import merges the sibling
  ``.pot`` and would repair a ``.po``-only drift; a reader without that ``.pot`` (``i18n_extra``,
  the module metadata) would not.

``dependencies`` (diagnostic only, never blocking until the owner rolls it out): the languages of
the ``.po`` files of ``MAIN_APP`` (``variables.sh``) are required of each first-party module it
depends on; ``es`` also satisfies ``es_CR``. ``--scope direct`` checks only the dependencies of
``MAIN_APP`` itself, ``--scope transitive`` the whole first-party chain. ``variables.sh`` declares
``MAIN_APP`` exactly once, ``MAIN_APP`` ships at least one ``.po`` and the repository name of the
configuration agrees with ``CI_PROJECT_NAME`` when the CI sets it. The first-party repositories are
the Vauxoo ones of ``oca_dependencies.txt``, checked out side by side in ``--deps-dir``.

Exit codes: 0 clean, 1 findings, 2 input error (missing or malformed file, unresolved dependency).
An input error is never reported as a finding nor treated as a pass.
"""

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections import deque
from pathlib import Path, PurePosixPath
from typing import NamedTuple

try:
    import polib  # Odoo's own .po reader; the precommit image ships it
except ImportError:  # reported as an input error by parse_po, never as a pass
    polib = None

REPO = Path.cwd()
CATALOGUE_CONFIG = ".gitlab/i18n_lint.json"
FIELD_KINDS = ".gitlab/i18n_field_kinds.json"
DEPENDENCY_CONFIG = ".gitlab/i18n_dependency_languages.json"
REQUIRED_LANGUAGES = ()
MARKERS = ("odoo-python", "odoo-javascript")
# What Odoo 20's PoFileReader.__iter__ matches (re.match) on an active entry (odoo/tools/translate.py
# at 76809808): the module comment, without which it fails, and the occurrences it loads or skips.
MODULE_COMMENT = re.compile(r"(module[s]?): (\w+)")
RECORD_OCCURRENCE = re.compile(r"(model|model_terms):([\w.]+),([\w]+):(\w+)\.([^ ]+)")
CODE_OCCURRENCE = re.compile(r"(code):([\w/.]+)")
DEPRECATED_OCCURRENCES = (
    re.compile(r"(selection):([\w.]+),([\w]+)"),
    re.compile(r"(sql_constraint|constraint):([\w.]+)"),
)
POLIB_ERROR = re.compile(r"\(line (\d+)\)(?:: (.+))?")
# CodeTranslations keeps a code row for Python with the first comment, for the web client with the second.
CODE_CONSUMERS = (("python", "odoo-python"), ("web", "odoo-javascript"))
CONSUMERS = ("importer", "python", "web")
# The module metadata Manifest.get_translations reads from the catalogues (odoo/modules/module.py:236-283).
MANIFEST_FIELDS = ("description", "shortdesc", "summary")
CHARSET = re.compile(rb"Content-Type:[^\n]+charset=([\w_\-:\.]+)")
EXCEPTION_KEYS = {"module", "lang", "msgctxt", "msgid", "occurrences", "origin", "why"}
IDENTITY_KEYS = {"lang", "msgctxt", "msgid"}
MANIFEST_TERMS = ("name", "summary", "description")
READMES = ("README.rst", "README.md", "README.txt", "README")
# A field declaration, ``_()``/``_lt()`` or ``env._()``. A regular expression, not ``ast``: the
# repository code may use syntax newer than the Python that runs this lint.
PYTHON_TERMS = re.compile(r"\bfields\.[A-Z]\w*\(|(?<![\w.])_(?:lt)?[\s\\]*\(|\._[\s\\]*\(")
SKIPPED_SOURCE_DIRS = {"tests", "migrations", "upgrades"}


class InputError(Exception):
    """A missing or malformed input: the check cannot vouch for anything.

    ``cause`` is its class: ``READER`` (polib or Odoo's reader rejects the catalogue, or fails or logs
    an error on it), ``NO-OCCURRENCE`` (a translation Odoo drops for want of an occurrence it loads),
    ``FIELD-KIND`` (a translation Odoo drops because the field is not translated the way its
    occurrence says, or a field whose kind the lint cannot establish), ``AMBIGUOUS`` (two entries
    give one destination different values: the result depends on the order of the rows),
    ``NATIVE-DIFF`` (Odoo's reading of a catalogue differs from its entries) and ``INPUT`` (any other
    missing or malformed input).

    The finding is also structured (``as_cause``, from its ``locus``), so a comparison never reads the
    message: ``where`` is its locus (``path:line``) and ``also`` the other loci it names; ``destination`` what Odoo
    writes (``model,field:xmlid`` of a record, ``code:<source term>`` of a Python or JavaScript
    term, ``manifest:<field>`` of the module metadata), where there is one; ``key`` the
    ``(msgctxt, msgid)`` of the entry, where there is one.
    """

    def __init__(self, message, cause="INPUT", where=None):
        super().__init__(message, cause, where)
        self.cause = cause
        where = where or locus()
        self.where, self.also, self.destination, self.key = (
            where[name] for name in ("where", "also", "destination", "key")
        )

    def __str__(self):
        return self.args[0]

    def as_cause(self):
        """{code, file, line, files, destination, key} of the input error."""
        path, line = _locus(self.where)
        files = {_locus(where)[0] for where in (self.where, *self.also) if where}
        return {
            "code": self.cause,
            "file": path,
            "line": line,
            "files": sorted(files),
            "destination": self.destination,
            "key": list(self.key) if self.key is not None else None,
        }


def locus(where=None, also=(), destination=None, key=None):
    """The structured locus of an input error (``InputError.as_cause``)."""
    return {"where": where, "also": tuple(also), "destination": destination, "key": key}


def _locus(where):
    """(path, line or None) of a ``path:line`` or ``path`` locus."""
    if not where:
        return None, None
    path, _colon, line = where.rpartition(":")
    return (path, int(line)) if path and line.isdigit() else (where, None)


def destination_name(consumer, destination):
    """The structured name of a consumer's destination (``InputError.destination``)."""
    if consumer == "manifest":
        return f"manifest:{destination}"
    if isinstance(destination, str):
        return f"code:{destination}"
    kind, model, field, xmlid, src = destination
    return record_destination(kind, model, field, xmlid, src)


def record_destination(kind, model, field, xmlid, src):
    """``model,field:xmlid`` of a record field, with ``|<source term>`` for a term (``model_terms``).

    The importer keeps a ``model_terms`` row per term of the record field, by its ``src``
    (``TranslationImporter._load``), so two terms of one XMLID are two destinations.
    """
    return f"{model},{field}:{xmlid}" + (f"|{src}" if kind == "model_terms" else "")


class Finding(NamedTuple):
    """A policy finding; ``key`` and ``line`` name the entry it is about, where there is one.

    ``key`` is the (msgctxt, msgid) of the entry, ``line`` the line polib gives the entry in ``path``
    (None where the entry is not in that file, as for a missing key).
    """

    code: str
    path: str
    detail: str
    key: tuple | None = None
    line: int | None = None


class Source:
    """The repository tree, with in-memory overrides (path -> text, or None for a deleted file)."""

    def __init__(self, root, overrides=None):
        self.root = Path(root)
        self.overrides = dict(overrides or {})
        files = set()
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [name for name in dirnames if not name.startswith(".") and name != "__pycache__"]
            relative = Path(dirpath).relative_to(self.root)
            files.update((relative / name).as_posix() for name in filenames)
        for path, text in self.overrides.items():
            if text is None:
                files.discard(path)
            else:
                files.add(path)
        self.files = frozenset(files)

    def exists(self, path):
        if path in self.overrides:
            return self.overrides[path] is not None
        return path in self.files or (self.root / path).is_file()

    def text(self, path):
        if path in self.overrides:
            if self.overrides[path] is None:
                raise InputError(f"{path}: missing file")
            return self.overrides[path]
        try:
            return (self.root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise InputError(f"{path}: unreadable ({type(error).__name__})") from error

    def data(self, path):
        """The bytes of a file, as Odoo's module metadata reader opens it."""
        if path in self.overrides:
            return self.text(path).encode("utf-8")
        try:
            return (self.root / path).read_bytes()
        except OSError as error:
            raise InputError(f"{path}: unreadable ({type(error).__name__})") from error

    def json(self, path):
        try:
            return json.loads(self.text(path))
        except ValueError as error:
            raise InputError(f"{path}: invalid JSON ({error})") from error

    def literal(self, path):
        try:
            return ast.literal_eval(self.text(path))
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError) as error:
            raise InputError(f"{path}: not a Python literal ({type(error).__name__})") from error

    def pofile(self, path):
        """A catalogue read by polib the way Odoo's loader calls it.

        The loader gives polib the decoded text of a ``.po``, and the path of the sibling ``.pot`` it
        merges, so the ``.pot`` is read in the encoding its header declares.
        """
        try:
            if not path.endswith(".pot"):
                return polib.pofile(self.text(path))
            if path not in self.overrides:
                return polib.pofile(str(self.root / path))
            with tempfile.TemporaryDirectory() as directory:
                copy = Path(directory) / Path(path).name
                copy.write_text(self.text(path), encoding="utf-8")
                return polib.pofile(str(copy))
        except (OSError, ValueError) as error:
            match = POLIB_ERROR.search(str(error))
            where = f"{path}:{match.group(1)}" if match else path
            reason = match and match.group(2) or str(error).splitlines()[0][:120]
            raise InputError(
                f"{where}: polib, Odoo's reader, rejects it ({reason})", "READER", locus(where=where)
            ) from error


class Row(NamedTuple):
    """One row of Odoo's PoFileReader: ``kind`` is model, model_terms or code."""

    kind: str
    model: str
    field: str
    xmlid: str
    occurrence: str
    src: str
    value: str
    comments: str
    where: str
    msgctxt: str = ""

    @property
    def key(self):
        return (self.msgctxt, self.src)


def entry_rows(where, item):
    """The rows Odoo's PoFileReader yields for one active polib entry; InputError where it fails or logs an error.

    ``PoFileReader.__iter__`` (``odoo/tools/translate.py:1409-1465`` at 76809808), with its matches in its
    order: the module comment first, then every occurrence polib assigned to the entry. Only the first
    ``code:`` occurrence is read (the others are skipped unread), and it fails without a line number;
    the deprecated ones are skipped; any other is logged as an error, which fails the CI jobs.
    """
    key = (item.msgctxt or "", item.msgid)
    label = _label(key)
    if not MODULE_COMMENT.match(item.comment):
        raise InputError(
            f"{where}: active entry {label} without a first '#. module:' comment, which Odoo's loader needs",
            "READER",
            locus(where=where, key=key),
        )
    comments = "\n".join(line for line in item.comment.split("\n") if not line.startswith("module:"))
    rows, code = [], False
    for occurrence, line in item.occurrences:
        record = RECORD_OCCURRENCE.match(occurrence)
        if record:
            kind, model, field, module, xmlid = record.groups()
            rows.append(
                Row(
                    kind,
                    model,
                    field,
                    f"{module}.{xmlid}",
                    occurrence,
                    item.msgid,
                    item.msgstr,
                    comments,
                    where,
                    key[0],
                )
            )
        elif CODE_OCCURRENCE.match(occurrence):
            if code:
                continue
            code = True
            try:
                int(line)
            except ValueError:
                raise InputError(
                    f"{where}: malformed occurrence {occurrence[:80]!r} of {label}, Odoo's loader fails on its line number",
                    "READER",
                    locus(where=where, key=key),
                ) from None
            rows.append(
                Row("code", "", "", "", f"{occurrence}:{line}", item.msgid, item.msgstr, comments, where, key[0])
            )
        elif not any(deprecated.match(occurrence) for deprecated in DEPRECATED_OCCURRENCES):
            raise InputError(
                f"{where}: unknown occurrence {occurrence[:80]!r} of {label}, Odoo's loader logs an error",
                "READER",
                locus(where=where, key=key),
            )
    return rows


def reader_rows(path, pofile):
    """Every row PoFileReader yields from a polib catalogue, in its order (obsolete entries skipped)."""
    return [row for item in pofile if not item.obsolete for row in entry_rows(f"{path}:{item.linenum or 1}", item)]


class Catalogue:
    """One catalogue as polib reads it: its active entries by key (``entries``) and its reader rows.

    ``entries`` is what the checks compare; ``rows`` is what Odoo's reader yields from the file alone;
    ``pofile`` is the polib object, which the merge with a sibling ``.pot`` changes in place.
    """

    def __init__(self, source, path):
        if polib is None:
            raise InputError(f"{path}: polib, the reader Odoo loads catalogues with, is not installed")
        self.path, self.source = path, source
        self.pofile = source.pofile(path)
        self.entries, self.obsolete = {}, {}
        self.rows = []
        for item in self.pofile:
            if item.obsolete:
                self.obsolete[(item.msgctxt or "", item.msgid)] = item.linenum or 1
                continue
            key = (item.msgctxt or "", item.msgid)
            where = f"{path}:{item.linenum or 1}"  # polib gives 0 to a first entry without header
            rows = entry_rows(where, item)
            # The loader yields one row per occurrence: a translation without one is dropped even beside its .pot.
            # (A .pot entry without one is checked against the .po it is merged with, in check_native.)
            if not rows and item.msgstr:
                raise InputError(
                    f"{where}: active entry {_label(key)} has no model:, model_terms: or code: occurrence to load",
                    "NO-OCCURRENCE",
                    locus(where=where, key=key),
                )
            # A key repeated in one file is read twice by Odoo's reader (and the .pot merge picks the last one):
            # check_native compares both readings, the checks below see the last entry as polib's merge does.
            self.rows.extend(rows)
            # The loader tests the markers as substrings of the comments other than module: (translate.py:2628,2634).
            comments = "\n".join(line for line in item.comment.split("\n") if not line.startswith("module:"))
            self.entries[key] = {
                "ctx": key[0],
                "id": key[1],
                "str": item.msgstr,
                "flags": set(item.flags),
                "refs": [f"{name}:{ref_line}" if ref_line else name for name, ref_line in item.occurrences],
                "loaded": {row.occurrence if row.kind != "code" else "code": row.occurrence for row in rows},
                "markers": {marker for marker in MARKERS if marker in comments},
                "rows": rows,
                "line": item.linenum or 1,
            }


def parse_po(source, path):
    """The active entries of a catalogue keyed by (msgctxt, msgid), as Odoo's loader reads them."""
    return Catalogue(source, path).entries


REGENERATE = (
    "generate the record again from the registry of a database where Odoo installed the modules, as "
    "its header says, and commit it"
)


class FieldKinds(NamedTuple):
    """The field kinds record a project generator reads from an Odoo registry.

    ``targets``: {(model, field): [(module, "model,field")]} of a stored related field, the modules
    that define a field of its related path: the registry set the chain's kinds up with all of them
    loaded, so the record holds no kind of a composition that lacks one of them.
    ``fields``: {(model, field): [(module, kind)]}, the chain of the modules whose classes define the
    field, in the registry's order, each with the kind of the field Odoo builds once that module is
    loaded: ``model`` (Odoo's importer keeps a ``model:`` row only for a stored field with
    ``translate=True``), ``model_terms`` (a ``model_terms:`` row only for one whose ``translate`` is a
    callable) or None (not a stored translated field) (``TranslationImporter._load``,
    ``odoo/tools/translate.py:2190-2206`` at 76809808). ``depends``: {module: [module]} of the modules
    the repository reaches, read where the repository holds no manifest of the module. The header
    names how it was generated and the sha256 of each repository file whose definitions it read.
    """

    fields: dict
    depends: dict
    targets: dict


def check_header(path, header):
    """The header says how the record was generated and which repository files it was read from."""
    inputs = header.get("inputs") if isinstance(header, dict) else None
    if (
        not isinstance(header, dict)
        or not isinstance(header.get("odoo"), str)
        or not isinstance(header.get("generated"), list)
        or not isinstance(inputs, dict)
        or not all(isinstance(value, str) for value in inputs.values())
    ):
        raise InputError(f"{path}: expected a header with 'generated', 'odoo' and 'inputs'", "FIELD-KIND")
    return inputs


def defined_fields(source, path):
    """{(model, field): translated} for each ``<name> = fields.<Type>(...)`` of a model class of ``path``.

    A best-effort reading of the source, for warnings only: ``translated`` is whether the call names a
    ``translate`` other than ``False``, which is not the kind Odoo gives the field.
    """
    # Two clauses, not one: the autofix writes a tuple of exceptions in the 3.14 form the
    # precommit image's Python 3.11 cannot parse.
    try:
        text = source.text(path)
    except InputError:
        return {}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        names = {}
        for item in node.body:
            if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                names[item.targets[0].id] = item.value
        models = [names.get("_name"), names.get("_inherit")]
        model = next(
            (value.value for value in models if isinstance(value, ast.Constant) and isinstance(value.value, str)),
            None,
        )
        if model is None:
            continue
        for name, value in names.items():
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and isinstance(value.func.value, ast.Name)
                and value.func.value.id == "fields"
            ):
                translate = [item.value for item in value.keywords if item.arg == "translate"]
                found[model, name] = bool(translate) and not (
                    isinstance(translate[0], ast.Constant) and translate[0].value is False
                )
    return found


def field_kinds_warnings(root=None, overrides=None, kinds=FIELD_KINDS):
    """Why the field kinds record may no longer be the registry's, read without Odoo; warnings, never a kind.

    A repository file it was read from changed or is gone (an input of an addon the tree does not
    hold is not compared), or a model class of the repository defines a field the record holds
    without having been read for it, or a translated field the record lacks. The verdict is the
    registry's: the project's registry freshness check (run where Odoo is installed).
    """
    source = Source(root if root is not None else Path.cwd(), overrides)
    try:
        record = source.json(kinds)
        inputs = check_header(kinds, record.get("header") if isinstance(record, dict) else None)
    except InputError as error:
        return [f"{kinds}: unreadable, the lint reports why ({error})"]
    held = set(record.get("fields") or {})
    warnings = []
    for name, expected in sorted(inputs.items()):
        if not any(source.exists(f"{addon.as_posix()}/__manifest__.py") for addon in PurePosixPath(name).parents):
            continue
        actual = hashlib.sha256(source.text(name).encode()).hexdigest() if source.exists(name) else None
        if actual != expected:
            warnings.append(
                f"{name}: {kinds} was read from another version of this file, so the kinds of the fields "
                f"it defines may have changed; {REGENERATE}"
            )
    addons = {
        path.split("/")[0] for path in source.files if path.count("/") == 1 and path.endswith("/__manifest__.py")
    }
    for path in sorted(source.files):
        parts = path.split("/")
        if parts[0] not in addons or not path.endswith(".py") or {"tests", "migrations", "upgrades"} & set(parts):
            continue
        for (model, name), translated in sorted(defined_fields(source, path).items()):
            key = f"{model},{name}"
            if key in held and path not in inputs:
                warnings.append(
                    f"{path}: defines {key}, which {kinds} holds without having read this file; {REGENERATE}"
                )
            elif translated and key not in held:
                warnings.append(f"{path}: defines the translated field {key}, which {kinds} lacks; {REGENERATE}")
    return warnings


def load_field_kinds(source, path):
    record = source.json(path)
    fields = record.get("fields") if isinstance(record, dict) else None
    depends = record.get("depends") if isinstance(record, dict) else None
    targets = record.get("targets") if isinstance(record, dict) else None
    if not isinstance(fields, dict) or not isinstance(depends, dict) or not isinstance(targets, dict):
        raise InputError(f"{path}: expected an object with 'fields', 'targets' and 'depends'")
    chains = {}
    for name, chain in fields.items():
        model, _comma, field = name.partition(",")
        if (
            not model
            or not field
            or not isinstance(chain, list)
            or not chain
            or not all(
                isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and item[1] in KIND_TEXT
                for item in chain
            )
        ):
            raise InputError(f"{path}: {name!r}: {chain!r} is not a chain of [addon, model, model_terms or null]")
        chains[model, field] = [tuple(item) for item in chain]
    for name, names in depends.items():
        if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
            raise InputError(f"{path}: depends of {name!r}: {names!r} is not a list of addons")
    related = {}
    for name, items in targets.items():
        if name not in fields or not all(
            isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) for part in item)
            for item in items or [None]
        ):
            raise InputError(f"{path}: targets of {name!r}: {items!r} is not a list of [addon, model,field]")
        related[tuple(name.split(",", 1))] = [tuple(item) for item in items]
    check_header(path, record.get("header"))
    return FieldKinds(chains, depends, related)


def addon_dependencies(addon, manifests, record, kinds_path):
    """``addon`` and every addon it depends on, directly or not, with ``base``: what Odoo has loaded when it
    loads the terms of ``addon`` (``odoo/modules/loading.py:230-232``), whatever else is installed."""
    seen, todo = {"base"}, [(addon, addon)]
    while todo:
        name, parent = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in manifests:
            todo.extend((item, name) for item in manifests[name].get("depends", []))
        elif name in record.depends:
            todo.extend((item, name) for item in record.depends[name])
        else:
            where = f"{parent}/__manifest__.py" if parent in manifests else f"{addon}/__manifest__.py"
            raise InputError(
                f"{where}: {parent} depends on {name}, which is not an addon of the repository nor of {kinds_path}, "
                f"so the kinds of the fields with {addon} are unknown; {REGENERATE}",
                "FIELD-KIND",
                locus(where=where),
            )
    return seen


def field_kinds(record, loaded, catalogues, addon, kinds_path):
    """The kind of each field a ``model:`` or ``model_terms:`` occurrence of ``catalogues`` names, for ``addon``.

    The kind is the definition's, never an occurrence's: the chain of the record up to the last addon
    ``loaded`` (the dependencies of ``addon``) holds. A field the record lacks, or whose kind an addon
    outside those dependencies changes (it may or may not be loaded before ``addon``), is an input
    error at its first occurrence, active or obsolete; so is a field whose history the record does not
    hold for ``loaded``: a module of its related path is not loaded (``targets``), or one that is not
    comes before a loaded module of the chain (``history_gap``), which may inherit from it, whatever its
    kind or type. Those two are declared conservative rejections naming that module. Declared limit:
    both rules see only modules that define a field in the chain or the related path; a
    module outside the dependencies that changes the model structure through ``_inherit`` (a mixin) or
    ``_inherits`` (delegation) is not seen, and neither this lint nor the current Odoo jobs guarantee
    that case.
    """
    first = {}
    for catalogue in catalogues:
        for item in catalogue.pofile:
            for occurrence, _line in item.occurrences:
                match = RECORD_OCCURRENCE.match(occurrence)
                if match:
                    kind, model, field, module, xmlid = match.groups()
                    first.setdefault(
                        (model, field),
                        (
                            f"{catalogue.path}:{item.linenum or 1}",
                            record_destination(kind, model, field, f"{module}.{xmlid}", item.msgid),
                            (item.msgctxt or "", item.msgid),
                        ),
                    )
    kinds = {}
    for (model, field), (where, destination, key) in first.items():
        structured = {"where": where, "destination": destination, "key": key}
        chain = record.fields.get((model, field))
        if chain is None:
            raise InputError(
                f"{where}: {model},{field} is not in {kinds_path}, so its kind (model: or model_terms:) is unknown: "
                f"Odoo takes it from the field's definition, never from the catalogue; {REGENERATE}",
                "FIELD-KIND",
                locus(**structured),
            )
        lacking = [(name, target) for name, target in record.targets.get((model, field), ()) if name not in loaded]
        if lacking:
            name, target = lacking[0]
            raise InputError(
                f"{where}: {model},{field} is a stored related field, and {name}, which defines {target} on its related "
                f"path, is not loaded with the dependencies of {addon}: {kinds_path} holds its kinds only with every "
                f"module of that path loaded, not the history of this composition (a conservative rejection, not what "
                f"Odoo keeps); add {name} to the dependencies of {addon}, or name another field",
                "FIELD-KIND",
                locus(**structured),
            )
        gap = history_gap(chain, loaded)
        if gap:
            raise InputError(
                f"{where}: {model},{field} is defined by {gap}, which is not loaded with the dependencies of {addon}, "
                f"before a later module of its chain that is: {kinds_path} holds the definitions of that chain with "
                f"{gap} loaded only, not the history of this composition (a conservative rejection, not what Odoo "
                f"keeps); add {gap} to the dependencies of {addon}, or name another field",
                "FIELD-KIND",
                locus(**structured),
            )
        inside = [kind for name, kind in chain if name in loaded]
        kind = inside[-1] if inside else None
        outside = [(name, other) for name, other in chain if name not in loaded and other != kind]
        if outside:
            name, other = outside[0]
            raise InputError(
                f"{where}: {model},{field} is {KIND_TEXT[kind]} with the dependencies of {addon}, and "
                f"{KIND_TEXT[other]} once {name} is loaded, which is not loaded with the dependencies of {addon}: "
                f"Odoo's result depends on the modules installed with it",
                "FIELD-KIND",
                locus(**structured),
            )
        kinds[model, field] = kind
    return kinds


KIND_TEXT = {
    "model": "translated as a whole (model:)",
    "model_terms": "translated by terms (model_terms:)",
    None: "not a stored translated field",
}


def history_gap(chain, loaded):
    """The first module of ``chain`` outside ``loaded`` before the last module of ``loaded``, else None.

    Each definition of the chain is recorded with every earlier one loaded, and a later definition
    inherits what it does not set, or not, by the type of the one before it (``Field._get_attrs``,
    ``odoo/orm/fields.py:440-455`` at b8bfe147): whatever its kind or type, such a module may change
    the kind recorded for a later one of ``loaded``. A module after the last one of ``loaded`` does not.
    The chain holds field definitions only: a module that changes the model structure instead
    (``_inherit`` mixin, ``_inherits`` delegation) is not in it, a declared limit of this rule and
    of the Odoo jobs.
    """
    last = max((index for index, (name, _kind) in enumerate(chain) if name in loaded), default=0)
    return next((name for name, _kind in chain[:last] if name not in loaded), None)


def _destinations(row, kinds):
    """Where the consumers of Odoo write ``row``: TranslationImporter._load and CodeTranslations."""
    if not row.value or not row.src:
        return []
    if row.kind == "code":
        return [(name, row.src) for name, marker in CODE_CONSUMERS if marker in row.comments]
    if row.kind != kinds[row.model, row.field]:
        return []  # _load skips a row whose type is not the field's
    return [("importer", (row.kind, row.model, row.field, row.xmlid, row.src if row.kind == "model_terms" else ""))]


def consume(rows, kinds, view=None, strict=None):
    """The value each consumer keeps per destination: the last row read, as Odoo overwrites it.

    With ``strict`` (a description of the read, which reads the entries), two rows that give one
    destination different values are an input error instead (which one wins depends on the order of
    the rows), and so is a translated row of a field Odoo does not translate the way it says.
    """
    view = view if view is not None else {name: {} for name in CONSUMERS}
    for row in rows:
        if strict and row.kind != "code" and row.value and row.src and row.kind != kinds[row.model, row.field]:
            raise InputError(
                f"{row.where}: {strict}, Odoo drops the translation of {row.occurrence[:80]}: "
                f"{row.model},{row.field} is {KIND_TEXT[kinds[row.model, row.field]]}",
                "FIELD-KIND",
                locus(
                    where=row.where,
                    destination=record_destination(row.kind, row.model, row.field, row.xmlid, row.src),
                    key=row.key,
                ),
            )
        for consumer, destination in _destinations(row, kinds):
            known = view[consumer].get(destination)
            if strict and known and known[0] != row.value:
                raise InputError(
                    f"{row.where}: {strict}, the {consumer} destination {_destination(destination)} gets "
                    f"{row.value[:60]!r} here and {known[0][:60]!r} at {known[1]}; Odoo keeps the one it reads last",
                    "AMBIGUOUS",
                    locus(
                        where=row.where,
                        also=(known[1],),
                        destination=destination_name(consumer, destination),
                        key=row.key,
                    ),
                )
            view[consumer][destination] = (row.value, row.where, row.key)
    return view


def _destination(destination):
    if isinstance(destination, str):
        return repr(destination[:60])
    kind, model, field, xmlid, src = destination
    return f"{kind}:{model},{field}:{xmlid}" + (f" {src[:40]!r}" if src else "")


def merged_rows(pot, catalogue):
    """The rows the ``.pot`` merge gives to the entries of ``catalogue``, as this lint reads them.

    Each ``.po`` entry of a ``.pot`` key takes the comments and occurrences of the ``.pot`` entry and
    keeps its ``msgstr``; a ``.po`` key absent from the ``.pot`` is not read.
    """
    rows = []
    for key, entry in pot.entries.items():
        own = catalogue.entries.get(key)
        if own is not None:
            where = f"{catalogue.path}:{own['line']}"
            if not entry["rows"] and own["str"]:
                raise InputError(
                    f"{pot.path}:{entry['line']}: active entry {_label(key)} has no model:, model_terms: or code: "
                    f"occurrence to load, so Odoo drops its translation at {where}",
                    "NO-OCCURRENCE",
                    locus(where=f"{pot.path}:{entry['line']}", also=(where,), key=key),
                )
            rows.extend(row._replace(value=own["str"], where=where) for row in entry["rows"])
    return rows


def manifest_references(addon):
    return {f"model:ir.module.module,{field}:base.module_{addon}": field for field in MANIFEST_FIELDS}


def _po_encoding(data):
    """(end of the header block, its declared encoding) as Odoo finds them; (None, None) without a header."""
    header_start = data.find(b'msgid ""\nmsgstr ""')
    if header_start == -1:
        return None, None
    header_end = data.find(b"\n\n", header_start)
    if header_end == -1:
        return None, None
    match = CHARSET.search(data[0:header_end])
    return header_end, match.group(1).decode("ascii") if match else "utf-8"


def _encoded_references(path, references, encoding):
    """The references as bytes of ``encoding``, as Odoo encodes them; InputError when it is unknown."""
    try:
        return {ref.encode(encoding, errors="ignore") for ref in references}
    except LookupError as error:
        raise InputError(
            f"{path}: Odoo's module metadata reader fails on the charset ({error})", "READER", locus(where=path)
        ) from error


def _reference_blocks(data, header_end, encoded):
    """The header and the entries whose ``#:`` lines name one of ``encoded``, cut at the blank lines around them."""
    entries, positions, start = [data[0:header_end]], set(), header_end
    while True:
        start = data.find(b"\n#:", start)
        if start == -1:
            return entries
        line_end = data.find(b"\n", start + 3)
        if line_end == -1:
            line_end = len(data)
        if encoded.isdisjoint(set(data[start + 3 : line_end].split())):
            start = line_end
            continue
        entry_start = data.rfind(b"\n\n", header_end, start)
        entry_start = header_end if entry_start == -1 else entry_start + 2
        if entry_start in positions:
            start = line_end
            continue
        positions.add(entry_start)
        entry_end = data.find(b"\n\n", start)
        entry_end = len(data) if entry_end == -1 else entry_end
        entries.append(data[entry_start:entry_end])
        start = entry_end


def _parse_blocks(path, entries, encoding):
    """The blocks parsed by polib as Odoo parses them; InputError where Odoo's call raises."""
    try:
        return polib.pofile(b"\n\n".join(entries).decode(encoding), encoding=encoding)
    except (OSError, ValueError, LookupError) as error:  # UnicodeDecodeError is a ValueError
        raise InputError(
            f"{path}: Odoo's module metadata reader (get_translations_for_references) fails on it "
            f"({str(error).splitlines()[0][:120]})",
            "READER",
            locus(where=path),
        ) from error


def _terms_by_reference(parsed, references):
    """{reference: {msgid: msgstr}} of the parsed entries whose occurrence names a reference."""
    found = {}
    for item in parsed:
        for occurrence in item.occurrences:
            name = f"{occurrence[0]}:{occurrence[1]}" if occurrence[1] else occurrence[0]
            if name in references and item.msgstr and item.msgid:
                found.setdefault(name, {})[item.msgid] = item.msgstr
    return found


def manifest_terms(path, data, references):
    """``get_translations_for_references`` of Odoo 20 (``odoo/tools/translate.py:2454-2582`` at 76809808).

    It reads the module metadata of a module that is not installed straight from the bytes of the
    ``.po``, without polib's full parse nor the ``.pot``: the entries whose ``#:`` lines name one of
    ``references``, cut at the blank lines around them, then parsed together by polib. Returns
    {reference: {msgid: msgstr}}; InputError where Odoo's call raises.
    """
    normalized = {ref.strip() for ref in references if ref and ref.strip()}
    data = data.replace(b"\r\n", b"\n")
    header_end, encoding = _po_encoding(data)
    if header_end is None:
        return {}
    encoded = _encoded_references(path, normalized, encoding)
    entries = _reference_blocks(data, header_end, encoded)
    if len(entries) == 1:
        return {}
    return _terms_by_reference(_parse_blocks(path, entries, encoding), normalized)


def manifest_native(catalogue, references):
    """The module metadata ``Manifest.get_translations`` takes from one file: the last msgstr per field."""
    found = manifest_terms(catalogue.path, catalogue.source.data(catalogue.path), references)
    return {references[ref]: list(values.values())[-1] for ref, values in found.items()}


def manifest_entries(catalogue, references):
    """(field, msgstr, where) of each active entry that translates module metadata, as the lint reads it."""
    return [
        (references[ref], entry["str"], f"{catalogue.path}:{entry['line']}")
        for entry in catalogue.entries.values()
        if entry["str"] and entry["id"]
        for ref in entry["refs"]
        if ref in references
    ]


def base_langs(lang):
    """``get_base_langs`` of Odoo 20: the languages whose catalogues a language loads, in order."""
    base = lang.split("_", 1)[0]
    langs = [base]
    if base == "es" and lang not in ("es_ES", "es_419"):
        langs.append("es_419")
    if lang == "zh_HK":
        langs.append("zh_TW")
    if lang != base:
        langs.append(lang)
    return langs


def expected_markers(refs):
    """The loader comment each ``code:`` reference needs: Python files and static (OWL/JS) assets."""
    markers = set()
    for ref in refs:
        if not ref.startswith("code:"):
            continue
        path = ref[5:].rsplit(":", 1)[0]
        if path.endswith(".py"):
            markers.add("odoo-python")
        elif "/static/" in path:
            markers.add("odoo-javascript")
    return markers


def has_terms(source, addon, manifest):
    """Whether the sources of ``addon`` define translatable terms, independently of its catalogues."""
    if any(isinstance(manifest.get(key), str) and manifest[key].strip() for key in MANIFEST_TERMS):
        return True
    if any(source.exists(f"{addon}/{name}") and source.text(f"{addon}/{name}").strip() for name in READMES):
        return True
    for key in ("data", "demo"):
        if any(item.endswith(".xml") for item in manifest.get(key, [])):
            return True
    for path in sorted(source.files):
        parts = path.split("/")
        if parts[0] != addon or SKIPPED_SOURCE_DIRS.intersection(parts[1:-1]):
            continue
        if path.endswith(".py") and PYTHON_TERMS.search(source.text(path)):
            return True
        if "static" in parts[1:-1] and (
            path.endswith(".xml") or (path.endswith(".js") and "_t(" in source.text(path))
        ):
            return True
    return False


def repository_addons(source):
    addons = {}
    for path in sorted(source.files):
        parts = path.split("/")
        if len(parts) == 2 and parts[1] == "__manifest__.py":
            manifest = source.literal(path)
            if not isinstance(manifest, dict):
                raise InputError(f"{path}: the manifest is not a dict")
            if manifest.get("installable", True):
                # Checked before has_terms, whose first match would skip a malformed list after it.
                for key in ("data", "demo"):
                    files = manifest.get(key, [])
                    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
                        raise InputError(f"{path}: {key!r} must be a list of paths")
                addons[parts[0]] = manifest
    return addons


def _require_strings(path, record, keys, *, non_empty=()):
    for key in keys:
        if not isinstance(record.get(key), str):
            raise InputError(f"{path}: {key!r} must be a string in {record!r}")
    for key in non_empty:
        if not record[key]:
            raise InputError(f"{path}: {key!r} must not be empty in {record!r}")


def load_catalogue_config(source, path=CATALOGUE_CONFIG, required=REQUIRED_LANGUAGES):
    config = source.json(path)
    if not isinstance(config, dict) or set(config) != {"languages", "i18n_extra", "composed_only"}:
        raise InputError(f"{path}: expected the keys languages, i18n_extra and composed_only")
    languages, extra, exceptions = config["languages"], config["i18n_extra"], config["composed_only"]
    for name, value in (("languages", languages), ("i18n_extra", extra)):
        if (
            not isinstance(value, list)
            or not all(isinstance(item, str) and item for item in value)
            or len(set(value)) != len(value)
        ):
            raise InputError(f"{path}: {name!r} must be a list of unique non-empty strings")
    if not languages:
        raise InputError(f"{path}: 'languages' is empty")
    missing = [lang for lang in required if lang not in languages]
    if missing:
        raise InputError(f"{path}: 'languages' must include {missing}, which the lint requires")
    if not isinstance(exceptions, list):
        raise InputError(f"{path}: 'composed_only' must be a list")
    for record in exceptions:
        if not isinstance(record, dict) or set(record) != EXCEPTION_KEYS:
            raise InputError(f"{path}: composed_only entry {record!r} needs exactly {sorted(EXCEPTION_KEYS)}")
        _require_strings(
            path,
            record,
            sorted(EXCEPTION_KEYS - {"occurrences"}),
            non_empty=("module", "lang", "msgid"),
        )
        occurrences = record["occurrences"]
        if not isinstance(occurrences, list) or not occurrences:
            raise InputError(f"{path}: 'occurrences' must be a non-empty list in {record!r}")
        if not all(isinstance(item, str) and item.strip() for item in occurrences):
            raise InputError(f"{path}: 'occurrences' must hold non-empty strings in {record!r}")
    return languages, extra, exceptions


def load_identity(source, path, languages):
    records = source.json(path)
    if not isinstance(records, list):
        raise InputError(f"{path}: expected a list")
    identity = set()
    for record in records:
        if not isinstance(record, dict) or set(record) != IDENTITY_KEYS:
            raise InputError(f"{path}: entry {record!r} needs exactly {sorted(IDENTITY_KEYS)}")
        _require_strings(path, record, sorted(IDENTITY_KEYS), non_empty=("lang", "msgid"))
        if record["lang"] not in languages:
            raise InputError(f"{path}: unknown language {record['lang']!r}")
        key = (record["lang"], record["msgctxt"], record["msgid"])
        if key in identity:
            raise InputError(f"{path}: duplicate entry {record['msgid'][:60]!r}")
        identity.add(key)
    return identity


def _label(key):
    ctx, msgid = key
    return f"{ctx}|{msgid[:60]!r}" if ctx else repr(msgid[:60])


class CatalogueLint:
    def __init__(self, source, config=CATALOGUE_CONFIG, required=REQUIRED_LANGUAGES, kinds=FIELD_KINDS):
        self.source = source
        self.config, self.required, self.kinds = config, required, kinds
        self.findings = []
        self.stats = {"addons": 0, "pot_keys": 0, "composed_only": 0, "i18n_extra_keys": 0}
        self.views = {}

    def add(self, code, path, detail, key=None, entry=None):
        line = entry.get("line") if entry else None
        self.findings.append(Finding(code, path, detail, tuple(key) if key is not None else None, line))

    def run(self):
        source = self.source
        languages, extra_addons, exceptions = load_catalogue_config(source, self.config, self.required)
        record = load_field_kinds(source, self.kinds)
        addons = repository_addons(source)
        with_catalogue = {path.split("/")[0] for path in source.files if re.fullmatch(r"[^/]+/i18n/[^/]+\.pot?", path)}
        expected = {name for name, manifest in addons.items() if has_terms(source, name, manifest)}
        read = {}
        for addon in sorted(expected | (with_catalogue & set(addons))):
            read[addon] = self.addon_catalogues(addon, languages)
        extra = self.extra_catalogues(extra_addons, languages, addons)
        with_extra = {
            path.split("/")[0] for path in source.files if re.fullmatch(r"[^/]+/i18n_extra/[^/]+\.pot?", path)
        }
        for addon in sorted(set(read) | set(extra) | (with_extra & set(addons))):
            pot, pos, extra_pot, extra_pos = self.native_catalogues(addon, read, extra)
            # Odoo loads a language from the files of each of its base languages (get_po_paths): a
            # configured one and each language a catalogue of the addon is named after.
            loaded = [*languages, *sorted((set(pos) | set(extra_pos)) - set(languages))]
            self.check_native(addon, loaded, record, addons, pot, pos, extra_pot, extra_pos)
        catalogues = {
            addon: (pot and pot.entries, {lang: po.entries for lang, po in pos.items()})
            for addon, (pot, pos) in read.items()
        }
        self.check_exceptions(exceptions, languages, catalogues)
        for addon, (pot, pos) in sorted(catalogues.items()):
            if pot is not None:
                self.check_addon(addon, pot, pos, languages, exceptions)
        self.check_i18n_extra(extra_addons, languages, extra)
        return self.findings

    def addon_catalogues(self, addon, languages):
        pot_path = f"{addon}/i18n/{addon}.pot"
        po_paths = {lang: f"{addon}/i18n/{lang}.po" for lang in languages}
        for path in [pot_path, *po_paths.values()]:
            if not self.source.exists(path):
                self.add("CAT-MISSING", path, "expected catalogue is missing")
        pot = Catalogue(self.source, pot_path) if self.source.exists(pot_path) else None
        pos = {lang: Catalogue(self.source, path) for lang, path in po_paths.items() if self.source.exists(path)}
        return pot, pos

    def extra_catalogues(self, extra_addons, languages, addons):
        """The ``i18n_extra`` catalogues of the configured languages of each declared addon, by language."""
        extra = {}
        for addon in extra_addons:
            if addon not in addons:
                raise InputError(f"{self.config}: i18n_extra names {addon!r}, not an addon of this repository")
            paths = {lang: f"{addon}/i18n_extra/{lang}.po" for lang in languages}
            extra[addon] = {
                lang: Catalogue(self.source, path) for lang, path in paths.items() if self.source.exists(path)
            }
        return extra

    def native_catalogues(self, addon, read, extra):
        """Every catalogue of ``addon`` Odoo can load: (i18n .pot, {lang: i18n .po}, i18n_extra .pot, {lang: i18n_extra .po}).

        Odoo looks up the files of each language by name in ``i18n`` and ``i18n_extra``
        (``get_po_paths``), whether this lint requires them or not: an optional regional or fallback
        catalogue (``es_419.po`` for ``es``) is read like the others, and so is the ``<addon>.pot`` that
        ``PoFileReader`` merges beside ``i18n_extra`` too.
        """
        pot, pos = read.get(addon, (None, {}))
        pos, extra_pos = dict(pos), dict(extra.get(addon, {}))
        path = f"{addon}/i18n_extra/{addon}.pot"
        extra_pot = Catalogue(self.source, path) if self.source.exists(path) else None
        for path in sorted(self.source.files):
            match = re.fullmatch(rf"{re.escape(addon)}/(i18n|i18n_extra)/([^/]+)\.po", path)
            if match:
                found = pos if match.group(1) == "i18n" else extra_pos
                if match.group(2) not in found:
                    found[match.group(2)] = Catalogue(self.source, path)
        return pot, pos, extra_pot, extra_pos

    def check_native(self, addon, languages, record, addons, pot, pos, extra_pot, extra_pos):
        """Compare what Odoo's readers and consumers load from the catalogues with what their entries say.

        Odoo reads each ``.po`` merged by polib with the ``<addon>.pot`` beside it (``PoFileReader``,
        ``i18n`` and ``i18n_extra`` alike), and alone when it is imported without one; a module load
        reads the files of a language in the order of ``get_po_paths``. Each consumer keeps the last
        value read per destination: ``TranslationImporter._load`` per record field (and term),
        ``CodeTranslations`` per Python or JavaScript source, ``Manifest.get_translations`` per module
        metadata field. The checks of this lint read the entries by key, so where a destination gets
        two different values (which one wins depends on the order), or where Odoo's reading differs
        from the entries (an obsolete entry of the same key in the merge, a ``.pot`` beside an
        ``i18n_extra`` catalogue that drops or changes its entries), the catalogue is an input error.
        """
        catalogues = [item for item in (pot, extra_pot, *pos.values(), *extra_pos.values()) if item]
        kinds = {}
        if any(
            RECORD_OCCURRENCE.match(ref)
            for item in catalogues
            for entry in item.pofile
            for ref, _ in entry.occurrences
        ):
            loaded = addon_dependencies(addon, addons, record, self.kinds)
            kinds = field_kinds(record, loaded, catalogues, addon, self.kinds)
        view = {"module": {}, "files": {}}
        reads = {}
        # The entries of an i18n catalogue are compared with its .pot (KEY-*, REF-DRIFT), so what the lint reads
        # from it is its entries merged with the .pot; a declared i18n_extra catalogue is read for its own entries,
        # which a .pot beside it must not drop or change.
        files = [(po, pot, False) for po in pos.values()] + [(po, extra_pot, True) for po in extra_pos.values()]
        for catalogue, sibling, own in files:
            label = f"{catalogue.path} read alone"
            record = {"standalone": self.compare(label, catalogue.rows, catalogue.rows, kinds, (catalogue,))}
            reads[catalogue.path] = (catalogue.rows, catalogue.rows)
            record["in_place"] = record["standalone"]
            if sibling is not None:
                expected = catalogue.rows if own else merged_rows(sibling, catalogue)
                catalogue.pofile.merge(sibling.pofile)  # what PoFileReader does with the .pot it finds
                native = reader_rows(catalogue.path, catalogue.pofile)
                label = f"{catalogue.path} read beside {sibling.path}, as Odoo loads it"
                record["in_place"] = self.compare(label, native, expected, kinds, (catalogue, sibling))
                reads[catalogue.path] = (native, expected)
            view["files"][catalogue.path[len(addon) + 1 :]] = record
        references = manifest_references(addon)
        for lang in languages:
            label = f"the module load of {addon} in {lang}"
            native, expected = consume([], kinds), consume([], kinds)
            manifest, wanted = {}, {}
            for base in base_langs(lang):
                # A more specific language overrides its base by design; i18n and i18n_extra of one language must agree.
                strict, strict_manifest = consume([], kinds), {}
                for catalogue in [item for item in (pos.get(base), extra_pos.get(base)) if item]:
                    consume(reads[catalogue.path][0], kinds, native)
                    consume(reads[catalogue.path][1], kinds, strict, strict=label)
                    manifest.update(manifest_native(catalogue, references))
                    for field, value, where in manifest_entries(catalogue, references):
                        seen = strict_manifest.get(field)
                        if seen and seen[0] != value:
                            raise InputError(
                                f"{where}: {label}, the module metadata {field} gets {value[:60]!r} here and "
                                f"{seen[0][:60]!r} at {seen[1]}; Odoo keeps the one it reads last",
                                "AMBIGUOUS",
                                locus(where=where, also=(seen[1],), destination=destination_name("manifest", field)),
                            )
                        strict_manifest[field] = (value, where)
                for name in CONSUMERS:
                    expected[name].update(strict[name])
                wanted.update(strict_manifest)
            plain = self.same(label, native, expected)
            values = {field: value for field, (value, _where) in wanted.items()}
            if manifest != values:
                field = next(
                    name for name in sorted(set(manifest) | set(values)) if manifest.get(name) != values.get(name)
                )
                where = wanted[field][1] if field in wanted else f"{addon}/i18n/{lang}.po"
                raise InputError(
                    f"{where}: {label}, Odoo's module metadata reader (get_translations_for_references) reads "
                    f"{field} as {manifest.get(field, '')[:60]!r}, the catalogue entries give {values.get(field, '')[:60]!r}",
                    "NATIVE-DIFF",
                    locus(where=where, destination=destination_name("manifest", field)),
                )
            view["module"][lang] = {**plain, "manifest": dict(sorted(manifest.items()))}
        self.views[addon] = view

    def compare(self, label, native_rows, expected_rows, kinds, catalogues):
        """The plain consumer view of ``native_rows``, after checking it against the entries (``expected_rows``)."""
        expected = consume(expected_rows, kinds, strict=label)
        return self.same(label, consume(native_rows, kinds), expected, catalogues)

    @staticmethod
    def same(label, native, expected, catalogues=()):
        """The plain view of ``native``; InputError at the first destination where it differs from ``expected``."""
        for name in CONSUMERS:
            got = {destination: value for destination, (value, *_where) in native[name].items()}
            want = {destination: value for destination, (value, *_where) in expected[name].items()}
            if got == want:
                continue
            destination = next(d for d in sorted(set(got) | set(want), key=repr) if got.get(d) != want.get(d))
            target = f"the {name} destination {_destination(destination)}"
            loci = [table[destination][1] for table in (native[name], expected[name]) if destination in table]
            if destination not in want:
                message = (
                    f"{native[name][destination][1]}: {label}, {target} gets {got[destination][:60]!r} here, "
                    "which no entry of the catalogue gives"
                )
            elif destination not in got:
                message = (
                    f"{expected[name][destination][1]}: {label}, {target} gets nothing, "
                    f"though this entry gives {want[destination][:60]!r}"
                )
            else:
                message = (
                    f"{native[name][destination][1]}: {label}, {target} gets {got[destination][:60]!r} here, "
                    f"but the catalogue entry at {expected[name][destination][1]} gives {want[destination][:60]!r}"
                )
            twins = [
                f"{catalogue.path}:{line}"
                for catalogue in catalogues
                for key, line in sorted(catalogue.obsolete.items())
                if any(key in other.entries for other in catalogues)
            ]
            if twins:
                message += f" (obsolete entries of active keys take part in polib's merge: {', '.join(twins)})"
            raise InputError(
                message,
                "NATIVE-DIFF",
                locus(
                    where=loci[0],
                    also=loci[1:],
                    destination=destination_name(name, destination),
                    key=next(
                        table[destination][2] for table in (native[name], expected[name]) if destination in table
                    ),
                ),
            )
        return {
            "importer": sorted([*destination, value] for destination, (value, *_where) in native["importer"].items()),
            "python": dict(sorted((src, value) for src, (value, *_where) in native["python"].items())),
            "web": dict(sorted((src, value) for src, (value, *_where) in native["web"].items())),
        }

    def check_markers(self, path, key, entry, expected):
        if entry["markers"] != expected:
            self.add(
                "MARKER",
                path,
                f"{_label(key)} has comments {sorted(entry['markers'])}, its code references need {sorted(expected)}",
                key,
                entry,
            )

    def check_addon(self, addon, pot, pos, languages, exceptions):
        self.stats["addons"] += 1
        self.stats["pot_keys"] += len(pot)
        identity_path = f"{addon}/i18n/identity_terms.json"
        identity = load_identity(self.source, identity_path, languages) if self.source.exists(identity_path) else set()
        for lang, ctx, msgid in sorted(identity):
            if (ctx, msgid) not in pot:
                self.add(
                    "IDENTITY-STALE",
                    identity_path,
                    f"{lang}:{_label((ctx, msgid))} is not a key of the .pot",
                    (ctx, msgid),
                )
        self.check_pot(f"{addon}/i18n/{addon}.pot", pot)
        if not pot:
            # Each exported .pot holds at least the module name; empty, every key comparison would pass.
            self.add("CAT-EMPTY", f"{addon}/i18n/{addon}.pot", "the .pot has no active entry to compare the .po with")
        tracked = {(rec["module"], rec["lang"], rec["msgctxt"], rec["msgid"]) for rec in exceptions}
        for lang, po in sorted(pos.items()):
            path = f"{addon}/i18n/{lang}.po"
            for key, entry in pot.items():
                if key in po:
                    self.check_po_entry(path, key, entry, po[key], (lang, *key) in identity)
                else:
                    self.add("KEY-MISSING", path, f"{_label(key)} of the .pot is missing", key)
            for key in sorted(set(po) - set(pot)):
                if (addon, lang, *key) not in tracked:
                    self.add(
                        "KEY-EXTRA",
                        path,
                        f"{_label(key)} is not a key of the .pot nor a composed_only exception",
                        key,
                        po[key],
                    )

    def check_pot(self, path, pot):
        for key, entry in pot.items():
            self.check_markers(path, key, entry, expected_markers(entry["refs"]))
            for ref in entry["refs"]:
                target = ref[len("code:addons/") :].rsplit(":", 1)[0]
                if ref.startswith("code:addons/") and not self.source.exists(target):
                    self.add("CODE-REF", path, f"{_label(key)} refers to missing file {target}", key, entry)

    def check_po_entry(self, path, key, pot_entry, entry, identity):
        """One .po entry against its .pot entry: translation state, loader comments, occurrences."""
        if "fuzzy" in entry["flags"]:
            self.add("KEY-FUZZY", path, f"{_label(key)} is fuzzy", key, entry)
        elif identity and entry["str"].strip():
            self.add("IDENTITY-NOT-EMPTY", path, f"{_label(key)} is an identity term but has a msgstr", key, entry)
        elif not identity and not entry["str"].strip():
            self.add("KEY-EMPTY", path, f"{_label(key)} has an empty msgstr", key, entry)
        self.check_markers(path, key, entry, expected_markers(pot_entry["refs"]))
        po_refs, pot_refs = entry["loaded"], pot_entry["loaded"]
        if po_refs.keys() != pot_refs.keys():
            only_po = sorted(po_refs[ref] for ref in po_refs.keys() - pot_refs.keys())
            only_pot = sorted(pot_refs[ref] for ref in pot_refs.keys() - po_refs.keys())
            self.add(
                "REF-DRIFT",
                path,
                f"{_label(key)} occurrences differ from the .pot: only in the .po {only_po}, only in the .pot {only_pot}",
                key,
                entry,
            )

    def check_exceptions(self, exceptions, languages, catalogues):
        seen = set()
        for record in exceptions:
            ident = (record["module"], record["lang"], record["msgctxt"], record["msgid"])
            key = ident[2:]
            label = f"{record['module']}/{record['lang']}:{_label(key)}"
            if ident in seen:
                self.add("EXC-DUPLICATE", self.config, f"{label} is listed twice")
                continue
            seen.add(ident)
            if not record["origin"].strip() or not record["why"].strip():
                self.add("EXC-METADATA", self.config, f"{label} needs a non-empty origin and why")
            if record["module"] not in catalogues:
                self.add("EXC-ADDON", self.config, f"{label} names no catalogue addon of this repository")
                continue
            if record["lang"] not in languages:
                self.add("EXC-LANG", self.config, f"{label} names no catalogue language {languages}")
                continue
            pot, pos = catalogues[record["module"]]
            po = pos.get(record["lang"])
            if pot is None or po is None:
                continue  # the missing catalogue is already a CAT-MISSING finding
            if key in pot:
                self.add("EXC-REDUNDANT", self.config, f"{label} is a key of the .pot")
                continue
            entry = po.get(key)
            if entry is None:
                self.add("EXC-STALE", self.config, f"{label} is no longer an active key of the .po")
                continue
            self.stats["composed_only"] += 1
            if not entry["str"].strip() or "fuzzy" in entry["flags"]:
                self.add("EXC-UNTRANSLATED", self.config, f"{label} is empty or fuzzy in the .po")
            listed = {item.strip() for item in record["occurrences"]}
            actual = set(entry["refs"])
            if listed != actual:
                self.add(
                    "EXC-OCCURRENCES",
                    self.config,
                    f"{label} occurrences differ: only in the .po {sorted(actual - listed)}, "
                    f"only in the exception {sorted(listed - actual)}",
                )
            path = f"{record['module']}/i18n/{record['lang']}.po"
            self.check_markers(path, key, entry, expected_markers(entry["refs"]))

    def check_i18n_extra(self, extra_addons, languages, extra):
        present = {path.split("/")[0] for path in self.source.files if re.fullmatch(r"[^/]+/i18n_extra/[^/]+", path)}
        for addon in sorted(present - set(extra_addons)):
            self.add(
                "EXTRA-UNDECLARED", f"{addon}/i18n_extra", "i18n_extra of an addon not declared in the configuration"
            )
        for addon in extra_addons:
            catalogues = extra[addon]
            for lang in languages:
                path = f"{addon}/i18n_extra/{lang}.po"
                if lang not in catalogues:
                    self.add("CAT-MISSING", path, "expected catalogue is missing")
                    continue
                entries = catalogues[lang].entries
                if not entries:
                    self.add("CAT-EMPTY", path, "the declared i18n_extra catalogue has no active entry")
                for key, entry in entries.items():
                    self.stats["i18n_extra_keys"] += 1
                    if "fuzzy" in entry["flags"]:
                        self.add("KEY-FUZZY", path, f"{_label(key)} is fuzzy", key, entry)
                    elif not entry["str"].strip():
                        self.add("KEY-EMPTY", path, f"{_label(key)} has an empty msgstr", key, entry)
                    self.check_markers(path, key, entry, expected_markers(entry["refs"]))


def lint_catalogues(
    root=None,
    overrides=None,
    *,
    config=CATALOGUE_CONFIG,
    required=REQUIRED_LANGUAGES,
    kinds=FIELD_KINDS,
    views=None,
    cause=None,
):
    """Return (exit code, findings, stats, input error message or None).

    ``config`` is the repository's configuration file, ``required`` the languages it must list and
    ``kinds`` the field kinds record; ``views``, a dict, receives per addon what Odoo's consumers keep
    (``CatalogueLint.check_native``), and ``cause``, a dict, the class (``code``) of an input error and
    the catalogue files (``files``) its message names. The root defaults to the current directory.
    """
    lint = CatalogueLint(Source(root if root is not None else Path.cwd(), overrides), config, tuple(required), kinds)
    try:
        findings = lint.run()
    except InputError as error:
        if cause is not None:
            cause.update(error.as_cause())
        return 2, [], lint.stats, str(error)
    finally:
        if views is not None:
            views.update(lint.views)
    return int(bool(findings)), findings, lint.stats, None


def main_app(source):
    """MAIN_APP as the CI job gets it by sourcing variables.sh, which must declare it exactly once."""
    lines = [line for line in source.text("variables.sh").splitlines() if "MAIN_APP" in line]
    match = len(lines) == 1 and re.fullmatch(r'export MAIN_APP="(\w+)"', lines[0].strip())
    if not match:
        raise InputError(
            f'variables.sh: expected one line export MAIN_APP="<module>", found {len(lines)} mentioning it'
        )
    return match.group(1)


def repository_name(pinned, config_path=DEPENDENCY_CONFIG):
    """The repository name: the configured one, which must agree with CI_PROJECT_NAME when the CI sets it."""
    name = pinned["repo"]
    ci_name = os.environ.get("CI_PROJECT_NAME")
    if ci_name and ci_name != name:
        raise InputError(f"the repository is {ci_name!r} (CI_PROJECT_NAME) but {config_path} pins {name!r}")
    return name


def vauxoo_dependency_repos(source):
    """The first-party repositories the project declares: the ``vauxoo/`` ones of oca_dependencies.txt."""
    repos = set()
    for number, line in enumerate(source.text("oca_dependencies.txt").splitlines(), 1):
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) < 2:
            raise InputError(f"oca_dependencies.txt:{number}: expected '<name> <url> [<branch>]'")
        if re.search(r"git\.vauxoo\.com[:/]vauxoo/", fields[1]):
            repos.add(fields[0])
    return repos


def load_dependency_config(source, config_path=DEPENDENCY_CONFIG):
    config = source.json(config_path)
    keys = {"main_app", "first_party_repos", "external_modules"}
    if not isinstance(config, dict) or set(config) != keys:
        raise InputError(f"{config_path}: expected exactly the keys {sorted(keys)}")
    pinned = config["main_app"]
    if not isinstance(pinned, dict) or set(pinned) != {"repo", "module"}:
        raise InputError(f"{config_path}: 'main_app' needs exactly repo and module")
    _require_strings(config_path, pinned, ["repo", "module"], non_empty=("repo", "module"))
    for name in ("first_party_repos", "external_modules"):
        value = config[name]
        if (
            not isinstance(value, list)
            or not all(isinstance(item, str) and item for item in value)
            or len(set(value)) != len(value)
        ):
            raise InputError(f"{config_path}: {name!r} must be a list of unique non-empty strings")
    return pinned, config["first_party_repos"], set(config["external_modules"])


def read_repo_modules(repo_name, path, modules, origin):
    try:
        is_dir = stat.S_ISDIR(Path(path).stat().st_mode)
        manifests = sorted(path.glob("*/__manifest__.py")) if is_dir else []
    except FileNotFoundError:
        is_dir = False
    except OSError as error:
        raise InputError(f"first-party repository {repo_name}: unreadable checkout path ({error.strerror})") from error
    if not is_dir:
        raise InputError(f"first-party repository {repo_name} is not checked out at {path}")
    if not manifests:
        raise InputError(f"first-party repository {repo_name} at {path} has no addon")
    source = Source(path, {})
    for manifest_path in manifests:
        name = manifest_path.parent.name
        if name in modules:
            raise InputError(f"module {name} is defined in {origin[name]} and in {repo_name}")
        manifest = source.literal(f"{name}/__manifest__.py")
        depends = manifest.get("depends", []) if isinstance(manifest, dict) else None
        if not isinstance(depends, list) or not all(isinstance(dep, str) and dep for dep in depends):
            raise InputError(f"{repo_name}/{name}/__manifest__.py: 'depends' must be a list of module names")
        i18n = manifest_path.parent / "i18n"
        modules[name] = {"depends": depends, "langs": sorted(po.stem for po in i18n.glob("*.po"))}
        origin[name] = repo_name


def git_head(path):
    """The commit a checkout is at, read from its .git directory (no git binary needed); else unknown."""
    git = Path(path) / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head
        ref = head[len("ref: ") :]
        if (git / ref).is_file():
            return (git / ref).read_text(encoding="utf-8").strip()
        packed = (git / "packed-refs").read_text(encoding="utf-8").splitlines()
    except OSError:
        return "unknown"
    except UnicodeDecodeError:  # one clause per type: a tuple becomes 3.14-only syntax under ruff format
        return "unknown"
    return next((line.split()[0] for line in packed if line.endswith(f" {ref}")), "unknown")


def satisfied(lang, available):
    return lang in available or lang.split("_")[0] in available


def load_first_party(root, deps_dir, config=DEPENDENCY_CONFIG):
    """Validate the inputs and read every first-party manifest; raise InputError on any doubt."""
    source = Source(root, {})
    pinned, first_party, external = load_dependency_config(source, config)
    root_module = main_app(source)
    if root_module != pinned["module"]:
        raise InputError(f"MAIN_APP is {root_module!r} but {config} pins {pinned['module']!r}")
    repo_name = repository_name(pinned, config)
    if pinned["repo"] in first_party:
        raise InputError(f"{config}: the main repository {pinned['repo']} is listed as a dependency")
    declared = vauxoo_dependency_repos(source)
    if set(first_party) != declared:
        raise InputError(
            f"{config}: first_party_repos {sorted(first_party)} differ from the vauxoo "
            f"repositories of oca_dependencies.txt {sorted(declared)}"
        )
    modules, origin = {}, {}
    read_repo_modules(pinned["repo"], Path(root), modules, origin)
    if origin.get(root_module) != pinned["repo"]:
        raise InputError(f"MAIN_APP {root_module} is not an addon of {pinned['repo']}")
    if not modules[root_module]["langs"]:
        # Nothing to require would make every dependency pass.
        raise InputError(f"MAIN_APP {root_module} has no .po catalogue, so there is no language to require")
    heads = []
    for repo_name in sorted(first_party):
        repo_path = Path(deps_dir) / repo_name
        read_repo_modules(repo_name, repo_path, modules, origin)
        heads.append(f"{repo_name}@{git_head(repo_path)[:12]}")
    both = sorted(external & set(modules))
    if both:
        raise InputError(f"{config}: external_modules {both} are first-party modules")
    return pinned["repo"], root_module, modules, origin, external, heads


def first_party_paths(root_module, modules, external, scope):
    """Shortest first-party path to each module in scope; ``direct`` does not expand the children."""
    paths, todo, outside, unresolved = {root_module: [root_module]}, deque([root_module]), set(), {}
    while todo:
        name = todo.popleft()
        for dep in modules[name]["depends"]:
            if dep in modules:
                if dep not in paths:
                    paths[dep] = [*paths[name], dep]
                    if scope == "transitive":
                        todo.append(dep)
            elif dep in external:
                outside.add(dep)
            else:
                unresolved.setdefault(dep, set()).add(name)
    if unresolved:
        raise InputError(
            "unresolved dependencies, neither in a first-party checkout nor declared external: "
            + "; ".join(f"{dep} (required by {', '.join(sorted(by))})" for dep, by in sorted(unresolved.items()))
        )
    return paths, outside


def dependency_languages(root, deps_dir, scope, config=DEPENDENCY_CONFIG):
    """Return (exit code, report lines). Exit 2 on any input error, 1 on offenders, 0 otherwise."""
    try:
        repo_name, root_module, modules, origin, external, heads = load_first_party(root, deps_dir, config)
        paths, outside = first_party_paths(root_module, modules, external, scope)
    except InputError as error:
        return 2, [f"INPUT ERROR: {error}"]
    except OSError as error:
        return 2, [f"INPUT ERROR: unreadable input ({type(error).__name__}: {error.strerror})"]
    required = modules[root_module]["langs"]
    offenders = []
    for name in sorted(paths):
        missing = [lang for lang in required if not satisfied(lang, modules[name]["langs"])]
        if name != root_module and missing:
            offenders.append(
                f"OFFENDER {name} [{origin[name]}] lacks {','.join(missing)}; path: {' -> '.join(paths[name])}"
            )
    lines = [
        f"MAIN_APP={root_module} [{repo_name}] requires {','.join(required) or 'nothing'}; scope={scope}; "
        f"first-party modules in scope={len(paths)}; external dependencies={len(outside)}; checkouts: {' '.join(heads)}",
        *offenders,
        f"offenders: {len(offenders)}",
    ]
    return int(bool(offenders)), lines


def format_finding(finding):
    return f"{finding.path}: {finding.code}: {finding.detail}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    catalogues = commands.add_parser("catalogues", help="layer A catalogue lint")
    catalogues.add_argument("--root", default=None, help="repository root (default: the current directory)")
    catalogues.add_argument("--config", default=CATALOGUE_CONFIG, help="configuration file, relative to the root")
    catalogues.add_argument("--field-kinds", default=FIELD_KINDS, help="field kinds record, relative to the root")
    catalogues.add_argument(
        "--require-language",
        action="append",
        dest="required",
        help="a language the configuration must list (repeatable; none by default)",
    )
    dependencies = commands.add_parser("dependencies", help="MAIN_APP dependency-language diagnostic")
    dependencies.add_argument("--root", default=None, help="repository root (default: the current directory)")
    dependencies.add_argument("--config", default=DEPENDENCY_CONFIG, help="configuration file, relative to the root")
    dependencies.add_argument(
        "--deps-dir", default=os.environ.get("VX_CATALOGUE_DEPS_DIR"), help="side-by-side first-party checkouts"
    )
    dependencies.add_argument("--scope", choices=("direct", "transitive"), required=True)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else Path.cwd()
    if args.command == "catalogues":
        return report_catalogues(root, args.config, args.required or REQUIRED_LANGUAGES, args.field_kinds)
    deps_dir = Path(args.deps_dir).resolve() if args.deps_dir else root.parent
    code, lines = dependency_languages(root, deps_dir, args.scope, args.config)
    sys.stdout.write("\n".join(lines) + "\n")
    return code


def report_catalogues(root, config=CATALOGUE_CONFIG, required=REQUIRED_LANGUAGES, kinds=FIELD_KINDS):
    """Print the catalogue lint report of ``root`` and return its exit code."""
    code, findings, stats, error = lint_catalogues(root, config=config, required=required, kinds=kinds)
    if error:
        sys.stdout.write(f"INPUT ERROR: {error}\n")
    for finding in findings:
        sys.stdout.write(format_finding(finding) + "\n")
    for warning in field_kinds_warnings(root, kinds=kinds):
        sys.stdout.write(f"WARNING (never blocks): {warning}\n")
    sys.stdout.write(f"catalogue lint: {json.dumps(stats, sort_keys=True)}, {len(findings)} findings\n")
    return code


def configuration_present(config):
    """Whether the hook must run: the single classification point of the configuration path (DH-1, DH-5).

    Only the real absence of the path turns the check off. Any other state there, or any error while
    examining or reading the path, whether the error comes from a symbolic link or from its target,
    raises InputError: an optional check cannot be switched off by another input error.
    """
    try:
        config.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise InputError(f"{CATALOGUE_CONFIG}: unreadable ({type(error).__name__})") from error
    try:
        if not stat.S_ISREG(config.stat().st_mode):
            raise InputError(f"{CATALOGUE_CONFIG}: not a regular file")
        with config.open("rb"):
            pass
    except FileNotFoundError as error:
        # lstat saw the entry but the target it follows is gone: a dangling link, not the absence.
        raise InputError(f"{CATALOGUE_CONFIG}: not a regular file") from error
    except OSError as error:
        raise InputError(f"{CATALOGUE_CONFIG}: unreadable ({type(error).__name__})") from error
    return True


def hook_main(argv=None):
    """pre-commit entry point: lint the catalogues of the repository when the project configured it.

    Without ``.gitlab/i18n_lint.json`` the project has not opted in and the hook does not run; with
    it, findings block (exit 1) and an incomplete configuration is an input error (exit 2). Only the
    real absence of that path turns the check off: a directory, a dangling link or anything else
    that is not a readable file there is an input error (exit 2).
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--root", default=None, help="repository root (default: the current directory)")
    args = parser.parse_known_args(argv)[0]
    root = Path(args.root).resolve() if args.root else Path.cwd()
    try:
        if not configuration_present(root / CATALOGUE_CONFIG):
            return 0
    except InputError as error:
        sys.stdout.write(f"INPUT ERROR: {error}\n")
        return 2
    return report_catalogues(root)


if __name__ == "__main__":
    sys.exit(main())
