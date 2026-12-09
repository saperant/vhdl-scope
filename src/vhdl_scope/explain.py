"""Two questions about names: why something is not in the elaborated design (`whynot`),
and what a signal is called after synthesis, in both directions (`names`)."""

from __future__ import annotations

import os
import re
import shlex

from .core import Index, Inst, Node, QueryError, Sym, make_node

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")

# ---------------------------------------------------------------------- whynot


def defined_macros(ix: Index) -> tuple[set[str], dict[str, tuple]]:
    """(macros defined on the command line, macro -> (file id, line) of a `define)."""
    cmd: set[str] = set()
    try:
        args = shlex.split(ix.meta("args"))
    except ValueError:
        args = ix.meta("args").split()
    for n, a in enumerate(args):
        if a in ("-D", "--define-macro") and n + 1 < len(args):
            cmd.add(args[n + 1].split("=")[0])
        elif a.startswith("-D") and len(a) > 2:
            cmd.add(a[2:].split("=")[0])
        elif a.startswith("--define-macro="):
            cmd.add(a.split("=", 2)[1])
        elif a.startswith("+define+"):
            cmd.update(part.split("=")[0] for part in a[8:].split("+") if part)
    files = {r[0]: (r[1], r[2]) for r in ix.q(
        "SELECT name, file_id, min(line) FROM macro GROUP BY name")}
    return cmd, files


def region_state(ix: Index, cond: str, cmd: set[str], files: dict) -> tuple[str, str]:
    """('off' | 'on' | 'depends', why) for the condition of an `ifdef region."""
    off, maybe, why = False, False, []
    for term in (t.strip() for t in cond.split("&&")):
        neg = term.startswith("!")
        name = term.lstrip("!").strip()
        if not WORD.fullmatch(name):
            maybe = True
            why.append(f"{term} is an expression")
        elif name in cmd:
            off = off or neg
            why.append(f"{name} is defined on the command line")
        elif name in files:
            maybe = True
            why.append(f"{name} is defined at {ix.at(*files[name])}, which counts only if "
                       "that line is compiled before this one")
        else:
            off = off or not neg
            why.append(f"{name} is not defined anywhere in the build")
    return ("off" if off else "depends" if maybe else "on"), "; ".join(why)


def param_values(ix: Index, body_id: int, cond: str) -> str:
    """The parameters a generate condition names, with their values in one elaboration."""
    parts = []
    for name in dict.fromkeys(WORD.findall(cond)):
        row = ix.one("SELECT value, overridden, kind FROM sym WHERE body_id=? AND name=? "
                     "AND kind IN ('param','localparam') ORDER BY rel=name DESC LIMIT 1",
                     (body_id, name))
        if row is None:
            row = ix.one("SELECT s.value, 0, s.kind FROM sym s JOIN body b ON b.id=s.body_id "
                         "WHERE s.name=? AND s.kind IN ('param','localparam') AND b.kind IN "
                         "('package','unit') LIMIT 1", (name,))
        if row is not None and row[0] is not None:
            parts.append(f"{name} = {row[0]}" + (" (set by the instantiation)" if row[1] else ""))
    return ", ".join(parts)


def gen_rows(ix: Index, where: str, args: tuple) -> list:
    return ix.q("SELECT g.body_id, g.rel, g.kind, g.cond, g.count, g.file_id, g.line, "
                f"g.end_line, g.contents, b.def_name, b.n_inst FROM gen g "
                f"JOIN body b ON b.id=g.body_id WHERE {where} ORDER BY g.file_id, g.line, "
                "g.body_id", args)


def gen_text(ix: Index, row) -> tuple[str, dict]:
    body_id, rel, kind, cond, count, fid, line, _end, contents, module, n_inst = row
    inst = ix.first_inst(body_id)
    where = inst.path if inst else module
    what = "generate loop" if kind == "loop" else "generate block"
    if kind == "loop":
        state = (f"has {count} iteration{'s' if count != 1 else ''}" if count
                 else "has no iterations") + f": {cond}"
    elif count:
        state = f"is on: {cond} holds"
    else:
        state = f"is off: it needs {cond}"
    text = f"{ix.at(fid, line)}: {what} {rel} in {module} {state}"
    values = param_values(ix, body_id, cond or "")
    if values:
        text += f", with {values}"
    text += f"\n    in {where}" + (f" (and {n_inst - 1} more with this elaboration)"
                                   if n_inst > 1 else "")
    made = []
    for word in (contents or "").split():
        name, _, mod = word.partition(":")
        made.append(f"{name or '(unnamed)'} ({mod})")
    if made:
        text += "\n    it would instantiate: " + ", ".join(made[:12]) + (
            f", +{len(made) - 12} more" if len(made) > 12 else "")
    return text, dict(kind="generate", file=ix.file(fid), line=line, block=rel, module=module,
                      on=bool(count), condition=cond, values=values or None, instance=where,
                      would_instantiate=made)


