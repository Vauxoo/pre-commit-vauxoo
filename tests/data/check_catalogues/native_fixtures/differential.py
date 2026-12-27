"""Differential generator: mutations of the repository catalogues, the lint against Odoo's own readers.

Not a test of the precommit job (it reads Odoo's source and takes minutes); the review reruns it::

    python3 .gitlab/tests/native_fixtures/differential.py /tmp/translate.py /tmp/module.py [--seed N] [--report FILE]

with ``translate.py`` and ``module.py`` of Odoo 20 at the commit ``native_oracle`` pins (see
``regenerate.py``). For each addon with catalogues it copies the addon alone to a temporary
repository, applies one mutation of a known class to its committed catalogues (chosen with a
fixed seed, so a run is reproducible), and compares:

- ``native_oracle.Oracle`` (the unmodified readers and consumers of Odoo, with the field kinds
  record) on the mutated files, in every reading: module load per language, each ``.po`` in place
  and alone;
- the lint (``lint_catalogues``) on the same files: exit code, findings, the class and files of its
  input error, and its own view of what Odoo keeps.

Each mutation states what it means, independently of the lint (``resolve``), as an exact contract:
a valid change, which the lint must read as Odoo does, with exit 0 and no finding, or exit 1 with
exactly the policy findings (code and file) the mutation declares it breaks; a defect of a given
class, which must be that input error at one of given files, where Odoo keeps something else than
from the same intent stated cleanly (``canonical``); two values of one destination, an
``AMBIGUOUS`` input error only where Odoo's result depends on their order (``variant``, the values
swapped, gives another result). Where Odoo fails, the lint must give a ``READER`` input error on a
mutated file. The input error is compared by its structure (``lint.InputError.as_cause``), never
its message: its destination must be one the mutation touches (``witness``; each term of a
``model_terms`` record field is a destination of its own), and its key one of a touched entry, or,
for a class without either, its line; a key, a destination and a line it gives together must be of
the same entry. The policy findings are compared as a multiset of entry identities: the class, the
file, the key of the entry it is about and its locus (inside a block the mutation adds or changes
whose key is that key, or absent from the file), each as often as the case declares it. Every other
outcome is a divergence, which is a lint defect: each one
found is fixed and pinned by a fixture of this directory. A lint without structured input errors is
``unverified``; the run fails on an unverified case as on a divergence. Every file the lint names
keeps its addon: a file of another addon is never one of the case's, whatever its path inside it, and
neither is a path that names no addon (``i18n/es.po``).

``--lint`` compares another round's checker: it reads its own field kinds record (the one committed
beside it, or ``--lint-kinds``), and is asked for the structured cause and view where its
``lint_catalogues`` takes them. Before any count, the untouched catalogues of each addon and one
control of each kind (a reader failure, a policy finding) must give their exit codes; a checker
that fails on its own record or configuration is a ``setup failure`` (exit 3), never a verdict on
the catalogues, and so is a missing or unreadable external input (the checker, its record, which must
be an object with ``fields`` and ``depends``, and Odoo's readers), before the preflight.

The kind of each field is the chain of the field kinds record up to the addons the mutated addon
depends on, for the oracle and for the expectations of the classes ``field-unindexed`` (a field no
source defines), ``field-extension`` (``hr.job,description``, which ``website_hr_recruitment``
makes translatable, with and without that addon as a dependency) and ``field-history`` (probe fields
``catalogue_probe_override`` makes translatable, or gives another type, before
``catalogue_probe_relabel``, a dependency, redefines them without ``translate``: with and without the
first as a dependency).

The record and these expectations see only modules that define a field in the chain or the related
path. A module outside the dependencies that changes a model structure through ``_inherit`` (a mixin)
or ``_inherits`` (delegation) is a declared limit: neither the lint nor the current Odoo
jobs guarantee that case, and nothing here models it.
"""

import argparse
import ast
import hashlib
import importlib.util
import inspect
import json
import random
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
sys.path.insert(0, str(HERE))

import native_oracle  # noqa: E402

from pre_commit_vauxoo.hooks import check_catalogues as lint  # noqa: E402

SEED = 20261219
# Each mutation declares the policy findings it means (``accept(findings=...)``): the rules beyond
# Odoo's readers that the lint also enforces on purpose.
IDENTITY = "i18n/identity_terms.json"
UNINDEXED = "unindexed field"
EXTENSION = ("hr.job", "description", "website_hr_recruitment")  # a field an extension makes translatable
# A field a module outside the dependencies makes translatable before a later module of them redefines it
# without translate (catalogue_probe_override, then catalogue_probe_relabel, both on catalogue_probe_base).
HISTORY = ("catalogue.probe.title", "name", "catalogue_probe_override", ("catalogue_probe_relabel",))
# The same with the kind kept and the type changed (Char, then Text): the review of r11.
RETYPED = ("catalogue.probe.title", "summary", "catalogue_probe_override", ("catalogue_probe_relabel",))


def blocks(text):
    """The entries of a catalogue as the exporter writes them: blocks of lines between blank lines."""
    return [block.split("\n") for block in text.rstrip("\n").split("\n\n")]


def join(parts):
    return "\n\n".join("\n".join(lines) for lines in parts) + "\n"


def msgid_index(lines):
    return next((i for i, line in enumerate(lines) if line.startswith("msgid ")), None)


def msgstr_index(lines):
    return next((i for i, line in enumerate(lines) if line.startswith("msgstr ")), None)


def entry_key(lines):
    """The msgid line and the msgctxt line (or None) of a block, the text that identifies it."""
    i = msgid_index(lines)
    ctx = next((line for line in lines[:i] if line.startswith("msgctxt ")), None) if i is not None else None
    return (lines[i] if i is not None else None), ctx


def active(parts):
    """Indices of the active entry blocks (not the header, not obsolete, single-line msgid)."""
    return [
        i
        for i, lines in enumerate(parts)
        if i
        and msgid_index(lines) is not None
        and lines[msgid_index(lines)] != 'msgid ""'
        and not lines[-1].startswith("#~")
    ]


def find(parts, key):
    return next(
        (i for i, lines in enumerate(parts) if i and entry_key(lines) == key and not lines[-1].startswith("#~")), None
    )


def obsolete_of(lines, msgstr=None):
    """The block as an obsolete entry (``#~``), with another ``msgstr`` if given."""
    body = [line for line in lines if not line.startswith("#")]
    if msgstr is not None:
        body = [*body[: msgstr_index(body)], f"msgstr {json.dumps(msgstr, ensure_ascii=False)}"]
    return [f"#~ {line}" for line in body]


def msgstr_value(lines):
    """The msgstr of a one-line ``msgstr "..."`` (JSON and gettext agree on its escapes here), else ''."""
    line = lines[msgstr_index(lines)][7:]
    try:
        return json.loads(line)
    except ValueError:
        return ""


def with_msgstr(lines, value):
    i = msgstr_index(lines)
    return [*lines[:i], f"msgstr {json.dumps(value, ensure_ascii=False)}"]


