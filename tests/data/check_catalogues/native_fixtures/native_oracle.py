"""Odoo 20's own readers and consumers of a catalogue, run unmodified without a database or server.

The code is taken from two files of Odoo at the commit below, checked by sha256, and executed as
it is: ``PoFileReader``, ``TranslationImporter`` (``load_file``, ``load``, ``_load``),
``CodeTranslations`` (Python and JavaScript terms), ``get_po_paths``, ``get_base_langs``,
``get_translations_for_references`` and ``Manifest.get_translations`` (the module metadata terms).
Only what needs a database or a registry is replaced: ``file_open``/``file_path`` open the files of a
temporary addons directory, and the environment ``_load`` asks gives each field the definition the
field kinds record holds (``field_kinds.json`` of the fixture project, read from the registry of a
database where Odoo installed the modules, never from a catalogue) for
the addons loaded (``field_kinds(loaded=...)``): the last definition of the field's chain among them,
a stored field translated as a whole (``translate=True``), by terms (``translate`` a callable, like
``arch_db``), or no translated field (``None``, also where none of them defines it). The lint uses
the same record and the same chain. A field the record does not hold stops the run
(``UnknownField``), instead of being guessed.

``Oracle.run`` reads an addon the ways Odoo reads it and returns, per way, the final value of each
destination as the consumer keeps it (each consumer overwrites a destination with the last row
read), or the exception raised and the errors logged:

- ``module``: per language, the module load: ``ir.module.module._load_module_terms`` loads each file
  of ``get_po_paths`` in order into one ``TranslationImporter`` (the loop at
  ``odoo/addons/base/models/ir_module.py:1007-1009``), ``CodeTranslations`` reads the Python and
  JavaScript terms from the same files, and ``Manifest.get_translations`` the module metadata;
- ``files``: per catalogue, the file read alone by the same importer and code readers (an import of
  that file): ``in_place`` where it is, so merged with the ``<addon>.pot`` beside it if there is one, ``standalone`` copied alone.
"""

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import suppress
from importlib.machinery import SourceFileLoader
from os.path import join
from pathlib import Path
from types import ModuleType

import polib

ODOO_COMMIT = "76809808d9536551bbe2988701b35a58ffe51729"
TRANSLATE_SHA256 = "dddb3a941f81141145c3a1d4adffd915640487f75bf93939503c36f42ef9d63a"
MODULE_SHA256 = "6f219fd607f78fb0d45fffc5492c7d673a2b0db9e04cfb6010f4a9611c66e819"
POLIB_VERSION = "1.2.0"
TRANSLATE_NAMES = {
    "PoFileReader",
    "TranslationImporter",
    "CodeTranslations",
    "DeepDefaultDict",
    "get_base_langs",
    "get_po_paths",
    "get_iso_codes",
    "get_translations_for_references",
    "translation_file_reader",
    "CHARSET_REGEX",
    "PYTHON_TRANSLATION_COMMENT",
    "JAVASCRIPT_TRANSLATION_COMMENT",
}
KINDS = Path(__file__).resolve().parents[1] / "field_kinds.json"


class OracleError(Exception):
    """The pinned Odoo source or polib is not the one the record was made with."""


UNHELD = object()  # field_kinds: a field whose kind the record does not hold for the addons loaded
UNHELD_HISTORY = object()  # field_kinds: the same, for a module of its chain that is not loaded (unheld_history)


class UnknownField(BaseException):  # noqa: N818 - not an Exception, so Odoo's code cannot catch it as its own failure
    """A catalogue names a field the field kinds record does not hold."""


