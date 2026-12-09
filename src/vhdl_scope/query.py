"""The query commands. Each one fills an Output with compact, grep-style lines."""

from __future__ import annotations

import json
import os
import re
import sqlite3

from . import db
from .core import Index, Inst, Node, QueryError, Sym, like
from .trace import Edge, SearchLimit, Tracer

ROLE_TEXT = {"r": "read", "w": "write", "c": "ctrl", "k": "clock", "p": "port", "x": "use",
             "t": "type"}
ARROW = {"r": "<-", "c": "<?", "k": "<@"}
ARROW_FWD = {"r": "->", "c": "?>", "k": "@>"}


class Output:
    """Collects result lines. Head lines are always printed; rows obey the limit."""

    def __init__(self, limit: int, as_json: bool):
        self.limit, self.as_json = limit, as_json
        self.items: list[tuple[str, str, dict | None]] = []
        self.n_rows = 0
        self.notes: list[str] = []
        self.raw: str | None = None  # a complete document to print as it is

    def head(self, text: str) -> None:
        self.items.append(("head", text, None))

    def row(self, text: str, /, **data) -> None:
        self.n_rows += 1
        if self.limit and self.n_rows > self.limit:
            return
        self.items.append(("row", text, data))

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def full(self) -> bool:
        return bool(self.limit) and self.n_rows >= self.limit

    def render(self) -> str:
        hidden = self.n_rows - self.limit if self.limit and self.n_rows > self.limit else 0
        if self.raw is not None:
            return self.raw
        if self.as_json:
            doc = {"results": [d for kind, _, d in self.items if kind == "row"]}
            if hidden:
                doc["truncated"] = hidden
            if self.notes:
                doc["notes"] = self.notes
            return json.dumps(doc, indent=1)
        lines = [text for _, text, _ in self.items]
        if hidden:
            lines.append(f"... +{hidden} more (raise --limit or narrow the query)")
        lines.extend(self.notes)
        return "\n".join(lines)


# -------------------------------------------------------------------- overview


def status(ix: Index, out: Output) -> None:
    m = ix.meta
    out.head(f"index built {m('built')} by vhdl-scope {m('version')} (GHDL {m('ghdl')})")
    args = m("args")
    out.head(f"cwd: {m('cwd')}")
    if len(args) > 300:
        args = args[:300] + f" ... (+{len(args) - 300} chars)"
    out.head("args: " + args)
    out.head(f"tops: {tops_text(ix)}")
    counts = {t: ix.one(f"SELECT count(*) FROM {t}")[0]
              for t in ("file", "def", "body", "inst", "sym", "proc", "flow", "ref")}
    out.head("files {file}, definitions {def}, elaborated bodies {body}, instances {inst}, "
             "symbols {sym}, processes {proc}, assignments {flow}, references {ref}"
             .format(**counts))
    out.head(f"GHDL diagnostics: {m('errors')} errors, {m('warnings')} warnings "
             f"(see `vhdl-scope diags`)")
    problems = m("load_problems").splitlines()
    if problems:
        out.head(f"INCOMPLETE: could not load {len(problems)} inputs:")
        for p in problems[:10]:
            out.head("  " + p.removeprefix("error: "))
        if len(problems) > 10:
            out.head(f"  ... +{len(problems) - 10} more")
    n_bb = ix.one("SELECT count(*) FROM child WHERE child_body IS NULL")[0]
    if n_bb:
        names = ix.q("SELECT def_name, count(*) FROM child WHERE child_body IS NULL "
                     "GROUP BY def_name ORDER BY 2 DESC LIMIT 8")
        out.head(f"black boxes (unbound components): {n_bb} instantiation sites: "
                 + ", ".join(f"{r[0]} x{r[1]}" for r in names))
    n_bind = ix.one("SELECT count(DISTINCT file_id || ':' || line), count(*) FROM child "
                    "WHERE bind IS NOT NULL")
    if n_bind[1]:
        n_inst = ix.one("SELECT count(*) FROM inst i JOIN child c ON c.id=i.child_id "
                        "WHERE c.bind IS NOT NULL")[0]
        out.head(f"binds: {n_bind[0]} directives created {n_inst} instances "
                 "(see `vhdl-scope binds`)")
    unused = ix.q("SELECT name FROM def d WHERE kind!='package' AND NOT EXISTS "
                  "(SELECT 1 FROM body b WHERE b.def_name=d.name) ORDER BY name")
    if unused:
        out.head(f"not elaborated (outside every top): {len(unused)} definitions, e.g. "
                 + ", ".join(r[0] for r in unused[:6]))
    if int(m("dead_branches", "0")):
        out.head(f"{m('dead_branches')} if-branches left out: their condition is constant in "
                 "that elaboration (a generic), so the code in them does not exist there")
    warns = m("index_warnings")
    if warns:
        out.head(f"index warnings: {len(warns.splitlines())}; first: {warns.splitlines()[0]}")
    stale = db.stale_files(ix.con)
    if stale:
        out.head(f"STALE: sources changed since the build, e.g. {stale[0]}: rebuild")


def tops_text(ix: Index, limit: int = 8) -> str:
    tops = ix.meta("tops").split()
    if not tops:
        return "(none)"
    more = f" (+{len(tops) - limit} more, see `tree --depth 0`)" if len(tops) > limit else ""
    return " ".join(tops[:limit]) + more


def files(ix: Index, out: Output, pattern: str | None) -> None:
    for fid, path in ix.q("SELECT id, path FROM file ORDER BY path"):
        shown = ix.file(fid)
        if pattern and not _glob(pattern, shown) and not _glob(pattern, os.path.basename(path)):
            continue
        defs = ix.q("SELECT name FROM def WHERE file_id=? ORDER BY line", (fid,))
        out.row(shown + ("  " + " ".join(d[0] for d in defs) if defs else ""),
                file=shown, defs=[d[0] for d in defs])


def _glob(pattern: str, text: str) -> bool:
    import fnmatch

    return fnmatch.fnmatchcase(text, pattern) or pattern in text


def diags(ix: Index, out: Output, errors_only: bool, pattern: str | None) -> None:
    where, args = [], []
    if errors_only:
        where.append("severity='error'")
    if pattern:
        where.append("(code LIKE ? OR message LIKE ?)")
        args += [f"%{pattern}%", f"%{pattern}%"]
    sql = "SELECT severity, code, message, file_id, line FROM diag"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY severity='error' DESC, file_id, line"
    for sev, code, msg, fid, line in ix.q(sql, tuple(args)):
        out.row(f"{ix.at(fid, line)}: {sev} [{code}] {msg}",
                file=ix.file(fid), line=line, severity=sev, code=code, message=msg)


# ----------------------------------------------------------------- definitions