def whynot(ix: Index, out, name: str) -> None:
    """Why a name is not in the elaborated design: a generate branch that is off, an
    `ifdef that was skipped, a module outside the tops."""
    cmd, files = defined_macros(ix)
    seen: set = set()

    def emit_gen(rows, only_off: bool = False) -> None:
        for row in rows:
            key = (row[5], row[6], row[1], row[3], param_values(ix, row[0], row[3] or ""))
            if key in seen or (only_off and row[4]):
                continue
            seen.add(key)
            text, data = gen_text(ix, row)
            out.row(text, **data)

    def emit_regions(fid: int, line: int, what: str) -> None:
        for first, last, cond in ix.q(
                "SELECT line, end_line, cond FROM ifdef WHERE file_id=? AND line<=? "
                "AND end_line>=? ORDER BY line", (fid, line, line)):
            state, why = region_state(ix, cond, cmd, files)
            if state == "on" or (fid, first, what) in seen:
                continue
            seen.add((fid, first, what))
            verdict = "is skipped" if state == "off" else "may be skipped"
            out.row(f"{ix.at(fid, line)}: {what}"
                    f"\n    lines {first}-{last} need `ifdef {cond}: {why}, so this text "
                    f"{verdict}",
                    kind="ifdef", file=ix.file(fid), line=line, first=first, last=last,
                    condition=cond, state=state, why=why)

    # file:line: what switches that line off
    m = re.fullmatch(r"(.+):(\d+)", name)
    if m:
        line = int(m.group(2))
        fids = [fid for fid, path in ix.q("SELECT id, path FROM file")
                if path.endswith(m.group(1)) or ix.file(fid) == m.group(1)]
        if not fids:
            raise QueryError(f"no file of the build matches '{m.group(1)}'")
        for fid in fids:
            emit_regions(fid, line, ix.src(fid, line, 90) or "(line)")
            emit_gen(gen_rows(ix, "g.file_id=? AND g.line<=? AND g.end_line>=?",
                              (fid, line, line)))
        if not out.n_rows:
            out.note(f"({name} is not inside an `ifdef region or a generate block)")
        return

    # an instance that exists: the generate blocks around it say why
    inst = ix.inst_by_path(name)
    if inst is not None:
        out.head(f"{inst.path} exists ({inst.def_name})")
        cur = inst
        while cur.parent is not None:
            parent = ix.inst(cur.parent)
            rel = cur.path[len(parent.path) + 1:]
            blocks = [rel[:n] for n in range(len(rel)) if rel[n] == "."]
            blocks = list(dict.fromkeys(re.sub(r"\[[^\]]*\]$", "", b) for b in blocks))
            for b in blocks:
                emit_gen(gen_rows(ix, "g.body_id=? AND g.rel=?", (parent.body_id, b)))
            cur = parent
        if not out.n_rows:
            out.note("(it is not inside a generate block)")
        return

    leaf = name.rsplit(".", 1)[-1]
    # a path below an existing instance: generate blocks of that instance by name
    got = ix.resolve_abs(name) if "." in name else None
    if got is not None and got[2] and got[0].body_id is not None:
        first = got[2].split(".")[0]
        emit_gen(gen_rows(ix, "g.body_id=? AND (g.rel=? OR g.rel=?)",
                          (got[0].body_id, first, re.sub(r"\[[^\]]*\]$", "", first))))
    # a generate block, or something a block that is off would instantiate
    emit_gen(gen_rows(ix, "g.rel=? OR g.rel LIKE ?", (leaf, f"%.{leaf}")), only_off=True)
    emit_gen([r for r in gen_rows(ix, "g.contents LIKE ? OR g.contents LIKE ?",
                                  (f"%{leaf}:%", f"%:{leaf}%"))
              if any(leaf in w.split(":") for w in r[8].split())])
    # a module
    d = ix.one("SELECT kind, file_id, line FROM def WHERE name=?", (leaf,))
    if d is not None and d[0] != "package":
        n = ix.one("SELECT count(*) FROM inst WHERE def_name=?", (leaf,))[0]
        if n:
            out.row(f"{ix.at(d[1], d[2])}: {d[0]} {leaf} is elaborated: {n} "
                    f"instance{'s' if n != 1 else ''} (see `insts {leaf}`)",
                    kind="module", name=leaf, instances=n)
        else:
            tops = ix.meta("tops")
            out.row(f"{ix.at(d[1], d[2])}: {d[0]} {leaf} is defined but nothing under the "
                    f"tops ({tops}) instantiates it"
                    + (": every instantiation is in a generate block that is off (above)"
                       if out.n_rows else ""),
                    kind="module", name=leaf, instances=0)
    elif ix.one("SELECT 1 FROM child WHERE def_name=? AND child_body IS NULL", (leaf,)):
        out.row(f"{leaf} is a component that no entity of the build is bound to: a "
                f"black box (see `insts {leaf}`)", kind="module", name=leaf, blackbox=True)
    # text inside an `ifdef region
    word = re.compile(r"(?<![\w$])" + re.escape(leaf) + r"(?![\w$])")
    for fid, first, last in ix.q("SELECT file_id, line, end_line FROM ifdef ORDER BY 1, 2"):
        for line in range(first, last + 1):
            if (fid, line) not in seen and word.search(ix.src(fid, line, 100_000)):
                seen.add((fid, line))
                emit_regions(fid, line, ix.src(fid, line, 90))
    if not out.n_rows:
        nodes, _ = ix.find_signals(name)
        if nodes:
            out.note(f"('{name}' is in the elaborated design: {nodes[0].path}"
                     + (f" and {len(nodes) - 1} more" if len(nodes) > 1 else "") + ")")
            return
        raise QueryError(
            f"nothing explains '{name}': it is not a generate block, not something a "
            "generate branch that is off would instantiate and not an entity of the build. "
            "If it is in a file, check that the file is part of "
            "the build (`files`)" + ix.suggest(name))