def field_kinds(path=None, loaded=None):
    """{(model, field): 'model', 'model_terms' or None} of the field kinds record with the addons ``loaded``.

    The kind is the one of the last addon of the field's chain that is loaded (all of them by default:
    the final definition); None where none of them is. A field whose history the record does not hold
    for ``loaded`` is ``UNHELD`` where a module of its related path is not loaded (``targets``), and
    ``UNHELD_HISTORY`` where a module of its chain that is not loaded comes before a loaded one, which
    may inherit from it whatever its kind or type (``Field._get_attrs``, ``odoo/orm/fields.py:440-455``).
    Only modules that define the field in the chain are held: a module that changes the model structure
    (``_inherit`` mixin, ``_inherits`` delegation) without defining it is a declared limit;
    neither the lint nor the current Odoo jobs guarantee that case.
    """
    record = json.loads(Path(path or KINDS).read_text(encoding="utf-8"))
    fields, targets = record["fields"], record.get("targets", {})
    kinds = {}
    for name, chain in fields.items():
        if loaded is not None and any(addon not in loaded for addon, _field in targets.get(name, ())):
            kinds[tuple(name.split(",", 1))] = UNHELD  # a related field whose history the record does not hold
            continue
        if loaded is not None and unheld_history(chain, loaded):
            kinds[tuple(name.split(",", 1))] = UNHELD_HISTORY  # a kind a module that is not loaded may have given
            continue
        inside = [kind for addon, kind in chain if loaded is None or addon in loaded]
        kinds[tuple(name.split(",", 1))] = inside[-1] if inside else None
    return kinds


def unheld_history(chain, loaded):
    """Whether a module of ``chain`` that is not ``loaded`` comes before a module of the chain that is: the
    later one may inherit from it (whatever its kind or type), and the record holds no definition without it.

    The chain holds field definitions only: a module that changes the model structure instead (``_inherit``
    mixin, ``_inherits`` delegation) is a declared limit, not part of this history.
    """
    return any(
        addon not in loaded and any(name in loaded for name, _kind in chain[index + 1 :])
        for index, (addon, _kind) in enumerate(chain)
    )


def loaded_addons(addon, depends, path=None, manifests=None):
    """``addon``, ``base`` and every addon ``depends`` reaches: what Odoo has loaded when it loads ``addon``'s terms.

    The ``depends`` of each addon come from ``manifests`` ({addon: depends}) or from the record.
    """
    graph = {**json.loads(Path(path or KINDS).read_text(encoding="utf-8"))["depends"], **(manifests or {})}
    seen, todo = {"base", addon}, list(depends)
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(graph[name])
    return seen


def _pinned(path, sha256):
    source = Path(path).read_bytes()
    found = hashlib.sha256(source).hexdigest()
    if found != sha256:
        raise OracleError(f"{path}: sha256 {found}, expected {sha256} (Odoo {ODOO_COMMIT})")
    return source


def _top_level(source, names):
    """The module-level classes, functions and constants of ``names``, unchanged."""
    tree = ast.parse(source)
    body = [
        node
        for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        and node.name in names
        or isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) in names for t in node.targets)
    ]
    found = {getattr(node, "name", None) or node.targets[0].id for node in body}
    if found != set(names):
        raise OracleError(f"missing from the Odoo source: {sorted(set(names) - found)}")
    return body


def _manifest_method(source):
    """``class Manifest`` reduced to its ``get_translations`` method, so the private names keep their mangling."""
    tree = ast.parse(source)
    manifest = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Manifest")
    manifest.bases, manifest.keywords, manifest.decorator_list = [], [], []
    manifest.body = [node for node in manifest.body if getattr(node, "name", None) == "get_translations"]
    if len(manifest.body) != 1:
        raise OracleError("Manifest.get_translations not found in odoo/modules/module.py")
    return manifest


class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _Field:
    store = True

    def __init__(self, kind):
        self.translate = (lambda: None) if kind == "model_terms" else True


class _Model:
    def __init__(self, name, kinds):
        self.name, self.kinds = name, kinds

    @property
    def _fields(self):
        return _Fields(self.name, self.kinds)

    def _lang_get(self, lang):
        return lang