def sym_groups(ix: Index, rows) -> list[tuple[Sym, list[Sym]]]:
    """Group body-level symbols that are one declaration in the source."""
    groups: dict[tuple, list[Sym]] = {}
    for r in rows:
        s = r if isinstance(r, Sym) else Sym(*r)
        groups.setdefault((s.file_id, s.line, s.name, s.kind), []).append(s)
    return [(g[0], g) for g in groups.values()]


def owner(ix: Index, s: Sym) -> str:
    b = ix.one("SELECT def_name, kind FROM body WHERE id=?", (s.body_id,))
    if b is None:
        return s.rel
    if b[1] == "package":
        return f"{b[0]}.{s.rel}"
    if b[1] == "unit":
        return s.rel
    return f"{b[0]}.{s.rel}"


def describe_sym(ix: Index, s: Sym, group: list[Sym]) -> str:
    kind = f"{s.dir} port" if s.dir else s.kind
    text = f"{kind} {owner(ix, s)}"
    types = sorted({g.type for g in group if g.type})
    if types:
        text += f"  {types[0]}" + (f" (+{len(types) - 1} other types)" if len(types) > 1 else "")
    values = []
    for g in group:
        if g.value is not None and g.value not in values:
            values.append(g.value)
    if values:
        text += " = " + " | ".join(values[:6]) + (" | ..." if len(values) > 6 else "")
    return text


def lookup_syms(ix: Index, name: str, kinds: str | None = None) -> list[Sym]:
    cond = f" AND s.kind IN {kinds}" if kinds else ""
    if "::" in name:
        pkg, member = name.split("::", 1)
        op, val = like(member)
        rows = ix.q(f"SELECT s.* FROM sym s JOIN body b ON b.id=s.body_id WHERE b.def_name=? "
                    f"AND b.kind IN ('package','unit') AND s.name {op} ?{cond}", (pkg, val))
    elif "." in name:
        got = ix.resolve_abs(name)
        if got and got[1] is not None:
            return [got[1]]
        head, rel = name.split(".", 1)
        op, val = like(rel)
        rows = ix.q(f"SELECT s.* FROM sym s JOIN body b ON b.id=s.body_id WHERE b.def_name=? "
                    f"AND s.rel {op} ?{cond}", (head, val))
    else:
        op, val = like(name)
        rows = ix.q(f"SELECT s.* FROM sym s WHERE s.name {op} ?{cond} ORDER BY s.id LIMIT 5000",
                    (val,))
    return [Sym(*r) for r in rows]


def define(ix: Index, out: Output, name: str) -> None:
    op, val = like(name)
    for n, kind, fid, line, end in ix.q(
            f"SELECT name, kind, file_id, line, end_line FROM def WHERE name {op} ? "
            "ORDER BY name", (val,)):
        n_inst = ix.one("SELECT count(*) FROM inst WHERE def_name=?", (n,))[0]
        n_body = ix.one("SELECT count(*) FROM body WHERE def_name=?", (n,))[0]
        extra = ""
        if kind != "package":
            extra = (f"  ({n_inst} instances, {n_body} elaborations)" if n_inst
                     else "  (not elaborated)")
        out.row(f"{ix.at(fid, line)}: {kind} {n}  lines {line}-{end}{extra}",
                file=ix.file(fid), line=line, kind=kind, name=n, instances=n_inst)
    for s, group in sym_groups(ix, lookup_syms(ix, name)):
        out.row(f"{ix.at(s.file_id, s.line)}: {describe_sym(ix, s, group)}",
                file=ix.file(s.file_id), line=s.line, kind=s.kind, name=owner(ix, s),
                type=s.type, value=s.value)
    for n, fid, line, params, body in ix.q(
            f"SELECT name, file_id, line, params, body FROM macro WHERE name {op} ?", (val,)):
        out.row(f"{ix.at(fid, line)}: macro `{n}{params or ''} {body}".rstrip(),
                file=ix.file(fid), line=line, kind="macro", name=n, body=body)
    if not out.n_rows:
        raise QueryError(f"nothing named '{name}'" + ix.suggest(name))


def refs(ix: Index, out: Output, name: str, role: str | None) -> None:
    seen: set = set()
    typed: set = set()
    lines: set = set()
    syms = lookup_syms(ix, name)
    groups = sym_groups(ix, syms)
    if len(groups) > 1 and "*" not in name:
        out.note(f"note: '{name}' matches {len(groups)} declarations; qualify it as "
                 "entity.name or pkg.name to narrow: "
                 + ", ".join(owner(ix, g[0]) for g in groups[:8])
                 + (" ..." if len(groups) > 8 else ""))
    ids = [s.id for s in syms]
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        marks = ",".join("?" * len(part))
        for fid, line, col, r in ix.q(
                f"SELECT DISTINCT file_id, line, col, role FROM ref WHERE sym_id IN ({marks}) "
                "ORDER BY file_id, line, col", tuple(part)):
            if role and r != role:
                continue
            if (fid, line, col) in seen:
                continue
            seen.add((fid, line, col))
            typed.add((fid, line))
            if (fid, line, r) in lines:
                continue  # several uses on one line: the line is shown once
            lines.add((fid, line, r))
            out.row(f"{ix.at(fid, line)}: {ROLE_TEXT.get(r, r):5} {ix.src(fid, line)}",
                    file=ix.file(fid), line=line, col=col, role=ROLE_TEXT.get(r, r))
    if not role:
        # variables and ports declared with a typedef count as uses of it
        for s, _group in groups:
            if s.kind != "typedef":
                continue
            qual = owner(ix, s)
            pat = re.compile(r"(?<![\w:.$])" + re.escape(qual) + r"(?![\w$])")
            for r in ix.q("SELECT * FROM sym WHERE type LIKE ? AND kind IN ('net','var') "
                          "ORDER BY file_id, line", (f"%{qual}%",)):
                u = Sym(*r)
                if pat.search(u.type or "") and (u.file_id, u.line) not in typed:
                    typed.add((u.file_id, u.line))
                    out.row(f"{ix.at(u.file_id, u.line)}: type  {ix.src(u.file_id, u.line)}",
                            file=ix.file(u.file_id), line=u.line, role="type")
    op, val = like(name)
    if not role:
        sites: dict[tuple, list] = {}
        for dn, rel, bid, cb, fid, line, bind in ix.q(
                f"SELECT c.def_name, c.rel, c.body_id, c.child_body, c.file_id, c.line, c.bind "
                f"FROM child c JOIN body b ON b.id=c.body_id "
                f"WHERE c.def_name {op} ? ORDER BY c.file_id, c.line, b.def_name, c.id", (val,)):
            parent = ix.one("SELECT def_name FROM body WHERE id=?", (bid,))[0]
            sites.setdefault((fid, line, dn, parent, bind), []).append((rel, cb))
        for (fid, line, dn, parent, bind), members in sites.items():
            rel, cb = members[0]
            params = ix.params_text(cb, 4)
            role = "bind " if bind else "inst "
            out.row(f"{ix.at(fid, line)}: {role} {dn} {rel} in {parent}"
                    + (f" (+{len(members) - 1} more from this line)" if len(members) > 1 else "")
                    + (f"  [{params}]" if params else ""),
                    file=ix.file(fid), line=line, role=role.strip(), module=dn, parent=parent,
                    count=len(members))
        for _n, fid, line in ix.q(
                f"SELECT name, file_id, line FROM macro_use WHERE name {op} ? "
                "ORDER BY file_id, line", (val,)):
            out.row(f"{ix.at(fid, line)}: macro {ix.src(fid, line)}",
                    file=ix.file(fid), line=line, role="macro")
    if out.n_rows and any(s.kind not in ("net", "var") for s in syms):
        out.note("note: uses in modules outside the tops and in files outside the build are "
                 "missing: complete the list with a text search if you need every use")
    if not out.n_rows:
        if syms:
            raise QueryError(f"'{name}' is declared but the index holds no references to it "
                             "(code that is not elaborated is not searched: a text search "
                             "covers that)")
        raise QueryError(f"nothing named '{name}'" + ix.suggest(name))