class Addon:
    """One addon of the repository copied alone, with its catalogues as texts."""

    def __init__(self, name, root, config, kinds=None):
        self.name = name
        self.root = root
        shutil.copytree(lint.REPO / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
        self.extra = [name] if name in config["i18n_extra"] else []
        own = {
            "languages": config["languages"],
            "i18n_extra": self.extra,
            "composed_only": [rec for rec in config["composed_only"] if rec["module"] == name],
        }
        (root / ".gitlab").mkdir()
        (root / lint.CATALOGUE_CONFIG).write_text(json.dumps(own), encoding="utf-8")
        # The checker reads its own field kinds record: another round's checker, the one committed with it.
        shutil.copyfile(kinds or lint.REPO / lint.FIELD_KINDS, root / lint.FIELD_KINDS)
        self.languages = config["languages"]
        self.files = {
            path.relative_to(root / name).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted((root / name).glob("i18n*/*.po*"))
        }
        self.pot = f"i18n/{name}.pot"
        self.record_path = lint.REPO / lint.FIELD_KINDS
        self.record = json.loads(self.record_path.read_text(encoding="utf-8"))
        self.manifests = {
            path.parent.name: ast.literal_eval(path.read_text(encoding="utf-8")).get("depends", [])
            for path in lint.REPO.glob("*/__manifest__.py")
        }

    def kinds(self, files):
        """The field kinds Odoo gives this addon: the chains of the record up to the addons it depends on."""
        manifest = files.get("__manifest__.py")
        depends = ast.literal_eval(manifest).get("depends", []) if manifest else self.manifests[self.name]
        loaded = native_oracle.loaded_addons(self.name, depends, path=self.record_path, manifests=self.manifests)
        return native_oracle.field_kinds(path=self.record_path, loaded=loaded)

    def po_path(self, lang, extra=False):
        return f"i18n_extra/{lang}.po" if extra else f"i18n/{lang}.po"

    def loaded_languages(self, files):
        """The languages whose module load is compared: the configured ones, then each a ``.po`` is named after."""
        found = {Path(path).stem for path in files if path.endswith(".po")}
        return [*self.languages, *sorted(found - set(self.languages))]


class Pick:
    """One active es.po entry picked for mutation, with the same key in the .pot and fr.po."""

    def __init__(self, addon, parts, index):
        self.addon, self.parts, self.index = addon, parts, index
        self.es_po, self.fr_po, self.pot = addon.po_path("es"), addon.po_path("fr"), addon.pot
        self.block = parts[self.es_po][index]
        key = entry_key(self.block)
        self.label = key[0][:50]
        # The entry's identity as the lint names it (``lint.Finding.key``), and the same with the synthetic context.
        self.key = block_entry(self.block)[0]
        self.context_key = ("Synthetic context", self.key[1])
        self.value = msgstr_value(self.block)
        # an entry without msgstr, which Odoo does not load
        self.empty = not self.value and len(self.block) == msgstr_index(self.block) + 1
        self.in_pot = find(parts[self.pot], key)
        self.in_fr = find(parts[self.fr_po], key)
        self.extra_es = addon.po_path("es", extra=True)
        self.in_extra = find(parts[self.extra_es], key) if addon.extra else None

    def edited(self, lines):
        """es.po with the picked block replaced by ``lines``, a new msgstr, and what that change means.

        A valid change, unless i18n_extra/es.po gives the same key, which Odoo reads after it: then the
        two files give one destination two values (``variant``: the new msgstr in i18n_extra instead).
        """
        if self.in_extra is None:
            return self.es_with(lines), accept(edit=True)
        extra = self.parts[self.extra_es]
        moved = [*extra[self.in_extra][: msgstr_index(extra[self.in_extra])], lines[msgstr_index(lines)]]
        variant = {self.extra_es: join([*extra[: self.in_extra], moved, *extra[self.in_extra + 1 :]])}
        return self.es_with(lines), ambiguous(variant, self.es_po, self.extra_es)

    def identity_moved(self):
        """The findings of an identity term (empty msgstr) given a context in the .pot, es.po and fr.po.

        One ``IDENTITY-STALE`` per language whose identity term the key was: Spanish, and French where its
        msgstr is empty too (the clean tree lists every empty msgstr as an identity term).
        """
        if not self.empty:
            return []
        french = sorted(self.fr_empty())
        return (
            [("IDENTITY-STALE", IDENTITY, self.key), ("KEY-EMPTY", self.es_po, self.context_key)]
            + [("IDENTITY-STALE", IDENTITY, self.key)] * len(french)
            + french
        )

    def context_copy(self, other):
        """The findings of a second context of an identity term: its copies are no identity terms."""
        if not self.empty:
            return set()
        return self.fr_empty() | (set() if other else {("KEY-EMPTY", self.es_po, self.context_key)})

    def fr_empty(self):
        """KEY-EMPTY of fr.po's copy with the synthetic context where the key is an identity term in French too."""
        if self.in_fr is None or msgstr_value(self.parts[self.fr_po][self.in_fr]):
            return set()
        return {("KEY-EMPTY", self.fr_po, self.context_key)}

    def es_with(self, lines):
        """es.po with the picked block replaced by ``lines``."""
        entries = self.parts[self.es_po]
        return {self.es_po: join([*entries[: self.index], lines, *entries[self.index + 1 :]])}

    def with_two(self, first, second):
        """es.po with the picked block replaced by ``first`` and ``second`` appended at its end."""
        entries = self.parts[self.es_po]
        return {self.es_po: join([*entries[: self.index], first, *entries[self.index + 1 :], second])}

    def appended(self, path, lines):
        return {path: join([*self.parts[path], lines])}


def with_context(lines):
    index = msgid_index(lines)
    kept = [line for line in lines[:index] if not line.startswith("msgctxt ")]
    return [*kept, 'msgctxt "Synthetic context"', *lines[index:]]


def accept(edit=False, findings=()):
    """Odoo keeps what the entries say: the lint reads it as Odoo does, with exactly ``findings``.

    ``findings`` are the (code, path in the addon) of the static policy the mutation breaks on purpose
    (``POLICY``); the lint exits 1 with exactly those, or 0 where there are none.
    """
    return {"accept": True, "edit": edit, "findings": list(findings)}


def reject(cause, *where):
    """The mutation makes Odoo fail, drop or change what the entries say: input error ``cause`` at one of ``where``."""
    return {"reject": cause, "where": set(where)}


def unless_inert(canonical, cause, *where, findings=()):
    """``reject`` where Odoo keeps something else than from ``canonical`` (the same intent, stated cleanly),
    else ``accept`` with ``findings``."""
    return {"canonical": canonical, "reject": cause, "where": set(where), "findings": list(findings)}


def ambiguous(variant, *where, findings=()):
    """Two entries give one destination different values; ambiguous only where Odoo's result depends on their order.

    ``variant`` holds the same entries with their values swapped: where Odoo keeps from it what it keeps
    from the case, the order does not matter and the lint must read the case as Odoo does.
    """
    return {"variant": variant, "reject": "AMBIGUOUS", "where": set(where), "findings": list(findings)}


def merge_mutations(pick):
    """Obsolete and active entries of one key, which polib's merge pairs."""
    parts, block, pot, at_pot = pick.parts, pick.block, pick.pot, pick.in_pot
    base = pick.addon.files
    for name, msgstr in (("same", None), ("empty", ""), ("other", "Valor sintético distinto")):
        yield (
            "obsolete-twin-po",
            f"es.po + obsolete twin ({name})",
            pick.appended(pick.es_po, obsolete_of(block, msgstr)),
            unless_inert(base, "NATIVE-DIFF", pick.es_po),
        )
    if at_pot is not None:
        twin = obsolete_of(parts[pot][at_pot])
        where = (pot, pick.es_po, pick.fr_po)
        yield (
            "obsolete-twin-pot",
            ".pot + obsolete twin",
            pick.appended(pot, twin),
            unless_inert(base, "NATIVE-DIFF", *where),
        )
        before = [*parts[pot][:at_pot], twin, *parts[pot][at_pot:]]
        yield (
            "obsolete-twin-pot",
            ".pot obsolete twin before the entry",
            {pot: join(before)},
            unless_inert(base, "NATIVE-DIFF", *where),
        )
    retired = ['#~ msgid "Synthetic retired"', '#~ msgstr "Retirado"']
    yield "obsolete-other", "es.po + obsolete other key", pick.appended(pick.es_po, retired), unless_inert(base, None)
    removed = {pick.es_po: join([*parts[pick.es_po][: pick.index], *parts[pick.es_po][pick.index + 1 :]])}
    yield (
        "obsolete-made",
        "es.po entry made obsolete",
        pick.es_with(obsolete_of(block)),
        unless_inert({**base, **removed}, "NATIVE-DIFF", pick.es_po, findings={("KEY-MISSING", pick.es_po, pick.key)}),
    )


def context_mutations(pick):
    """A msgctxt on one side, on every side, or a second context of the key."""
    parts, block, pot, fr = pick.parts, pick.block, pick.pot, pick.fr_po
    at_pot, at_fr = pick.in_pot, pick.in_fr
    moved = {("KEY-EXTRA", pick.es_po, pick.context_key), ("KEY-MISSING", pick.es_po, pick.key)}
    yield "msgctxt", "msgctxt in es.po only", pick.es_with(with_context(block)), accept(findings=moved)
    if at_pot is None or at_fr is None:
        return
    yield (
        "msgctxt",
        "msgctxt in .pot, es.po and fr.po",
        {
            pot: join([*parts[pot][:at_pot], with_context(parts[pot][at_pot]), *parts[pot][at_pot + 1 :]]),
            **pick.es_with(with_context(block)),
            fr: join([*parts[fr][:at_fr], with_context(parts[fr][at_fr]), *parts[fr][at_fr + 1 :]]),
        },
        accept(edit=True, findings=pick.identity_moved()),
    )

    def second_context(first, second):
        return {
            **pick.appended(pot, with_context(parts[pot][at_pot])),
            **pick.with_two(with_msgstr(block, first), with_context(with_msgstr(block, second))),
            **pick.appended(fr, with_context(parts[fr][at_fr])),
        }

    for name, other in (("same value", pick.value), ("other value", pick.value + " (variante)")):
        yield (
            "msgctxt-variant",
            f"a second context of the key everywhere ({name})",
            second_context(pick.value, other),
            ambiguous(second_context(other, pick.value), pick.es_po, findings=pick.context_copy(other)),
        )


def text_mutations(pick):
    """Order, repetition, escapes and spacing of the picked es.po entry."""
    parts, block, index = pick.parts, pick.block, pick.index
    if index + 1 < len(parts[pick.es_po]):
        swapped = [*parts[pick.es_po]]
        swapped[index], swapped[index + 1] = swapped[index + 1], swapped[index]
        yield "order", "swapped with the next es.po block", {pick.es_po: join(swapped)}, accept(edit=True)
    for name, other in (("same value", pick.value), ("other value", pick.value + " (duplicado)")):
        yield (
            "duplicate",
            f"es.po entry repeated ({name})",
            pick.with_two(block, with_msgstr(block, other)),
            ambiguous(
                pick.with_two(with_msgstr(block, other), with_msgstr(block, pick.value)),
                pick.es_po,
                findings={("IDENTITY-NOT-EMPTY", pick.es_po, pick.key)} if pick.empty and other else (),
            ),
        )
    at_msgstr, at_msgid = msgstr_index(block), msgid_index(block)
    if block[at_msgstr] != 'msgstr ""' and len(block) == at_msgstr + 1:
        for escape in ("\\v", "\\b", "\\f", "\\t", '\\"', "\\\\", "\\n"):
            changed = [*block[:at_msgstr], block[at_msgstr][:-1] + escape + '"']
            yield "escape", f"{escape} appended to the es.po msgstr", *pick.edited(changed)
    # Spacing means nothing to the entries: where a reader of Odoo keeps something else from it (the module
    # metadata reader cuts entries at blank lines), that reading differs from the entries.
    inert = unless_inert(pick.addon.files, "NATIVE-DIFF", pick.es_po)
    blank = [*block[:at_msgstr], "", *block[at_msgstr:]]
    yield "spacing", "blank line between msgid and msgstr in es.po", pick.es_with(blank), inert
    keyword = [*block[:at_msgid], block[at_msgid].replace("msgid ", "msgid  ", 1), *block[at_msgid + 1 :]]
    yield "spacing", "two spaces after the msgid keyword in es.po", pick.es_with(keyword), inert
    spaced = [line.replace("#. ", "#.  ", 1) if line.startswith("#. ") else line for line in block]
    yield "spacing", "two spaces after #. in es.po", pick.es_with(spaced), inert


LOADED = re.compile(r"(?:model|model_terms):[\w.]+,\w+:\w+\.\S+|code:[\w/.]+:\d+")


def loads_something(lines):
    """Whether a block keeps an occurrence Odoo's reader loads (a record one, or a code one with its line)."""
    return any(LOADED.fullmatch(ref) for line in lines if line.startswith("#: ") for ref in line[3:].split())


def occurrence_mutations(pick):
    """Occurrence lines and the odoo-python/odoo-javascript markers of the picked es.po entry."""
    block, name = pick.block, pick.addon.name
    refs = [number for number, line in enumerate(block) if line.startswith("#: ")]
    if refs:
        first = refs[0]
        kept = [*block[:first], *block[first + 1 :]]
        drift = {("REF-DRIFT", pick.es_po, pick.key)}
        expect = accept(findings=drift) if pick.empty or loads_something(kept) else reject("NO-OCCURRENCE", pick.es_po)
        yield "occurrence", "first #: line removed in es.po", pick.es_with(kept), expect
        no_refs = [line for line in block if not line.startswith("#: ")]
        expect = accept(findings=drift) if pick.empty else reject("NO-OCCURRENCE", pick.es_po)
        yield "occurrence", "every #: line removed in es.po", pick.es_with(no_refs), expect
        for extra_ref in (
            f"code:addons/{name}/models/synthetic.py:bad",
            f"code:addons/{name}/static/src/synthetic.js",
            "selection:res.partner,type",
            "synthetic:unknown",
        ):
            added = [*block[: first + 1], f"#: {extra_ref}", *block[first + 1 :]]
            yield "occurrence", f"'#: {extra_ref}' added in es.po", pick.es_with(added), accept()
        malformed = [f"#~ #: code:addons/{name}/README.rst:bad", *block]
        yield "occurrence", "'#~ #:' malformed code line before the es.po entry", pick.es_with(malformed), accept()
    needs = needed_markers(block)
    unmarked = [line for line in block if line not in ("#. odoo-python", "#. odoo-javascript")]
    marker = {("MARKER", pick.es_po, pick.key)}
    yield (
        "marker",
        "odoo-python and odoo-javascript comments removed in es.po",
        pick.es_with(unmarked),
        accept(findings=marker if needs else ()),
    )
    yield (
        "marker",
        "odoo-javascript comment added in es.po",
        pick.es_with([block[0], "#. odoo-javascript", *block[1:]]),
        accept(findings=() if "odoo-javascript" in needs else marker),
    )


def needed_markers(lines):
    """The loader comment each ``code:`` occurrence needs, a Python file or a static asset."""
    needs = set()
    for line in lines:
        for ref in line[3:].split() if line.startswith("#: ") else ():
            path = ref[5:].rsplit(":", 1)[0] if ref.startswith("code:") else ""
            if path.endswith(".py"):
                needs.add("odoo-python")
            elif "/static/" in path:
                needs.add("odoo-javascript")
    return needs


def regional_mutations(pick):
    """Optional catalogues Odoo loads for a configured language: es_419 (a base of es) and es_CR (a region)."""
    addon, block = pick.addon, pick.block
    directory = "i18n_extra" if addon.extra else "i18n"

    def catalogue(lang, entry):
        header = [
            f'"Language: {lang}\\n"' if line.startswith('"Language:') else line for line in pick.parts[pick.es_po][0]
        ]
        return join([header, entry])

    for lang, value in (
        ("es_419", pick.value),
        ("es_419", f"{pick.value} (regional)"),
        ("es_CR", f"{pick.value} (CR)"),
    ):
        path = f"{directory}/{lang}.po"
        what = f"{path} with the entry ({'same value' if value == pick.value else 'another value'})"
        yield "regional", what, {path: catalogue(lang, with_msgstr(block, value))}, accept(edit=True)
    path = f"{directory}/es_419.po"
    bad = [block[0], f"#: code:addons/{addon.name}/README.rst:bad"]
    bad += [line for line in block[1:] if not line.startswith("#: ")]
    yield (
        "regional",
        f"{path} with a malformed code occurrence",
        {path: catalogue("es_419", bad)},
        reject("READER", path),
    )


def flip(line):
    """An occurrence line with each record prefix turned into the other one."""
    return re.sub(
        r"\b(model_terms|model):", lambda m: "model:" if m.group(1) == "model_terms" else "model_terms:", line
    )


def field_kind_mutations(pick):
    """The prefix of a record occurrence against the field's definition, live and in obsolete entries."""
    parts, block, pot, fr, base = pick.parts, pick.block, pick.pot, pick.fr_po, pick.addon.files
    record = next((line for line in block if line.startswith("#: model")), None)
    if record is None or pick.empty:
        return
    flipped = [flip(line) if line == record else line for line in block]
    yield "field-kind", "record prefix flipped in es.po", pick.es_with(flipped), reject("FIELD-KIND", pick.es_po)
    if pick.in_pot is not None and pick.in_fr is not None:
        at_pot, at_fr = pick.in_pot, pick.in_fr
        everywhere = {
            pot: join([*parts[pot][:at_pot], [flip(line) for line in parts[pot][at_pot]], *parts[pot][at_pot + 1 :]]),
            **pick.es_with([flip(line) for line in block]),
            fr: join([*parts[fr][:at_fr], [flip(line) for line in parts[fr][at_fr]], *parts[fr][at_fr + 1 :]]),
        }
        yield (
            "field-kind",
            "record prefixes flipped in .pot, es.po and fr.po",
            everywhere,
            reject("FIELD-KIND", pot, pick.es_po, fr),
        )
    module = [line for line in block if line.startswith("#. module:")]
    hint = [*module, flip(record), '#~ msgid "Synthetic retired"', '#~ msgstr "Retirado"']
    yield (
        "obsolete-prefix",
        "es.po + obsolete other key naming the field with the other prefix",
        pick.appended(pick.es_po, hint),
        unless_inert(base, None),
    )
    if pick.in_pot is not None:
        twin = obsolete_of(block, "Valor sintético distinto")
        yield (
            "obsolete-prefix",
            "es.po + stale obsolete twin + the other prefix in an obsolete entry",
            {pick.es_po: join([*parts[pick.es_po], twin, hint])},
            unless_inert(base, "NATIVE-DIFF", pick.es_po),
        )


def manifest_mutations(addon, parts):
    """The first module metadata entry of es.po: a blank line inside it, and a second value."""
    es = addon.po_path("es")
    for index in active(parts[es]):
        block = parts[es][index]
        if any(line.startswith("#: model:ir.module.module,") for line in block):
            at_msgstr = msgstr_index(block)
            label = block[msgid_index(block)][:50]
            blank = [*parts[es][:index], [*block[:at_msgstr], "", *block[at_msgstr:]], *parts[es][index + 1 :]]
            yield (
                "manifest",
                f"{label}: blank line before msgstr in es.po",
                {es: join(blank)},
                unless_inert(addon.files, "NATIVE-DIFF", es),
            )
            value = msgstr_value(block)

            def twice(first, second, block=block, index=index):
                entries = [*parts[es][:index], with_msgstr(block, first), *parts[es][index + 1 :]]
                return {es: join([*entries, with_msgstr(block, second)])}

            yield (
                "manifest",
                f"{label}: es.po entry repeated with another msgstr",
                twice(value, "Otro resumen"),
                ambiguous(
                    {**addon.files, **twice("Otro resumen", value)},
                    es,
                    findings=() if value else {("IDENTITY-NOT-EMPTY", es, block_entry(block)[0])},
                ),
            )
            return


def unindexed_mutations(pick):
    """A record occurrence renamed to a field no source defines, so the field kinds record lacks it."""
    parts, block, pot, fr = pick.parts, pick.block, pick.pot, pick.fr_po
    record = next((line for line in block if line.startswith("#: model")), None)
    if record is None or pick.empty:
        return

    def renamed(lines):
        return [re.sub(r"\b((?:model|model_terms):[\w.]+,)(\w+):", r"\1x_unindexed_\2:", line) for line in lines]

    yield (
        "field-unindexed",
        "record field renamed in es.po",
        pick.es_with(renamed(block)),
        reject("FIELD-KIND", pick.es_po),
    )
    if pick.in_pot is not None and pick.in_fr is not None:
        at_pot, at_fr = pick.in_pot, pick.in_fr
        everywhere = {
            pot: join([*parts[pot][:at_pot], renamed(parts[pot][at_pot]), *parts[pot][at_pot + 1 :]]),
            **pick.es_with(renamed(block)),
            fr: join([*parts[fr][:at_fr], renamed(parts[fr][at_fr]), *parts[fr][at_fr + 1 :]]),
        }
        yield (
            "field-unindexed",
            "record field renamed alike in .pot, es.po and fr.po (a unanimous prefix)",
            everywhere,
            reject("FIELD-KIND", pot, pick.es_po, fr),
        )


def extension_mutations(addon, parts, record, manifests, shape=EXTENSION, kind_of_case="field-extension"):
    """A field an extension makes translatable (``EXTENSION``), with and without the extension as a dependency.

    The kind the expectation uses is the chain of the record up to the dependencies of the addon (Odoo
    has loaded them when it loads the addon's terms); an addon of the chain outside them that changes
    the kind makes the result depend on what else is installed: a declared input error. ``HISTORY``
    (class ``field-history``) adds a later module of the chain to the dependencies first: without the
    extension, the kind the record holds for it may be inherited from the extension, which the record
    holds no history without (the oracle's ``unheld_history``, written apart from the lint's
    ``history_gap``), a declared conservative input error too.
    """
    model, field, extension, also = (*shape, ())[:4]
    chain = record["fields"][f"{model},{field}"]
    pot, es, fr = addon.pot, addon.po_path("es"), addon.po_path("fr")
    manifest = ast.literal_eval((lint.REPO / addon.name / "__manifest__.py").read_text(encoding="utf-8"))
    own = [*manifest.get("depends", []), *also]
    for depends in (own, [*own, extension]):
        changes = {}
        if depends != manifest.get("depends", []):
            changes["__manifest__.py"] = repr({**manifest, "depends": depends}) + "\n"
        loaded = native_oracle.loaded_addons(addon.name, depends, path=addon.record_path, manifests=manifests)
        inside = [kind for name, kind in chain if name in loaded]
        kind = inside[-1] if inside else None
        moving = native_oracle.unheld_history(chain, loaded) or any(
            name not in loaded and other != kind for name, other in chain
        )
        for prefix in ("model_terms", "model"):

            def entry(value, prefix=prefix):
                return [
                    f"#. module: {addon.name}",
                    f"#: {prefix}:{model},{field}:{addon.name}.synthetic_job",
                    'msgid "Synthetic job summary"',
                    f"msgstr {json.dumps(value, ensure_ascii=False)}",
                ]

            files = {
                **changes,
                pot: join([*parts[pot], entry("")]),
                es: join([*parts[es], entry("Resumen sintético")]),
                fr: join([*parts[fr], entry("Résumé synthétique")]),
            }
            with_extension = "with" if extension in depends else "without"
            what = f"{prefix}:{model},{field} added, {with_extension} {extension} in the depends"
            if also:
                what += f" (with {', '.join(also)})"
            if not moving and kind == prefix:
                expect = accept(edit=True)
            else:
                expect = reject("FIELD-KIND", pot, es, fr)
            yield kind_of_case, what, files, expect


def cases_of(pick, generate, files):
    return [
        (kind, f"{pick.label}: {what}", {**files, **changes}, pick.empty, {**expect, "changed": set(changes)})
        for kind, what, changes, expect in generate(pick)
    ]


def combined_mutations(pick):
    """The merge and field-kind mutations again, with a valid regional catalogue that overrides the entry."""
    regional = list(regional_mutations(pick))[1][2]
    (regional_path,) = regional
    for generate in (merge_mutations, field_kind_mutations):
        for _kind, what, changes, expect in generate(pick):
            expect = dict(expect)
            for key in ("canonical", "variant"):
                if key in expect:
                    expect[key] = {**expect[key], **regional}
            # A .pot is merged with every .po beside it: the regional one too reads a twin added to it.
            beside = {
                path
                for path in regional
                if any(
                    Path(path).parent == Path(where).parent and where.endswith(".pot")
                    for where in expect.get("where", ())
                )
            }
            if beside:
                expect["where"] |= beside
            yield "combined", f"{what}, and {regional_path} overriding it", {**changes, **regional}, expect


def mutations(addon, rng, per_class):
    """(class, description, {path in the addon: text}, untranslated, expectation) of the mutations of one addon."""
    files = addon.files
    parts = {path: blocks(text) for path, text in files.items()}
    es = parts[addon.po_path("es")]
    picks = active(es)
    rng.shuffle(picks)
    cases = []
    for index in picks[:per_class]:
        pick = Pick(addon, parts, index)
        for generate in (merge_mutations, context_mutations, text_mutations, occurrence_mutations, regional_mutations):
            cases.extend(cases_of(pick, generate, files))
    records = [index for index in picks if any(line.startswith("#: model") for line in es[index])]
    for index in records[:per_class]:
        cases.extend(cases_of(Pick(addon, parts, index), field_kind_mutations, files))
    for index in records[:per_class]:
        cases.extend(cases_of(Pick(addon, parts, index), unindexed_mutations, files))
    for index in records[:1]:
        cases.extend(cases_of(Pick(addon, parts, index), combined_mutations, files))
    cases.extend(
        (kind, what, {**files, **changes}, False, {**expect, "changed": set(changes)})
        for kind, what, changes, expect in extension_mutations(addon, parts, addon.record, addon.manifests)
    )
    cases.extend(
        (kind, what, {**files, **changes}, False, {**expect, "changed": set(changes)})
        for shape in (HISTORY, RETYPED)
        for kind, what, changes, expect in extension_mutations(
            addon, parts, addon.record, addon.manifests, shape, "field-history"
        )
    )
    cases.extend(
        (kind, what, {**files, **changes}, False, {**expect, "changed": set(changes)})
        for kind, what, changes, expect in manifest_mutations(addon, parts)
    )
    if addon.extra:
        cases.extend(extra_mutations(addon, parts, rng, per_class))
    for _kind, _what, case_files, _empty, expect in cases:
        for key in ("canonical", "variant"):
            if expect.get(key) is not None:
                expect[key] = {**files, **expect[key]}
        expect["files"] = case_files
        expect["witness"] = witness(files, case_files, expect.get("affects", ()), addon=addon.name)
    return cases


def extra_mutations(addon, parts, rng, per_class):
    """i18n against i18n_extra, and a ``<addon>.pot`` beside i18n_extra."""
    cases = []
    files = addon.files
    xes, xfr, es = addon.po_path("es", extra=True), addon.po_path("fr", extra=True), addon.po_path("es")
    extra_pot = f"i18n_extra/{addon.name}.pot"

    def case(kind, what, changes, expect):
        cases.append((kind, what, {**files, **changes}, False, {**expect, "changed": set(changes)}))

    picks = active(parts[es])
    rng.shuffle(picks)
    for index in picks[:per_class]:
        block = parts[es][index]
        label = block[msgid_index(block)][:50]
        value = msgstr_value(block)
        case(
            "i18n-vs-extra",
            f"{label}: copied to i18n_extra/es.po",
            {xes: join([*parts[xes], block])},
            accept(edit=True),
        )

        def pair(first, second, block=block, index=index):
            entries = [*parts[es][:index], with_msgstr(block, first), *parts[es][index + 1 :]]
            return {es: join(entries), xes: join([*parts[xes], with_msgstr(block, second)])}

        case(
            "i18n-vs-extra",
            f"{label}: copied to i18n_extra/es.po with another msgstr",
            pair(value, "Valor extra"),
            ambiguous(pair("Valor extra", value), es, xes),
        )
    extra_blocks = parts[xes][1:]
    header = [line for line in parts[xes][0] if not line.startswith(('"Language:', '"Plural-Forms:'))]
    pot_blocks = [[*[line for line in lines if not line.startswith("msgstr ")], 'msgstr ""'] for lines in extra_blocks]
    where = (extra_pot, xes, xfr)
    for what, entries in (("every key", pot_blocks), ("the first key", pot_blocks[:1]), ("only its header", [])):
        case(
            "sibling-pot",
            f"i18n_extra pot with {what}",
            {extra_pot: join([header, *entries])},
            {**unless_inert(files, "NATIVE-DIFF", *where), "affects": (xes, xfr)},
        )
    bad = [
        lines[:1]
        + [f"#: code:addons/{addon.name}/README.rst:bad"]
        + [line for line in lines[1:] if not line.startswith("#: ")]
        for lines in pot_blocks[:1]
    ]
    case(
        "sibling-pot",
        "i18n_extra pot with a malformed code occurrence",
        {extra_pot: join([header, *bad, *pot_blocks[1:]])},
        reject("READER", extra_pot),
    )
    for index in range(1, len(parts[xes]))[:per_class]:
        moved = [*parts[xes][:index], *parts[xes][index + 1 :]]
        case("i18n-vs-extra", f"i18n_extra/es.po block {index} removed", {xes: join(moved)}, accept(edit=True))
    case(
        "i18n-vs-extra",
        "i18n_extra/fr.po header only",
        {xfr: join([parts[xfr][0]])},
        accept(findings={("CAT-EMPTY", xfr)}),
    )
    return cases


ENTRY_KEYWORD = re.compile(r"^(?:#~ )?(msgctxt|msgid|msgstr)\s+(\".*\")$")
CONTINUATION = re.compile(r"^(?:#~ )?(\".*\")$")
RECORD_REF = re.compile(r"(model|model_terms):([\w.]+),(\w+):(\w+)\.(\S+)")


def gettext_string(quoted):
    try:
        return json.loads(quoted)
    except ValueError:
        return None


def block_entry(lines):
    """(key, occurrences) of an entry block as written, active or obsolete, without polib (it may be malformed)."""
    fields, current, refs = {}, None, []
    for line in lines:
        if line.startswith(("#: ", "#~ #: ")):
            refs.extend(line.split(": ", 1)[1].split())
            continue
        keyword = ENTRY_KEYWORD.match(line)
        if keyword:
            current = keyword.group(1)
            fields[current] = gettext_string(keyword.group(2)) or ""
            continue
        more = CONTINUATION.match(line)
        if more and current:
            fields[current] += gettext_string(more.group(1)) or ""
    if "msgid" not in fields:
        return None, refs
    return (fields.get("msgctxt", ""), fields["msgid"]), refs


def destinations(key, refs):
    """The structured destinations (``lint.InputError.destination``) an entry with ``refs`` writes.

    A ``model_terms`` occurrence writes the term of its ``src`` (the msgid) in the record field, so a
    term of the same XMLID is another destination (``lint.record_destination``).
    """
    found = set()
    for ref in refs:
        record = RECORD_REF.fullmatch(ref)
        if record:
            kind, model, field, module, xmlid = record.groups()
            found.add(f"{model},{field}:{module}.{xmlid}" + (f"|{key[1]}" if kind == "model_terms" and key else ""))
            if model == "ir.module.module":
                found.add(f"manifest:{field}")
        elif ref.startswith("code:") and key:
            found.add(f"code:{key[1]}")
    return found


def witness(original, files, affects=(), *, addon):
    """What a mutation of ``addon`` touches, to check the locus of an input error against: the addon, the keys,
    the destinations and the line spans ({path: [(first, last)]}) of the entry blocks it adds, changes or removes.

    A changed obsolete entry also stands for the destinations of the active entry with its key, which
    polib's merge pairs with it; ``affects`` names the catalogues each of whose entries the mutation
    reaches (a ``.pot`` added beside them, which the merge reads every entry against).
    """
    keys, dests, spans, entries, key_dests = set(), set(), {}, {}, {}
    live = {}
    for text in original.values():
        for lines in blocks(text):
            key, refs = block_entry(lines)
            if key and not lines[-1].startswith("#~"):
                live.setdefault(key, set()).update(destinations(key, refs))
    for path in affects:
        for lines in blocks(files.get(path, "")):
            key, refs = block_entry(lines)
            if key and not lines[-1].startswith("#~"):
                keys.add(key)
                dests |= destinations(key, refs)
                key_dests.setdefault(key, set()).update(destinations(key, refs))
    for path in sorted(set(original) | set(files)):
        before, after = original.get(path, ""), files.get(path, "")
        if before == after:
            continue
        old, new = Counter(map(tuple, blocks(before))), Counter(map(tuple, blocks(after)))
        touched = list((new - old).elements()) + list((old - new).elements())
        for lines in touched:
            key, refs = block_entry(lines)
            if key:
                keys.add(key)
                found = destinations(key, refs) | live.get(key, set())
                key_dests.setdefault(key, set()).update(found)
                dests |= found
            else:
                dests |= destinations(None, refs)
        start = 0
        for lines in blocks(after):
            if tuple(lines) in new - old:
                spans.setdefault(path, []).append((start + 1, start + len(lines)))
                entries.setdefault(path, []).append((start + 1, start + len(lines), block_entry(lines)[0]))
            start += len(lines) + 1
    located = {}
    for path, text in files.items():
        start, key = 0, None
        for lines in blocks(text):
            # A block without msgid (a blank line inside an entry splits it) is still part of the entry before it.
            key = block_entry(lines)[0] or key
            located.setdefault(path, []).append((start + 1, start + len(lines), key))
            start += len(lines) + 1
    return {
        "addon": addon,
        "keys": keys,
        "dests": dests,
        "spans": spans,
        "entries": entries,
        "key_dests": key_dests,
        "located": located,
    }


def entry_at(seen, path, line):
    """The key of the block the mutation adds or changes at ``line`` of ``path``, or None (no such block)."""
    return next(
        (key for first, last, key in seen.get("entries", {}).get(path, ()) if first <= line <= last),
        None,
    )


def block_at(seen, path, line):
    """The key of the block of the mutated ``path`` that holds ``line``, touched or not, or None (no entry there)."""
    return next(
        (key for first, last, key in seen.get("located", {}).get(path, ()) if first <= line <= last),
        None,
    )


def plain_views(views, name):
    return json.loads(json.dumps(views.get(name))) if views.get(name) is not None else None


def resolve(expect, native, base, read):
    """The outcome a case must have, from its expectation and what Odoo keeps (``read(files)``: None where it fails).

    Where Odoo fails, a ``READER`` input error on a mutated file. ``canonical``: the mutation is inert
    where Odoo keeps from it what it keeps from the canonical files, else the expected input error.
    ``variant``: two values of one destination are ambiguous only where swapping them changes what
    Odoo keeps; otherwise the lint must read them as Odoo does.
    """
    changed, kept = expect["changed"], {key: expect[key] for key in ("changed", "witness") if key in expect}
    accepted = {**accept(findings=expect.get("findings", ())), **kept}
    if native is None:
        return {"reject": "READER", "where": changed, **kept}
    if "canonical" in expect and native == (base if expect["canonical"] is None else read(expect["canonical"])):
        return accepted
    if "variant" in expect and read(expect["variant"]) in (native, None):
        return accepted
    return expect


# Input error classes and how their locus is checked: one with a destination names what Odoo writes,
# which must be one the mutation touches; one without (Odoo's reader fails, or drops an entry
# before any destination) names the key of a touched entry, or its line.
DESTINED = {"AMBIGUOUS", "NATIVE-DIFF", "FIELD-KIND"}
LOCATED = {"READER", "NO-OCCURRENCE"}


def classify(native, base, lint_result, expect, empty):
    """The verdict on one case, against its resolved expectation: ``agree`` or what the lint got wrong.

    ``lint_result`` is (exit code, findings, input error, cause, view); ``cause`` is the structured
    input error (``lint.InputError.as_cause``: class, file, line, destination, key), never its
    message. The exit code, the findings (code and file), the class and the locus must be exactly the
    ones the case means; a lint whose input errors carry no structure (``cause`` None) is
    ``unverified``, which fails the run like a divergence. ``empty`` is kept for the callers: an entry
    without msgstr now declares its own policy findings in its expectation.
    """
    del empty
    if "reject" in expect:
        return _rejected(native, lint_result, expect)
    return _accepted(native, base, lint_result, expect)


def _within(path, seen):
    """``path`` relative to the addon of the case (``seen['addon']``), else marked as outside it: a file of another
    addon, one whose path names no addon (``i18n/es.po``) and any file of a case without its addon are never
    one of the case's files, however their path inside an addon reads. The mark keeps the path readable and
    can never equal a path of the case, so the comparison diverges instead of matching an unqualified path."""
    addon = seen.get("addon")
    if path and addon and path.startswith(f"{addon}/"):
        return path[len(addon) + 1 :]
    return f"(outside {addon or 'the case'}) {path}"


def _rejected(native, lint_result, expect):
    """The verdict where the case must be the input error ``expect['reject']`` at one of ``expect['where']``."""
    code, findings, _error, cause, _view = lint_result
    return _reject_problem(native, code, findings, cause, expect) or _locus_problem(cause, expect) or "agree"


def _reject_problem(native, code, findings, cause, expect):
    """What is wrong with the exit code and the class of a case that must be an input error, else None."""
    if (native is not None and expect["reject"] == "READER") or expect["reject"] is None:
        return "divergence: Odoo does not read the case as the mutation means"
    if code != 2:
        return f"false green: expected input error {expect['reject']}, exit {code}"
    if cause is None:
        return "unverified: an input error of a lint without structured causes"
    if findings or cause.get("code") != expect["reject"]:
        return f"wrong cause: expected {expect['reject']}, got {cause.get('code')} and {len(findings)} findings"
    return None


def _locus_problem(cause, expect):
    """What is wrong with the locus of the input error: its destination, its key, else its line, and its file.

    The file must be one the case means. Each part the error gives must be one the mutation touches: a
    destination of an entry it touches (a term of a record field is its own destination), the key of
    such an entry with its line, which must be in an entry of that key of the file (touched or not: a
    live twin of a touched obsolete entry is one), and, where the error names neither, a line inside a
    block it adds or changes. A destination of an entry without its key and line (only the module
    metadata reader writes destinations of no entry) is unverified.
    """
    seen = expect.get("witness", {"keys": set(), "dests": set(), "spans": {}})
    destination, key = cause.get("destination"), cause.get("key")
    path, line = _within(cause.get("file"), seen), cause.get("line")
    problem = None
    if path not in expect["where"]:
        problem = f"wrong place: expected one of {sorted(expect['where'])}, got {cause.get('file')}"
    elif expect["reject"] in DESTINED and destination is not None:
        if destination not in seen["dests"]:
            problem = f"wrong destination: {destination!r}, the mutation touches {sorted(seen['dests'])[:4]}"
    elif expect["reject"] in DESTINED and not expect.get("no_destination"):
        problem = "wrong destination: none given, the class names what Odoo writes"
    if problem is None and key is not None:
        if tuple(key) not in seen["keys"]:
            problem = f"wrong locus: key {key!r} is not one the mutation touches"
        elif destination is not None and destination not in seen.get("key_dests", {}).get(tuple(key), ()):
            problem = f"wrong locus: destination {destination!r} is not one the entry {key!r} writes"
        elif line is None:
            problem = f"unverified: the input error names the entry {key!r} without its line"
        elif block_at(seen, path, line) != tuple(key):
            # The line must be in an entry of that key in the file (a live twin of a touched obsolete
            # entry is one), not in another entry, touched or not.
            problem = f"wrong locus: {path}:{line} is in the entry {block_at(seen, path, line)!r}, not {key!r}"
    elif problem is None and destination is not None and not destination.startswith("manifest:"):
        # Only the module metadata reader writes a destination of no entry: any other names its entry.
        problem = f"unverified: the input error names {destination!r} without the key and line of its entry"
    elif problem is None and destination is None:
        if not any(first <= (line or 0) <= last for first, last in seen["spans"].get(path, ())):
            problem = f"wrong locus: {path}:{line} is in no entry the mutation touches"
    return problem


def expected_identity(declared):
    """(code, path, key, locus) of a finding a case declares: (code, path) or (code, path, key).

    The locus is ``ABSENT`` for a finding about an entry absent from its file (no line), ``ENTRY``
    for one about an entry of a block the mutation adds or changes, and None for a finding about no
    entry (a file); only an entry finding has a key. An entry finding declared without its key is an
    error of the case, not a verdict: no finding of the lint could ever match it.
    """
    code, path, key = (*declared, None)[:3]
    if code not in ENTRY_FINDINGS:
        return code, path, None, None
    if key is None:
        raise ValueError(f"the case declares {code} at {path} without the key of the entry it is about")
    return code, path, tuple(key), ABSENT if code in ABSENT_ENTRY else ENTRY


def finding_identity(finding, seen):
    """(code, path, key, locus) of a finding of the lint, else why it names no entry the mutation touches.

    An entry finding must name its key; its line must be inside a block the mutation adds or changes
    whose key is that same key (``ENTRY``), or absent for a finding about an entry absent from its
    file (``ABSENT``). A finding with a key but no structure for it is from an earlier schema.
    """
    path = _within(finding.path, seen)
    if finding.code not in ENTRY_FINDINGS:
        return finding.code, path, None, None
    if not hasattr(finding, "key"):
        return f"unverified: {finding.code} at {finding.path}: that lint's findings carry no entry (an earlier schema)"
    key, line = finding.key, getattr(finding, "line", None)
    if key is None or (line is None) != (finding.code in ABSENT_ENTRY):
        return f"unverified: {finding.code} at {finding.path} does not name the entry it is about"
    key = tuple(key)
    if line is None:
        return finding.code, path, key, ABSENT
    owner = entry_at(seen, path, line)
    if owner != key:
        where = f"the touched entry {owner!r}" if owner else "no block the mutation touches"
        return f"wrong entry: {finding.code} at {finding.path}:{line} is about {key!r} and in {where}"
    return finding.code, path, key, ENTRY


def _accepted(native, base, lint_result, expect):
    """The verdict where Odoo keeps what the entries say: the lint must read it as Odoo does, with the exact findings.

    The findings are compared as a multiset of entry identities (code, file, key, locus,
    ``expected_identity``), each as often as the case declares it: a finding about one touched entry
    cannot stand for a finding about another, nor two findings about the same entry for findings
    about two.
    """
    del base
    return next(_accepted_problems(native, lint_result, expect), "agree")


def _accepted_problems(native, lint_result, expect):
    """What is wrong with an accepted case, first problem first."""
    code, findings, _error, _cause, view = lint_result
    seen = expect.get("witness", {"keys": set(), "dests": set(), "spans": {}})
    wanted = Counter(expected_identity(item) for item in expect.get("findings", ()))
    if code == 2:
        yield "false red: input error where Odoo keeps what the entries say"
    if view is None:
        yield "unverified: no view of what Odoo keeps (that lint keeps none)"
    if view != native:
        yield "divergence: the lint's view is not what Odoo keeps"
    coarse = Counter(item[:2] for item in wanted.elements())
    got = Counter((finding.code, _within(finding.path, seen)) for finding in findings)
    if got - coarse:
        yield f"false red: findings {sorted((got - coarse).elements())} the case does not mean"
    if coarse - got:
        yield f"false green: findings {sorted((coarse - got).elements())} missing"
    if code != int(bool(wanted)):
        yield f"divergence: exit {code}, the case means {int(bool(wanted))}"
    identities = [finding_identity(finding, seen) for finding in findings]
    yield from (item for item in identities if isinstance(item, str))
    got = Counter(identities)
    if got != wanted:
        yield (
            f"wrong entry: findings {sorted((got - wanted).elements(), key=repr)} instead of "
            f"{sorted((wanted - got).elements(), key=repr)}"
        )


# The policy findings about one entry (``lint.Finding.key``), and those about an entry absent from the
# file they name, which therefore has no line there.
ENTRY_FINDINGS = {
    "MARKER",
    "KEY-FUZZY",
    "KEY-EMPTY",
    "IDENTITY-NOT-EMPTY",
    "REF-DRIFT",
    "KEY-EXTRA",
    "CODE-REF",
    "KEY-MISSING",
    "IDENTITY-STALE",
}
ABSENT_ENTRY = {"KEY-MISSING", "IDENTITY-STALE"}
ENTRY, ABSENT = "entry", "absent"


def run_checker(checker, root, overrides, name):
    """(exit code, findings, input error, cause, view) of ``checker`` on ``overrides``.

    The structured cause and the view are asked of a checker whose ``lint_catalogues`` takes them
    (its signature), and None for one that does not: such a case is unverified, never a guess.
    """
    params = inspect.signature(checker.lint_catalogues).parameters
    views, cause = {}, {}
    kwargs = {key: value for key, value in (("views", views), ("cause", cause)) if key in params}
    code, findings, _stats, error = checker.lint_catalogues(root, overrides, **kwargs)
    return (
        code,
        findings,
        error,
        cause if "cause" in params else None,
        plain_views(views, name) if "views" in params else None,
    )


def setup_failure(checker, code, error):
    """Why the checker failed on its own record or configuration rather than on a catalogue, else None."""
    own = (
        getattr(checker, "FIELD_KINDS", lint.FIELD_KINDS),
        getattr(checker, "CATALOGUE_CONFIG", lint.CATALOGUE_CONFIG),
    )
    if code == 2 and error and error.startswith(own):
        return f"setup failure: {error}"
    return None


def preflight(checker, addon, cases):
    """Why the checker cannot be compared on ``addon``, else None: the untouched catalogues must give exit 0,
    and a control of each kind (an input error Odoo's reader fails on, a policy finding) its exit code."""
    controls = [("untouched catalogues", addon.files, 0)]
    controls += [
        next(
            ((what, files, want) for _kind, what, files, _empty, expect in cases if test(expect)),
            ("no control", None, want),
        )
        for test, want in (
            (lambda expect: expect.get("reject") == "READER", 2),
            (lambda expect: "accept" in expect and expect.get("findings"), 1),
        )
    ]
    for what, files, want in controls:
        if files is None:
            return f"setup failure: {addon.name} has no mutation for a control with exit {want}"
        overrides = {f"{addon.name}/{path}": text for path, text in files.items()}
        overrides.update({f"{addon.name}/{path}": None for path in addon.files if path not in files})
        code, _findings, error, _cause, _view = run_checker(checker, addon.root, overrides, addon.name)
        if setup_failure(checker, code, error) or code != want:
            return f"setup failure: {addon.name} {what}: exit {code}, the control means {want} ({error})"
    return None


class SetupFailure(Exception):
    """An external input of the run (the checker, its field kinds record, Odoo's readers) is missing or unreadable."""


def external_inputs(args):
    """(checker, its field kinds record, the record's sha256, the oracle), else SetupFailure naming the input.

    Every external input is read here, before any preflight or count: a missing or unreadable file, or
    a record that is not a JSON object, is a setup failure, never a verdict on a catalogue.
    """
    checker, kinds = lint, lint.REPO / lint.FIELD_KINDS
    try:
        if args.lint:
            spec = importlib.util.spec_from_file_location("other_lint", args.lint)
            if spec is None:
                raise SetupFailure(f"setup failure: --lint {args.lint}: not a Python file")
            checker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(checker)
            if not callable(getattr(checker, "lint_catalogues", None)):
                raise SetupFailure(f"setup failure: --lint {args.lint}: no lint_catalogues")
            kinds = Path(args.lint_kinds or Path(args.lint).parent / Path(lint.FIELD_KINDS).name)
        data = kinds.read_bytes()
        record = json.loads(data)
        if not isinstance(record, dict) or not all(isinstance(record.get(key), dict) for key in ("fields", "depends")):
            raise SetupFailure(f"setup failure: {kinds}: not a field kinds record (objects 'fields' and 'depends')")
        oracle = native_oracle.Oracle(args.translate_py, args.module_py)
    except (OSError, ValueError, SyntaxError, ImportError, native_oracle.OracleError) as error:
        raise SetupFailure(f"setup failure: {type(error).__name__}: {error}") from error
    return checker, kinds, hashlib.sha256(data).hexdigest(), oracle


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("translate_py")
    parser.add_argument("module_py")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--per-class", type=int, default=4, help="entries picked per addon and mutation class")
    parser.add_argument("--addons", nargs="*", help="limit to these addons")
    parser.add_argument("--report", help="write every case and its verdict to this JSON file")
    parser.add_argument("--lint", help="another checker module to compare (an earlier round)")
    parser.add_argument(
        "--lint-kinds",
        help="the field kinds record that checker reads (default: the record the checker commits beside it)",
    )
    args = parser.parse_args(argv)
    try:
        checker, kinds, digest, oracle = external_inputs(args)
    except SetupFailure as error:
        # Nothing was compared: no count, the exit of a setup failure (1 is a divergence or an unverified case).
        sys.stdout.write(json.dumps({"lint": args.lint or "this checker", "setup": str(error)}, indent=1) + "\n")
        return 3
    rng = random.Random(args.seed)
    source = lint.Source(lint.REPO)
    config = source.json(lint.CATALOGUE_CONFIG)
    names = sorted({path.split("/")[0] for path in source.files if re.fullmatch(r"[^/]+/i18n/[^/]+\.pot", path)})
    report, verdicts, classes = [], Counter(), Counter()
    params = inspect.signature(checker.lint_catalogues).parameters
    summary = {
        "lint": args.lint or "this checker",
        "kinds": {"path": str(kinds), "sha256": digest},
        "api": {"cause": "cause" in params, "views": "views" in params},
        "seed": args.seed,
        "per_class": args.per_class,
    }
    for name in names:
        if args.addons and name not in args.addons:
            continue
        with tempfile.TemporaryDirectory() as directory:
            addon = Addon(name, Path(directory), config, kinds)

            def read(files, addon=addon):
                return native_values(oracle, addon, files)

            base = read(addon.files)
            if base is None:
                sys.exit(f"{name}: Odoo fails on the committed catalogues")
            cases = mutations(addon, rng, args.per_class)
            failure = preflight(checker, addon, cases)
            if failure:
                # No count is taken from a checker that cannot read its own inputs or misses a control.
                sys.stdout.write(json.dumps({**summary, "preflight": failure}, indent=1, ensure_ascii=False) + "\n")
                return 3
            for kind, what, files, empty, expect in cases:
                native = read(files)
                resolved = resolve(expect, native, base, read)
                overrides = {f"{name}/{path}": text for path, text in files.items()}
                overrides.update({f"{name}/{path}": None for path in addon.files if path not in files})
                code, findings, error, cause, view = run_checker(checker, addon.root, overrides, name)
                verdict = setup_failure(checker, code, error) or classify(
                    native, base, (code, findings, error, cause, view), resolved, empty
                )
                verdicts[verdict.split(":")[0]] += 1
                classes[kind] += 1
                report.append({
                    "addon": name,
                    "class": kind,
                    "case": what,
                    "native": (
                        "fails"
                        if native is None
                        else native
                        if native == UNINDEXED
                        else ("as before" if native == base else "changed")
                    ),
                    "expected": "accept" if "accept" in resolved else f"input error {resolved['reject']}",
                    "expected_findings": sorted(
                        ([*expected_identity(item)] for item in resolved.get("findings", ())), key=repr
                    ),
                    "lint": {
                        "rc": code,
                        "findings": sorted(
                            ([f.code, f.path, getattr(f, "key", None), getattr(f, "line", None)] for f in findings),
                            key=repr,
                        ),
                        "cause": cause,
                        "error": error,
                    },
                    "verdict": verdict,
                })
    setup = [case for case in report if case["verdict"].startswith("setup failure")]
    divergences = [case for case in report if not case["verdict"].startswith(("agree", "unverified", "setup failure"))]
    unverified = [case for case in report if case["verdict"].startswith("unverified")]
    summary.update({
        "preflight": "untouched catalogues and controls passed for every addon",
        "cases": len(report),
        "classes": dict(sorted(classes.items())),
        "expected": dict(sorted(Counter(case["expected"] for case in report).items())),
        "verdicts": dict(sorted(verdicts.items())),
        "setup_failures": len(setup),
        "divergences": len(divergences),
        "unverified": len(unverified),
    })
    if args.report:
        Path(args.report).write_text(
            json.dumps({"summary": summary, "cases": report}, indent=1, ensure_ascii=False) + "\n"
        )
    sys.stdout.write(json.dumps(summary, indent=1, ensure_ascii=False) + "\n")
    for case in divergences:
        sys.stdout.write(
            f"DIVERGENCE {case['addon']} [{case['class']}] {case['case']}: {case['verdict']}; lint {case['lint']}\n"
        )
    # A setup failure is not a verdict on the catalogues: the run fails on it apart (exit 3). An
    # unverified case is not a pass: the run fails on it like on a divergence.
    if setup:
        return 3
    return int(bool(divergences or unverified))


def native_values(oracle, addon, files):
    """What Odoo keeps from ``files`` in every reading, or None where it fails; UNINDEXED where a catalogue names a
    field the record lacks, whose kind Odoo would take from a definition the oracle does not have."""
    catalogues = {path: text for path, text in files.items() if "/" in path}
    try:
        outcome = oracle.run(catalogues, addon.name, addon.loaded_languages(files), addon.kinds(files))
    except native_oracle.UnknownField:
        return UNINDEXED
    if native_oracle.fails(outcome):
        return None
    return json.loads(
        json.dumps({
            "module": {
                lang: {n: c["value"] for n, c in consumers.items()} for lang, consumers in outcome["module"].items()
            },
            "files": {
                path: {mode: {n: c["value"] for n, c in consumers.items()} for mode, consumers in modes.items()}
                for path, modes in outcome["files"].items()
            },
        })
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