class _Fields:
    def __init__(self, model, kinds):
        self.model, self.kinds = model, kinds

    def get(self, name):
        if (self.model, name) not in self.kinds:
            raise UnknownField(f"{self.model},{name} is not in the field kinds record")
        kind = self.kinds[self.model, name]
        if kind is UNHELD_HISTORY:
            raise UnknownField(
                f"{self.model},{name}: the field kinds record holds no kind of it without a module of its chain that "
                "is not loaded and defines it first or changes its kind before a loaded one"
            )
        if kind is UNHELD:
            raise UnknownField(
                f"{self.model},{name}: the field kinds record holds no kind of it without every module of its related "
                "path (targets) loaded"
            )
        return _Field(kind) if kind else None


class _Env:
    """Every model exists; each field has the definition of the field kinds record."""

    def __init__(self, kinds):
        self.kinds = kinds

    def __contains__(self, model):
        return True

    def __getitem__(self, model):
        return _Model(model, self.kinds)


class _ReaderLoader(SourceFileLoader):
    """Load only the AST extracted from a verified reader, rather than the whole source file."""

    def __init__(self, name, path, tree):
        super().__init__(name, str(path))
        self.tree = tree

    def get_code(self, fullname):
        return compile(self.tree, self.get_filename(fullname), "exec")