# ------------------------------------------------------------------- hierarchy


def insts(ix: Index, out: Output, name: str) -> None:
    found = ix.find_insts(name)
    if not found:
        bb = ix.q("SELECT body_id, rel, file_id, line FROM child WHERE def_name=? "
                  "AND child_body IS NULL", (name,))
        if bb:
            out.head(f"{name} is a component that is not bound (black box), instantiated at:")
            for bid, rel, fid, line in bb:
                parent = ix.one("SELECT def_name FROM body WHERE id=?", (bid,))[0]
                out.row(f"{ix.at(fid, line)}: {parent}.{rel}", file=ix.file(fid), line=line)
            return
        if ix.one("SELECT 1 FROM def WHERE name=?", (name,)):
            raise QueryError(f"'{name}' is defined but never instantiated under the tops "
                             f"({tops_text(ix)})")
        raise QueryError(f"no instance or entity matches '{name}'")
    bodies = {i.body_id for i in found if i.body_id is not None}
    psets = {tuple((p.name, p.value) for p in ix.params(b)) for b in bodies}
    head = f"{len(found)} instances, {len(bodies)} distinct elaborations"
    if len(psets) != len(bodies):
        head += (f", {len(psets)} distinct parameter sets (elaborations also differ by "
                 "interface bindings and hierarchical references)")
    out.head(head)
    for i in found:
        fid, line, bind = (None, None, None)
        if i.child_id is not None:
            fid, line, bind = ix.one("SELECT file_id, line, bind FROM child WHERE id=?",
                                     (i.child_id,))
        params = ix.params_text(i.body_id)
        where = f"{ix.at(fid, line)}: " if line else ""
        out.row(f"{where}{i.path}  {i.def_name}" + (f"  [{params}]" if params else "")
                + ("  (black box)" if i.body_id is None else "")
                + (f"  (bind {bind})" if bind else ""),
                path=i.path, module=i.def_name, body=i.body_id, file=ix.file(fid), line=line,
                bind=bind,
                params={p.name: p.value for p in ix.params(i.body_id)})


def subtree_size(ix: Index, body_id: int | None, memo: dict) -> int:
    if body_id is None:
        return 0
    if body_id in memo:
        return memo[body_id]
    memo[body_id] = 0
    total = 0
    for (cb,) in ix.q("SELECT child_body FROM child WHERE body_id=?", (body_id,)):
        total += 1 + subtree_size(ix, cb, memo)
    memo[body_id] = total
    return total


INDEXED = re.compile(r"^(.*)\[(\d+)\]$")


def tree(ix: Index, out: Output, path: str | None, depth: int) -> None:
    if path:
        roots = ix.find_insts(path)
        if not roots:
            raise QueryError(f"no instance or entity matches '{path}'")
        if len({r.body_id for r in roots}) > 1 and ix.inst_by_path(path) is None:
            out.note(f"note: {len(roots)} instances match; showing {roots[0].path}")
        roots = roots[:1]
    else:
        roots = [Inst(*r) for r in ix.q("SELECT * FROM inst WHERE parent IS NULL ORDER BY path")]
    memo: dict = {}

    def emit(inst: Inst, label: str, level: int, mult: int) -> None:
        below = subtree_size(ix, inst.body_id, memo)
        text = f"{'  ' * level}{label}  {inst.def_name}"
        if mult > 1:
            text += f"  x{mult}"
        params = ix.params_text(inst.body_id, 4)
        if params:
            text += f"  [{params}]"
        if inst.body_id is None:
            text += "  (black box)"
        bind = ix.bind_of(inst)
        if bind:
            text += "  (bind)"
        cut = level >= depth and below
        if cut:
            text += f"  (+{below} below)"
        out.row(text, path=inst.path, module=inst.def_name, depth=level, count=mult,
                below=below, bind=bind)
        if cut or out.full:
            return
        kids = [Inst(*r) for r in ix.q("SELECT * FROM inst WHERE parent=? ORDER BY id",
                                       (inst.id,))]
        # fold runs of array / generate-loop siblings that elaborate identically
        groups: dict[tuple, list[Inst]] = {}
        for k in kids:
            rel = k.path[len(inst.path) + 1:]
            m = re.match(r"^(.*?)\[\d+\](.*)$", rel)
            key = (m.group(1), m.group(2), k.body_id) if m else (rel, None, k.body_id)
            groups.setdefault(key, []).append(k)
        for (base, tail, _), members in groups.items():
            first = members[0]
            rel = first.path[len(inst.path) + 1:]
            if len(members) > 1 and tail is not None:
                idx = [int(re.match(r"^.*?\[(\d+)\]", m.path[len(inst.path) + 1:]).group(1))
                       for m in members]
                if max(idx) - min(idx) + 1 == len(idx):
                    rel = f"{base}[{min(idx)}..{max(idx)}]{tail}"
                else:  # generate iterations that differ in their generics interleave
                    some = ",".join(str(i) for i in sorted(idx)[:6])
                    rel = f"{base}[{some}{',...' if len(idx) > 6 else ''}]{tail}"
            emit(first, rel, level + 1, len(members))

    for r in roots:
        emit(r, r.path, 0, 1)