# ----------------------------------------------------------------------- names


def norm(text: str) -> str:
    """A name reduced to what survives every tool's renaming: letters and digits, with
    one underscore for anything else."""
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")


def spellings(ix: Index, inst: Inst, node: Node | None, is_reg: bool) -> list[tuple[str, str]]:
    """(style, name) for an instance or a signal, the top level left out as tools do."""
    segs: list[str] = []
    cur = inst
    while cur.parent is not None:
        parent = ix.inst(cur.parent)
        segs.insert(0, cur.path[len(parent.path) + 1:])
        cur = parent
    out = []
    hier = "/".join(segs)
    def dc(text: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", text)

    flat = "_".join(dc(s) for s in segs)
    if node is None:
        out.append(("hierarchical (SDC, Vivado, Genus)", hier or inst.path))
        out.append(("flattened", flat or inst.path))
        out.append(("Yosys", ".".join(segs) or inst.path))
        return out
    name = node.sym.rel
    bit = ""
    if node.lo is not None:
        bit = f"[{node.lo}]" if node.lo == node.hi else f"[{node.hi}:{node.lo}]"
    elif (node.sym.width or 1) > 1:
        bit = "[*]"
    reg = "_reg" if is_reg else ""
    pre = hier + "/" if hier else ""
    out.append(("hierarchical (SDC, Vivado, Genus)", f"{pre}{name}{reg}{bit}"))
    fbit = re.sub(r"\[(\d+|\*)\]", r"_\1_", bit) if ":" not in bit else bit
    out.append(("flattened (Design Compiler)",
                (flat + "_" if flat else "") + dc(name) + reg + fbit))
    out.append(("Yosys", ".".join([*segs, name]) + bit.replace("[*]", "")))
    return out


def is_register(ix: Index, sym: Sym) -> bool:
    return ix.one("SELECT 1 FROM access a JOIN flow f ON f.id=a.flow_id JOIN proc p "
                  "ON p.id=f.proc_id WHERE a.sym_id=? AND a.role='w' AND p.seq=1 LIMIT 1",
                  (sym.id,)) is not None


def from_netlist(ix: Index, text: str, limit: int = 20) -> list[tuple[Inst, Node | None]]:
    """Resolve a name from a netlist, an SDC file or a timing report to instances and
    signals of the index. Separators, escapes, `_reg` and bit suffixes are ignored."""
    q = text.strip().strip("{}\\ ")
    q = re.sub(r"/(Q|QN|D|CK|CLK|CP|C|Z|ZN|Y|A\d?|B\d?|EN|E|SI|SE|RN|SN|CDN|SDN)$", "", q)
    bit = None
    m = re.search(r"(?:\[(\d+)\]|_(\d+)_)$", q)
    target = norm(q)
    found: list[tuple[Inst, Node | None]] = []
    kids: dict[int, list] = {}

    def children(inst: Inst) -> list:
        got = kids.get(inst.id)
        if got is None:
            got = [Inst(*r) for r in ix.q("SELECT * FROM inst WHERE parent=?", (inst.id,))]
            kids[inst.id] = got
        return got

    def signals(inst: Inst, rest: str) -> None:
        if inst.body_id is None:
            return
        for r in ix.q("SELECT * FROM sym WHERE body_id=? AND kind IN ('net','var')",
                      (inst.body_id,)):
            sym = Sym(*r)
            n = norm(sym.rel)
            if not rest.startswith(n):
                continue
            tail = rest[len(n):]
            mt = re.fullmatch(r"(_reg)?(?:_(\d+))?", tail)
            if mt is None:
                continue
            idx = int(mt.group(2)) if mt.group(2) is not None else bit
            if idx is not None and sym.width and idx < sym.width and (sym.width > 1):
                found.append((inst, make_node(inst, sym, idx, idx)))
            elif mt.group(2) is None or (sym.width or 1) == 1:
                found.append((inst, make_node(inst, sym)))

    def walk(inst: Inst, rest: str) -> None:
        if len(found) >= limit:
            return
        if not rest:
            found.append((inst, None))
            return
        signals(inst, rest)
        for c in children(inst):
            n = norm(c.path[len(inst.path) + 1:])
            if rest == n:
                found.append((c, None))
            elif rest.startswith(n + "_"):
                walk(c, rest[len(n) + 1:])

    if m:
        bit = int(m.group(1) or m.group(2))
    for top in (Inst(*r) for r in ix.q("SELECT * FROM inst WHERE parent IS NULL")):
        n = norm(top.path)
        if target == n:
            found.append((top, None))
        elif target.startswith(n + "_"):
            walk(top, target[len(n) + 1:])
        walk(top, target)  # reports usually leave the top level out
    uniq: dict[tuple, tuple] = {}
    for inst, node in found:
        uniq.setdefault((inst.id, node.key if node else None), (inst, node))
    # an exact signal match beats the same text read as a longer signal name plus a bit
    return list(uniq.values())[:limit]


def names(ix: Index, out, name: str) -> None:
    """Spellings of an instance or signal after synthesis; or, given such a spelling, the
    RTL object it comes from."""
    hits: list[tuple[Inst, Node | None]] = []
    inst = ix.inst_by_path(name)
    if inst is not None:
        hits = [(inst, None)]
    else:
        try:
            nodes, _ = ix.find_signals(name)
        except QueryError:
            nodes = []
        if nodes and len({(n.sym.body_id, n.sym.rel) for n in nodes}) == 1 and (
                "/" not in name):
            node, note = ix.one_signal(name)
            hits = [(node.inst, node)]
            if note:
                out.note(note)
    reverse = not hits
    if reverse:
        hits = from_netlist(ix, name)
        if not hits:
            raise QueryError(
                f"'{name}' matches no instance or signal, as an RTL path or as a netlist "
                "name (tried with separators, escapes, _reg and bit suffixes removed)"
                + ix.suggest(os.path.basename(name.replace("/", os.sep))))
    for inst, node in hits:
        if node is None:
            out.row(f"{inst.path}  instance of {inst.def_name}", rtl=inst.path, kind="instance",
                    module=inst.def_name,
                    names={k: v for k, v in spellings(ix, inst, None, False)})
            pairs = spellings(ix, inst, None, False)
        else:
            reg = is_register(ix, node.sym)
            what = "register" if reg else (f"{node.sym.dir} port" if node.sym.dir
                                           else node.sym.kind)
            pairs = spellings(ix, inst, node, reg)
            out.row(f"{ix.label(node)}  {what} {node.sym.type or ''}".rstrip()
                    + f"  declared {ix.at(node.sym.file_id, node.sym.line)}",
                    rtl=ix.label(node), kind=what, register=reg,
                    file=ix.file(node.sym.file_id), line=node.sym.line,
                    names={k: v for k, v in pairs})
        if not reverse:
            for style, text in pairs:
                out.head(f"    {style}: {text}")
    if reverse:
        out.note("note: matched by name only: separators, escapes, _reg and bit suffixes "
                 "were ignored" + (f"; {len(hits)} candidates" if len(hits) > 1 else ""))
    else:
        out.note("note: these are the usual conventions, not read from a netlist: tools "
                 "differ in how they rename (ungrouping, uniquifying, retiming, constant "
                 "propagation), and a combinational signal often does not survive at all")