class Oracle:
    def __init__(self, translate_py, module_py, kinds=None):
        if polib.__version__ != POLIB_VERSION:
            raise OracleError(f"polib {polib.__version__}, expected {POLIB_VERSION}")
        self.root = None
        self.kinds = field_kinds() if kinds is None else kinds
        self.logger = logging.getLogger("odoo.native")
        self.logger.propagate = False
        names = {
            "Path": Path,
            "polib": polib,
            "re": re,
            "os": os,
            "join": join,
            "suppress": suppress,
            "defaultdict": defaultdict,
            "Iterable": Iterable,
            "Iterator": Iterator,
            "_logger": self.logger,
            "file_open": self._file_open,
            "file_path": self._file_path,
            "frozendict": dict,
            "_": str,
        }
        module = ast.Module(body=_top_level(_pinned(translate_py, TRANSLATE_SHA256), TRANSLATE_NAMES), type_ignores=[])
        manifest = ast.Module(body=[_manifest_method(_pinned(module_py, MODULE_SHA256))], type_ignores=[])
        readers = ModuleType("odoo_native_readers")
        vars(readers).update(names)
        for path, tree in ((translate_py, module), (module_py, manifest)):
            _ReaderLoader(readers.__name__, path, tree).exec_module(readers)
        self.names = vars(readers)

    def _file_path(self, path):
        full = Path(self.root) / path
        if not full.is_file():
            raise FileNotFoundError(path)
        return str(full)

    def _file_open(self, path, mode="r", env=None):
        if not Path(path).is_absolute():
            path = self._file_path(path)
        return Path(path).open(mode)  # noqa: SIM115 - Odoo's file_open returns the open file to a with block

    def _importer(self):
        importer = object.__new__(self.names["TranslationImporter"])
        importer.cr, importer.verbose, importer.env = None, False, _Env(self.active)
        importer.model_translations = self.names["DeepDefaultDict"]()
        importer.model_terms_translations = self.names["DeepDefaultDict"]()
        importer.imported_langs = set()
        return importer

    def _call(self, function):
        """{'crash': ...} when ``function`` raises, else {'value': its result, 'errors': what it logged}."""
        errors = Errors()
        self.logger.addHandler(errors)
        try:
            result = function()
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]
            # The outcome is whatever Odoo's code raises.
            return {"crash": f"{type(error).__name__}: {str(error).replace(str(self.root), '<addons>')}"}
        finally:
            self.logger.removeHandler(errors)
        return {
            "value": result,
            "errors": [message.replace(str(self.root), "<addons>") for message in errors.messages],
        }

    @staticmethod
    def _flat(importer, lang):
        rows = []
        for model, fields in importer.model_translations.items():
            for field, records in fields.items():
                rows.extend(["model", model, field, xmlid, "", langs[lang]] for xmlid, langs in records.items())
        for model, fields in importer.model_terms_translations.items():
            for field, records in fields.items():
                for xmlid, sources in records.items():
                    rows.extend(
                        ["model_terms", model, field, xmlid, src, langs[lang]] for src, langs in sources.items()
                    )
        return sorted(rows)

    def _file_code(self, path, comment):
        """``CodeTranslations._read_code_translations_file`` on one file, as ``_get_code_translations`` calls it."""
        read = self.names["CodeTranslations"]._read_code_translations_file
        with self._file_open(path, mode="rb") as fileobj:
            return read(fileobj, lambda row: row.get("value") and comment in row["comments"])

    def _module_code(self, addon, lang, web):
        """The Python or JavaScript terms ``CodeTranslations`` keeps for ``addon`` in ``lang``."""
        code = self.names["CodeTranslations"]()
        if not web:
            code._load_python_translations(addon, lang)
            return dict(code.python_translations[addon, lang])
        code._load_web_translations(addon, lang)
        return {message["id"]: message["string"] for message in code.web_translations[addon, lang]["messages"]}

    def _importer_call(self, paths, lang):
        def load():
            loader = self._importer()
            for path in paths:
                loader.load_file(path, lang)
            return self._flat(loader, lang)

        return self._call(load)

    def _file_consumers(self, path, lang):
        names = self.names
        return {
            "importer": self._importer_call([path], lang),
            "python": self._call(lambda: self._file_code(path, names["PYTHON_TRANSLATION_COMMENT"])),
            "web": self._call(lambda: self._file_code(path, names["JAVASCRIPT_TRANSLATION_COMMENT"])),
        }

    def run(self, files, addon, languages, kinds=None):
        """Read the catalogues ``files`` ({path in the addon: text}) of ``addon`` as Odoo does.

        ``kinds``: the field kinds of the addons loaded with ``addon`` (``field_kinds(loaded=...)``),
        else those the oracle was made with.
        """
        names = self.names
        self.active = self.kinds if kinds is None else kinds
        with tempfile.TemporaryDirectory() as directory:
            self.root = directory
            for path, text in files.items():
                (Path(directory) / addon / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(directory) / addon / path).write_text(text, encoding="utf-8")
            result = {"module": {}, "files": {}}
            for lang in languages:
                paths = list(names["get_po_paths"](addon, lang))

                def manifest(lang=lang):
                    stub = object.__new__(names["Manifest"])
                    stub.name, stub._Manifest__manifest_translations = addon, {}
                    found = stub.get_translations([lang])
                    return {field: values[lang] for field, values in sorted(found.items())}

                result["module"][lang] = {
                    "importer": self._importer_call(paths, lang),
                    "python": self._call(lambda lang=lang: self._module_code(addon, lang, web=False)),
                    "web": self._call(lambda lang=lang: self._module_code(addon, lang, web=True)),
                    "manifest": self._call(manifest),
                }
            for path in sorted(path for path in files if path.endswith(".po")):
                lang = Path(path).stem
                full = str(Path(directory) / addon / path)
                record = {"in_place": self._file_consumers(full, lang)}  # merged with the .pot beside it, if any
                alone = Path(directory) / "alone" / addon / Path(path).parent.name
                alone.mkdir(parents=True)
                shutil.copyfile(full, alone / Path(path).name)
                record["standalone"] = self._file_consumers(str(alone / Path(path).name), lang)
                shutil.rmtree(Path(directory) / "alone")
                result["files"][path] = record
            self.root = None
        return result


def fails(outcome):
    """Whether Odoo's code raised or logged an error anywhere in an outcome of ``Oracle.run``."""
    modes = [*outcome["module"].values(), *(mode for record in outcome["files"].values() for mode in record.values())]
    return any("crash" in consumer or consumer["errors"] for mode in modes for consumer in mode.values())