def binds(ix: Index, out: Output, pattern: str | None) -> None:
    """Bind directives: what was bound where, and the instances that came out of it."""
    sites: dict[tuple, list[int]] = {}
    # an instance path: what is bound in that instance and below it
    under = None
    scope = ix.inst_by_path(pattern) if pattern else None
    if scope is not None:
        under = {r[0] for r in ix.q(
            "SELECT i.child_id FROM inst i JOIN child c ON c.id=i.child_id "
            "WHERE c.bind IS NOT NULL AND substr(i.path, 1, ?) = ?",
            (len(scope.path) + 1, scope.path + "."))}
    for cid, fid, line, bind, dn, name, cb in ix.q(
            "SELECT id, file_id, line, bind, def_name, name, child_body FROM child "
            "WHERE bind IS NOT NULL ORDER BY file_id, line, id"):
        if pattern and under is None and not (
                _glob(pattern, dn) or _glob(pattern, bind.split()[0]) or _glob(pattern, name)):
            continue
        if under is not None and cid not in under:
            continue
        sites.setdefault((fid, line, bind, dn, name, cb is None), []).append(cid)
    if not sites:
        if pattern:
            raise QueryError(f"no bind directive matches '{pattern}' (give the module "
                             "bound, the bind target, the name of the bound instance, or "
                             "the full path of an instance to see what is bound below it)")
        out.note("(no bind directive took effect in this design)")
        return
    for (fid, line, bind, dn, name, blackbox), cids in sites.items():
        marks = ",".join("?" * len(cids))
        paths = [r[0] for r in ix.q(
            f"SELECT path FROM inst WHERE child_id IN ({marks}) ORDER BY path", tuple(cids))
            if scope is None or r[0].startswith(scope.path + ".")]
        shown = ", ".join(paths[:3]) + (f", +{len(paths) - 3} more" if len(paths) > 3 else "")
        out.row(f"{ix.at(fid, line)}: bind {bind}  {dn} {name}"
                + ("  (black box)" if blackbox else "")
                + f"  -> {len(paths)} instances: {shown}",
                file=ix.file(fid), line=line, target=bind, module=dn, name=name,
                instances=paths, blackbox=blackbox)


# ----------------------------------------------------------------- show/outline


def ports_of(ix: Index, body_id: int) -> list[Sym]:
    return [Sym(*r) for r in ix.q(
        "SELECT * FROM sym WHERE body_id=? AND (dir IS NOT NULL OR kind='ifport') ORDER BY id",
        (body_id,))]


def show_instance(ix: Index, out: Output, inst: Inst) -> None:
    d = ix.one("SELECT kind, file_id, line FROM def WHERE name=?", (inst.def_name,))
    where = f"  defined at {ix.at(d[1], d[2])}" if d else ""
    out.head(f"{inst.path}  {d[0] if d else 'module'} {inst.def_name}{where}")
    if inst.body_id is None:
        out.head("black box: the module definition was not found")
    else:
        n = ix.one("SELECT n_inst FROM body WHERE id=?", (inst.body_id,))[0]
        if n > 1:
            out.head(f"shares its elaboration with {n - 1} other instances "
                     f"(see `insts {inst.def_name}`)")
    if inst.child_id is not None:
        fid, line = ix.one("SELECT file_id, line FROM child WHERE id=?", (inst.child_id,))
        bind = ix.bind_of(inst)
        out.head(f"bound by `bind {bind}` at {ix.at(fid, line)}" if bind
                 else f"instantiated at {ix.at(fid, line)}")
    for p in ix.params(inst.body_id):
        out.row(f"  param {p.name} = {p.value}" + ("  (set by instantiation)" if p.overridden
                                                    else ""),
                kind="param", name=p.name, value=p.value, overridden=bool(p.overridden))
    conns = {}
    if inst.child_id is not None:
        conns = ix.connections(inst.child_id)
        for port, target in ix.q("SELECT port, target FROM ifconn WHERE inst_id=?",
                                 (inst.id,)):
            conns[port] = target
    if inst.body_id is not None:
        for p in ports_of(ix, inst.body_id):
            conn = ""
            if p.name in conns:
                conn = f"  <= {conns[p.name]}" if conns[p.name] is not None else "  (unconnected)"
            kind = p.dir or "interface"
            out.row(f"  {kind:5} {p.name}  {p.type or ''}{conn}", kind="port", name=p.name,
                    dir=p.dir, type=p.type, connection=conns.get(p.name))
        kids = ix.q("SELECT def_name, count(*) FROM inst WHERE parent=? GROUP BY def_name "
                    "ORDER BY 2 DESC", (inst.id,))
        if kids:
            out.row("  children: " + ", ".join(f"{k[0]} x{k[1]}" if k[1] > 1 else k[0]
                                               for k in kids),
                    kind="children", modules={k[0]: k[1] for k in kids})
    elif inst.child_id is not None:
        for port, expr in conns.items():
            out.row(f"  ?     {port}  <= {expr}", kind="port", name=port, connection=expr)


WIDENED = "[widened]"


def edge_text(ix: Index, e: Edge) -> str:
    if e.kind in ("port", "blackbox"):
        return (f"{ix.at(e.file_id, e.line)}: {'bind ' if e.bound else ''}port {e.detail}"
                + (f"  {WIDENED}" if e.widened else ""))
    clock = f" @({e.clock})" if e.clock else ""
    return f"{ix.at(e.file_id, e.line)}: {e.kind}{clock}: {ix.src(e.file_id, e.line, 90)}"


def short(ix: Index, node: Node, home: Node | None) -> str:
    """Label of a node; relative (leading dot) when it sits in the same instance as home."""
    if home is not None and node.inst.id == home.inst.id:
        return "." + node.sym.rel + ix.bits(node)
    return ix.label(node)


def ends_text(ix: Index, e: Edge, forward: bool, home: Node | None = None,
              per: int = 10) -> list[str]:
    lines = []
    names = {"r": "data", "c": "ctrl", "k": "clock"}
    if forward:
        names = {"r": "drives", "c": "controls", "k": "clocks"}
    for role in ("r", "c", "k"):
        labels = []
        for r, n in e.ends:
            if r == role and short(ix, n, home) not in labels:
                labels.append(short(ix, n, home))
        if role == "r":
            labels += [f"{u} (unresolved)" for u in e.unresolved]
        if labels:
            more = f" +{len(labels) - per}" if len(labels) > per else ""
            lines.append(f"    {names[role]}: " + " ".join(labels[:per]) + more)
    return lines


def signal_head(ix: Index, node: Node) -> str:
    s = node.sym
    kind = f"{s.dir} port" if s.dir else s.kind
    text = f"{ix.label(node)}  {kind} {s.type or ''}".rstrip()
    return f"{text}  in {node.inst.def_name}, declared {ix.at(s.file_id, s.line)}"


def show(ix: Index, out: Output, spec: str) -> None:
    inst = ix.inst_by_path(spec)
    if inst is not None:
        return show_instance(ix, out, inst)
    nodes, _ = ix.find_signals(spec)
    if nodes and len({(n.sym.body_id, n.sym.rel) for n in nodes}) == 1:
        node, note = ix.one_signal(spec)
        out.head(signal_head(ix, node))
        tr = Tracer(ix)
        drv, lds = tr.drivers(node), tr.loads(node)
        out.head(f"drivers: {len(drv)}, loads: {len(lds)}"
                 + (f", clocks {tr.clocked_count(node)} assignments"
                    if tr.clocked_count(node) else ""))
        for e in drv:
            out.row("  driven by " + edge_text(ix, e), kind="driver", file=ix.file(e.file_id),
                    line=e.line)
        for e in lds:
            out.row("  read by   " + edge_text(ix, e), kind="load", file=ix.file(e.file_id),
                    line=e.line)
        if note:
            out.note(note)
        return None
    if ix.one("SELECT 1 FROM def WHERE name=?", (spec,)):
        return outline(ix, out, spec)
    syms = lookup_syms(ix, spec)
    if syms:
        for s, group in sym_groups(ix, syms):
            out.row(f"{ix.at(s.file_id, s.line)}: {describe_sym(ix, s, group)}",
                    file=ix.file(s.file_id), line=s.line, kind=s.kind, name=owner(ix, s))
        return None
    found = ix.find_insts(spec)
    if found:
        return show_instance(ix, out, found[0])
    raise QueryError(f"nothing named '{spec}'" + ix.suggest(spec))


def outline_body(ix: Index, out: Output, name: str, body_id: int, n_bodies: int) -> None:
    d = ix.one("SELECT kind, file_id, line, end_line FROM def WHERE name=?", (name,))
    b = ix.one("SELECT n_inst, canon_path FROM body WHERE id=?", (body_id,))
    out.head(f"{ix.at(d[1], d[2])}: {d[0]} {name}  lines {d[2]}-{d[3]}  "
             f"({b[0]} instances" + (f", showing 1 of {n_bodies} elaborations: {b[1]})"
                                     if n_bodies > 1 else ")"))
    for p in ix.params(body_id, local=True):
        out.row(f"  {p.kind} {p.name} = {p.value}", kind=p.kind, name=p.name, value=p.value)
    for p in ports_of(ix, body_id):
        out.row(f"  {p.dir or 'interface'} {p.name}  {p.type or ''}", kind="port", name=p.name,
                dir=p.dir, type=p.type)
    for r in ix.q("SELECT * FROM sym WHERE body_id=? AND dir IS NULL AND kind IN "
                  "('net','var','typedef','function','task') ORDER BY file_id, line, id",
                  (body_id,)):
        s = Sym(*r)
        out.row(f"  {s.kind} {s.rel}  {s.type or ''}  :{s.line}", kind=s.kind, name=s.rel,
                type=s.type, line=s.line)
    for pid, kind, clock, _fid, line, end in ix.q(
            "SELECT id, kind, clock, file_id, line, end_line FROM proc WHERE body_id=? "
            "AND kind NOT IN ('assign','gate','alias') ORDER BY file_id, line", (body_id,)):
        written = ix.q("SELECT DISTINCT s.rel FROM flow f JOIN access a ON a.flow_id=f.id "
                       "JOIN sym s ON s.id=a.sym_id WHERE f.proc_id=? AND a.role='w' LIMIT 9",
                       (pid,))
        names = " ".join(w[0] for w in written[:8]) + (" ..." if len(written) > 8 else "")
        clock_text = f" @({clock})" if clock else ""
        does = f"  writes: {names}" if names else ""
        out.row(f"  {kind}{clock_text} :{line}-{end}{does}",
                kind=kind, line=line, end_line=end, clock=clock,
                writes=[w[0] for w in written])
    n_assign = ix.one("SELECT count(*) FROM proc WHERE body_id=? "
                      "AND kind IN ('assign','gate','alias')", (body_id,))[0]
    if n_assign:
        out.row(f"  {n_assign} continuous assignments / gates", kind="assigns", count=n_assign)
    for rel, dn, cb, fid, line, bind in ix.q(
            "SELECT rel, def_name, child_body, file_id, line, bind FROM child WHERE body_id=? "
            "ORDER BY id", (body_id,)):
        params = ix.params_text(cb, 4)
        where = f"  bound at {ix.at(fid, line)}" if bind else f"  :{line}"
        out.row(f"  {'bind' if bind else 'inst'} {rel}  {dn}" + (f"  [{params}]" if params else "")
                + ("  (black box)" if cb is None else "") + where,
                kind="bind" if bind else "inst", name=rel, module=dn, line=line,
                file=ix.file(fid))


def outline(ix: Index, out: Output, name: str) -> None:
    bodies = ix.q("SELECT id FROM body WHERE def_name=? ORDER BY n_inst DESC, id", (name,))
    if bodies:
        kind = ix.one("SELECT kind FROM body WHERE id=?", (bodies[0][0],))[0]
        if kind == "package":
            d = ix.one("SELECT file_id, line, end_line FROM def WHERE name=?", (name,))
            out.head(f"{ix.at(d[0], d[1])}: package {name}  lines {d[1]}-{d[2]}")
            for r in ix.q("SELECT * FROM sym WHERE body_id=? ORDER BY file_id, line, id",
                          (bodies[0][0],)):
                s = Sym(*r)
                value = f" = {s.value}" if s.value is not None else ""
                out.row(f"  {s.kind} {s.rel}{value}  {s.type or ''}  :{s.line}".rstrip(),
                        kind=s.kind, name=s.rel, value=s.value, type=s.type, line=s.line)
            return
        return outline_body(ix, out, name, bodies[0][0], len(bodies))
    d = ix.one("SELECT kind, file_id, line, end_line FROM def WHERE name=?", (name,))
    if d:
        out.head(f"{ix.at(d[1], d[2])}: {d[0]} {name}  lines {d[2]}-{d[3]}")
        out.note(f"note: {name} is not instantiated under the tops ({tops_text(ix)}), so it "
                 "was not elaborated; rebuild with --top to index it")
        return None
    # a file: outline everything defined in it
    hits = [(fid, path) for fid, path in ix.q("SELECT id, path FROM file")
            if path.endswith(name) or ix.file(fid) == name]
    if not hits:
        raise QueryError(f"no module, package or file matches '{name}'")
    for fid, _ in hits:
        defs = ix.q("SELECT name, kind, line, end_line FROM def WHERE file_id=? ORDER BY line",
                    (fid,))
        if len(hits) == 1 and len(defs) == 1:
            return outline(ix, out, defs[0][0])
        if not defs:
            out.head(f"{ix.file(fid)}: no definitions")
        for n, kind, line, end in defs:
            n_inst = ix.one("SELECT count(*) FROM inst WHERE def_name=?", (n,))[0]
            out.row(f"{ix.file(fid)}:{line}: {kind} {n}  lines {line}-{end}"
                    + (f"  ({n_inst} instances)" if kind != "package" else ""),
                    file=ix.file(fid), line=line, kind=kind, name=n)
    return None


# -------------------------------------------------------------------- tracing


def trace_step(ix: Index, out: Output, spec: str, forward: bool, clocks: bool,
               no_binds: bool = False) -> None:
    node, note = ix.one_signal(spec)
    tr = Tracer(ix, skip_binds=no_binds)
    out.head(signal_head(ix, node))
    edges = tr.loads(node, clocks=clocks) if forward else tr.drivers(node, clocks=clocks)
    for e in edges:
        lines = [edge_text(ix, e)] + ends_text(ix, e, forward, node)
        out.row("\n".join(lines), file=ix.file(e.file_id), line=e.line, kind=e.kind,
                clock=e.clock, detail=e.detail or None,
                ends=[{"role": r, "signal": ix.label(n)} for r, n in e.ends],
                unresolved=e.unresolved, widened=e.widened)
    if not edges:
        s = node.sym
        if forward:
            what = ("primary output" if s.dir == "out" and node.inst.parent is None
                    else "nothing reads it")
        else:
            what = ("primary input" if s.dir == "in" and node.inst.parent is None
                    else "no driver found")
        out.note(f"({what})")
    if any(n.inst.id == node.inst.id for e in edges for _, n in e.ends):
        out.note(f"(.name is relative to {node.inst.path})")
    if any(e.widened for e in edges):
        out.note(WIDENED_NOTE)
    n_clk = tr.clocked_count(node)
    if forward and n_clk and not clocks:
        out.note(f"note: also clocks {n_clk} assignments (add --clocks to list them)")
    if note:
        out.note(note)


WIDENED_NOTE = (f"note: {WIDENED} the connection is an expression, so the bit range could not "
                "be followed through it: the far side is the whole signal")

STATE_TEXT = {
    "seen": "[shown above]", "reg": "[reg]", "regthru": "[reg]", "depth": "[...]",
    "input": "[primary input]",
    "output": "[primary output]", "end": "[end]", "const": "", "unresolved": "(unresolved)",
    "limit": "[node limit]", "blackbox": "",
}


def trace_cone(ix: Index, out: Output, spec: str, forward: bool, depth: int,
               through_regs: bool, data_only: bool, clocks: bool,
               no_binds: bool = False) -> None:
    node, note = ix.one_signal(spec)
    tr = Tracer(ix, skip_binds=no_binds)
    out.head(signal_head(ix, node))
    arrows = ARROW_FWD if forward else ARROW
    widened = False
    n_cut = 0
    for level, role, nxt, e, state in tr.cone(
            node, forward=forward, depth=depth, through_regs=through_regs,
            data_only=data_only, clocks=clocks,
            max_nodes=max(out.limit * 4, 400) if out.limit else 200_000):
        pad = "  " * (level + 1)
        where = f"{ix.at(e.file_id, e.line)} {'bind ' if e.bound else ''}{e.kind}"
        if state == "check":
            label = f"({e.kind}) {ix.src(e.file_id, e.line, 70)}"
        elif nxt is None:
            label = "(constant)"
        elif isinstance(nxt, str):
            label = nxt
        else:
            label = ix.label(nxt)
        tag = STATE_TEXT.get(state, "")
        n_cut += state == "limit"
        if state in ("reg", "regthru") and e.clock and forward:
            tag = f"[reg @({e.clock})]"
        if e.widened:
            widened = True
            tag = f"{tag} {WIDENED}".strip()
        text = f"{pad}{arrows.get(role, '<-')} {label}  {tag}".rstrip()
        out.row(f"{text}  ({where})", depth=level + 1, role=role,
                signal=label, state=state or "expanded", file=ix.file(e.file_id), line=e.line,
                kind=e.kind)
        if out.full:
            break
    if not out.n_rows:
        out.note("(empty cone)")
    legend = "<- data, <? control, <@ clock" if not forward else "-> data, ?> control, @> clock"
    stops = "a register" if through_regs else "a register, where the cone stops"
    out.note(f"legend: {legend}; [reg] {stops}"
             + ("" if through_regs else " (--through-regs to continue)")
             + f", [...] cut at --depth {depth}, [shown above] expanded earlier in this output")
    if n_cut:
        out.note(f"note: {n_cut} branches end in [node limit]: the cone was cut after "
                 f"{max(out.limit * 4, 400)} signals and is NOT complete. Raise --limit "
                 "(--limit 0 = no cut), or use `path A B` to test whether A reaches B")
    if widened:
        out.note(WIDENED_NOTE)
    if note:
        out.note(note)


def trace_path(ix: Index, out: Output, src: str, dst: str, clocks: bool,
               avoid: list[str] | None = None, no_binds: bool = False,
               data_only: bool = False) -> None:
    a, note_a = ix.one_signal(src)
    b, note_b = ix.one_signal(dst)
    tr = Tracer(ix, skip_binds=no_binds)
    la, lb = ix.label(a), ix.label(b)
    skip = frozenset(ix.one_signal(spec)[0].signal for spec in avoid or ())
    try:
        chain = tr.path(a, b, clocks=clocks, avoid=skip, data_only=data_only)
        if chain is None:
            chain = tr.path(b, a, clocks=clocks, avoid=skip, data_only=data_only)
            if chain is None:
                what = "data-only path" if data_only else "data-flow path"
                raise QueryError(f"no {what} between {la} and {lb} "
                                 "(in either direction)"
                                 + (": one may exist through a control dependency, try "
                                    "without --data-only" if data_only else ""))
            out.note(f"note: no path from {la} to {lb}; showing the reverse direction")
    except SearchLimit as ex:
        raise QueryError(f"gave up after visiting {ex.args[0]} signals without connecting "
                         f"{la} and {lb}; they are far apart or unrelated. Narrow it "
                         "down with fanin / fanout from either end") from ex
    roles = tr.path_roles
    for n, (node, e) in enumerate(chain):
        if e is None:
            out.row(ix.label(node), step=n, signal=ix.label(node))
        else:
            reg = " [reg]" if e.seq else ""
            wide = f" {WIDENED}" if e.widened else ""
            kind = ("bind " if e.bound else "") + e.kind
            out.row(f"  {ARROW_FWD.get(roles[n], '->')} {ix.label(node)}{reg}{wide}  "
                    f"({ix.at(e.file_id, e.line)} {kind}"
                    + (f" {e.detail}" if e.detail else "") + ")",
                    step=n, signal=ix.label(node), file=ix.file(e.file_id), line=e.line,
                    kind=e.kind, registered=e.seq, widened=e.widened,
                    role={"r": "data", "c": "control", "k": "clock"}.get(roles[n]))
    if any(e is not None and e.widened for _, e in chain):
        out.note(f"warning: this path crosses a {WIDENED} step, where a bit range could not "
                 "be followed through a port connection expression. It may join bits that "
                 "are not connected: check that step in the source")
    n_ctl = sum(1 for r in roles if r == "c")
    if n_ctl:
        out.note(f"note: {n_ctl} steps marked ?> are control dependencies (the signal is a "
                 "condition or an index of the assignment, not its value); --data-only "
                 "searches for a path without them")
    out.note("note: this is the shortest path, there may be others; "
             "exclude a signal with --avoid PATH to see the next one")
    for note in (note_a, note_b):
        if note:
            out.note(note)


def asserts(ix: Index, out: Output, root: str | None) -> None:
    """Assertions, assumptions and covers below an instance, with the signals they read."""
    from .api import Design, Instance

    d = Design.of(ix)
    start = None
    if root:
        found = ix.find_insts(root)
        if not found:
            raise QueryError(f"no instance or entity matches '{root}'")
        if len(found) > 1 and ix.inst_by_path(root) is None:
            out.note(f"note: {len(found)} instances match; showing those below {found[0].path}")
        start = Instance(d, found[0])
    for a in d.assertions(start):
        clock = f" @({a.clock})" if a.clock else ""
        sigs = " ".join(dict.fromkeys(s.path for s in a.signals))
        dis = " ".join(dict.fromkeys(s.path for s in a.disable))
        out.row(f"{a.file}:{a.line}: {a.kind}{clock} in {a.instance.path}: "
                f"{ix.src_text(a.text, 90)}"
                + (f"\n    reads: {sigs}" if sigs else "")
                + (f"\n    disable: {dis}" if dis else ""),
                file=a.file, line=a.line, kind=a.kind, instance=a.instance.path,
                clock=a.clock, text=a.text, reads=[s.path for s in a.signals],
                disable=[s.path for s in a.disable])
    if not out.n_rows:
        out.note("(no assertions here)")


def regs(ix: Index, out: Output, root: str | None, roots: bool,
         no_binds: bool = False) -> None:
    """Flops and latches below an instance, with their clock and asynchronous reset."""
    from .api import Design, Instance

    d = Design.of(ix)
    start = None
    if root:
        found = ix.find_insts(root)
        if not found:
            raise QueryError(f"no instance or entity matches '{root}'")
        if len(found) > 1 and ix.inst_by_path(root) is None:
            out.note(f"note: {len(found)} instances match; showing those below {found[0].path}")
        start = Instance(d, found[0])
    cache: dict = {}

    def name(sig) -> str:
        if not roots:
            return sig.path
        if sig not in cache:
            cache[sig] = sig.source().path
        return cache[sig]

    domains: dict[str, list[int]] = {}
    rdomains: dict[str, list[int]] = {}
    for r in d.registers(start, binds=not no_binds):
        clocks = [name(s) for s in r.clocks]
        resets = [name(s) for s in r.async_resets]
        for group, names in ((domains, clocks), (rdomains, resets)):
            for c in names:
                n = group.setdefault(c, [0, 0])
                n[0] += 1
                n[1] += r.signal.width
        text = f"{r.signal.path}  {r.kind} x{r.signal.width}"
        if r.event:
            text += f"  @({r.event})"
        if clocks:
            text += "  clock: " + " ".join(clocks)
        if resets:
            text += "  async reset: " + " ".join(resets)
        out.row(f"{text}  ({r.file}:{r.line})", signal=r.signal.path, kind=r.kind,
                width=r.signal.width, event=r.event, clocks=clocks, async_resets=resets,
                file=r.file, line=r.line)
    if not out.n_rows:
        out.note("(no registers here)")
    else:
        for what, group in (("clock", domains), ("async reset", rdomains)):
            if not group:
                continue
            title = f"{what} roots" if roots else f"{what}s"
            out.note(f"{title}: " + ", ".join(
                f"{c} ({n[0]} registers, {n[1]} bits)" for c, n in sorted(
                    group.items(), key=lambda kv: -kv[1][0])[:12])
                + (f", +{len(group) - 12} more" if len(group) > 12 else ""))


def cdc(ix: Index, out: Output, root: str | None, resets: bool, unsynced: bool,
        no_binds: bool = False) -> None:
    """Registers fed from another clock domain (or, with resets, reset domain)."""
    from . import checks

    insts, note = checks.scope_insts(ix, root)
    found = checks.crossings(ix, insts, resets=resets, binds=not no_binds)
    pairs: dict[tuple, dict[str, int]] = {}
    for c in found:
        kinds = pairs.setdefault((c.src_domain, c.dst_domain), {})
        kinds[c.kind] = kinds.get(c.kind, 0) + 1
    order = {"logic": 0, "1-flop": 1, "sync": 2, "reset": 3}
    found.sort(key=lambda c: (order[c.kind], c.src_domain, c.dst_domain, c.dst.path))
    for c in found:
        if unsynced and c.kind == "sync":
            continue
        dst, src = ix.label(c.dst), ix.label(c.src)
        via = ""
        if c.via is not None and c.via.signal not in (c.src.signal, c.dst.signal):
            via = f" via {short(ix, c.via, c.dst)}"
        what = "reset" if resets else "clock"
        to = "(no asynchronous reset)" if c.dst_domain == "-" else c.dst_domain
        out.row(f"{dst}  <- {src}{via}  [{c.kind}]  {what} {c.src_domain} -> {to}  "
                f"({ix.at(c.file_id, c.line)})",
                signal=dst, source=src, kind=c.kind, src_domain=c.src_domain,
                dst_domain=c.dst_domain, file=ix.file(c.file_id), line=c.line,
                module=c.dst.inst.def_name)
    if not found:
        out.note("(no reset domain crossing here: no register with an asynchronous reset "
                 "feeds one that lacks that reset)" if resets
                 else "(no clock domain crossing here: every register is fed from its own "
                      "clock domain)")
    else:
        for (a, b), kinds in sorted(pairs.items()):
            b = "(no asynchronous reset)" if b == "-" else b
            total = sum(kinds.values())
            parts = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items(),
                                                           key=lambda kv: order[kv[0]]))
            out.note(f"{a} -> {b}: {total} register{'s' if total != 1 else ''}"
                     + ("" if resets else f" ({parts})"))
        if resets:
            out.note("legend: the source register has an asynchronous reset that the "
                     "destination does not have: when it fires, the destination may sample "
                     "a changing value")
        else:
            out.note("legend: [sync] straight from one register into two flops in a row, "
                     "[1-flop] straight from one register but no second flop found, "
                     "[logic] through combinational logic or as a condition")
            out.note("note: a domain is where a clock is generated: a gated or divided clock "
                     "is its own domain here, and nothing is known about which clocks are "
                     "synchronous to each other")
    if note:
        out.note(note)


def check(ix: Index, out: Output, root: str | None, only: list[str] | None,
          no_binds: bool = False) -> None:
    """Structural findings below an instance."""
    from . import checks

    insts, note = checks.scope_insts(ix, root)
    found = checks.findings(ix, insts, set(only) if only else None, binds=not no_binds)
    counts: dict[str, int] = {}
    total = {c: sum(1 for f in found if f.category == c) for c in checks.CATEGORIES}
    per = 10 if not only and out.limit else 0  # a noisy category must not hide the others
    for f in found:
        counts[f.category] = counts.get(f.category, 0) + 1
        if per and counts[f.category] > per:
            if counts[f.category] == per + 1:
                out.row(f"... +{total[f.category] - per} more {f.category} "
                        f"(`check --only {f.category}` lists them)",
                        category=f.category, more=total[f.category] - per)
            continue
        text = f"{ix.at(f.file_id, f.line)}: {f.category}: {f.path}: {f.text}"
        if f.count > 1:
            text += f"  (x{f.count} instances)"
        if f.more:
            text += "\n    also: " + " ".join(f.more[:8]) + (
                f" +{len(f.more) - 8}" if len(f.more) > 8 else "")
        out.row(text, category=f.category, signal=f.path, text=f.text,
                file=ix.file(f.file_id), line=f.line, instances=f.count, signals=f.more)
    looked = [c for c in checks.CATEGORIES if not only or c in only]
    if not found:
        out.note("(nothing found: " + ", ".join(looked) + ")")
    else:
        out.note("found: " + ", ".join(
            f"{counts.get(c, 0)} {c}" for c in looked) + "  (--only CATEGORY to narrow)")
    if note:
        out.note(note)


def fsm(ix: Index, out: Output, root: str | None) -> None:
    """State machines below an instance: states, reset state, transitions."""
    from . import checks

    insts, note = checks.scope_insts(ix, root)
    first: dict[int, list] = {}
    for i in insts:
        if i.body_id is not None:
            first.setdefault(i.body_id, [i, 0])[1] += 1
    for body_id, (inst, n) in first.items():
        for m in checks.fsms(ix, body_id):
            state = m.reg.rel + (f".{m.field}" if m.field else "")
            head = f"{inst.path}.{state}  fsm"
            if m.states:
                head += f", {len(m.states)} states ({m.type})"
            if m.next is not None:
                head += f", next state in {m.next.rel}" + (f".{m.field}" if m.field else "")
            if m.reset:
                head += f", reset to {m.reset}"
            lines = [f"{ix.at(m.reg.file_id, m.reg.line)}: {head}"
                     + (f"  (x{n} instances)" if n > 1 else "")]
            width = min(max((len(t.src) + len(t.dst) for t in m.transitions), default=0) + 4,
                        44)
            for t in m.transitions:
                arrow = f"{t.src} -> {t.dst}"
                lines.append(f"    {arrow:{width}}  " + (f"if {t.cond}  " if t.cond else "")
                             + f"({ix.at(t.file_id, t.line)})")
            lines += [f"    {text}" for text in m.notes]
            out.row("\n".join(lines), signal=f"{inst.path}.{state}", module=inst.def_name,
                    instances=n, type=m.type, states=[s[0] for s in m.states],
                    next=m.next.rel if m.next else None, reset=m.reset, notes=m.notes,
                    file=ix.file(m.reg.file_id), line=m.reg.line,
                    transitions=[{"from": t.src, "to": t.dst, "if": t.cond or None,
                                  "file": ix.file(t.file_id), "line": t.line}
                                 for t in m.transitions])
    if not out.n_rows:
        out.note("(no state machine found here: looked for registers of an enum type, and "
                 "for registers in a case over themselves with constant next states)")
    else:
        out.note("legend: A -> B a transition as written, with the conditions around the "
                 "assignment; * from any state (not under a case item of the state); "
                 "(default) the states that the default item of the case covers")
    if note:
        out.note(note)


def graph(ix: Index, out: Output, root: str | None, fmt: str, clocks: bool, no_binds: bool,
          bits: bool) -> None:
    """Signal-flow edges of an instance subtree, for graph tools."""
    from .api import Design

    d = Design.of(ix)
    if root and ix.inst_by_path(root) is None:
        raise QueryError(f"no instance at '{root}' (graph needs a full instance path)")
    kw = dict(clocks=clocks, binds=not no_binds, bits=bits)
    if fmt == "json":
        import json

        out.raw = json.dumps(d.node_link(root, **kw))
        return
    for e in d.edges(root, **kw):
        reg = " reg" if e["registered"] else ""
        out.row(f"{e['src']}\t{e['dst']}\t{e['role']}\t{e['kind']}{reg}\t"
                f"{e['file']}:{e['line']}", **e)


# ---------------------------------------------------------------- preprocessor


def macros(ix: Index, out: Output, name: str) -> None:
    op, val = like(name)
    for n, fid, line, params, body in ix.q(
            f"SELECT name, file_id, line, params, body FROM macro WHERE name {op} ? "
            "ORDER BY name, file_id, line", (val,)):
        out.row(f"{ix.at(fid, line)}: define `{n}{params or ''} {body}".rstrip(),
                file=ix.file(fid), line=line, kind="define", name=n, body=body)
    for n, fid, line in ix.q(
            f"SELECT name, file_id, line FROM macro_use WHERE name {op} ? "
            "ORDER BY file_id, line", (val,)):
        out.row(f"{ix.at(fid, line)}: use    {ix.src(fid, line)}",
                file=ix.file(fid), line=line, kind="use", name=n)
    if not out.n_rows:
        raise QueryError(f"no macro matches '{name}'")


def includes(ix: Index, out: Output, name: str) -> None:
    for fid, line, target in ix.q("SELECT file_id, line, target FROM include ORDER BY 1, 2"):
        src = ix.file(fid)
        if name in os.path.basename(target) or src.endswith(name):
            out.row(f"{src}:{line}: includes {target}", file=src, line=line, target=target)
    if not out.n_rows:
        raise QueryError(f"no include of or from '{name}'")


# ------------------------------------------------------------------------- sql


def sql(ix: Index, out: Output, statement: str) -> None:
    try:
        cur = ix.con.execute(statement)
    except sqlite3.Error as ex:
        raise QueryError(f"SQL error: {ex} (see `vhdl-scope schema`)") from ex
    cols = [c[0] for c in cur.description or []]
    out.head("|".join(cols))
    for r in cur:
        out.row("|".join("" if v is None else str(v) for v in r),
                **dict(zip(cols, r, strict=False)))


def schema(ix: Index, out: Output) -> None:
    out.head(db.SCHEMA.strip())
