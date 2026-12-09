"""Structural difference between two indexes of the same design (two revisions).

What is compared is what the design is, not where it is written: instances, parameter
values, ports, signals and what drives each signal. Moving code to other lines changes
nothing here; changing what an assignment reads does.
"""

from __future__ import annotations

from .core import Index, QueryError


def body_facts(ix: Index, body_id: int | None) -> dict:
    """What one elaboration is, in a form that compares across indexes (names, no ids)."""
    facts: dict = {"params": {}, "ports": {}, "sigs": {}, "drivers": {}, "conns": {},
                   "asserts": {}}
    if body_id is None:
        return facts
    for rel, name, kind, dirn, type_, value in ix.q(
            "SELECT rel, name, kind, dir, type, value FROM sym WHERE body_id=?",
            (body_id,)):
        if kind in ("param", "typeparam") and rel == name:
            facts["params"][name] = value
        elif kind == "ifport":
            facts["ports"][name] = ("interface", type_)
        elif kind in ("net", "var"):
            if dirn is not None and rel == name:
                facts["ports"][name] = (dirn, type_)
            else:
                facts["sigs"][rel] = (kind, type_)
    target = "coalesce(s.rel, a.fkind || ':' || a.fa || coalesce(':' || a.fb, ''))"
    ctrl: dict[int, set] = {}
    for ctx_id, name, lo, hi in ix.q(
            f"SELECT a.ctx_id, {target}, a.lo, a.hi FROM ctrl a JOIN ctx c ON c.id=a.ctx_id "
            "LEFT JOIN sym s ON s.id=a.sym_id WHERE c.body_id=?", (body_id,)):
        ctrl.setdefault(ctx_id, set()).add((name, lo, hi))
    parents = dict(ix.q("SELECT id, parent FROM ctx WHERE body_id=?", (body_id,)))
    chains: dict[int | None, frozenset] = {None: frozenset()}

    def chain(ctx_id: int | None) -> frozenset:
        todo = []
        cur = ctx_id
        while cur not in chains:
            todo.append(cur)
            cur = parents.get(cur)
        for c in reversed(todo):
            chains[c] = chains[parents.get(c)] | frozenset(ctrl.get(c, ()))
        return chains[ctx_id]

    flows = {r[0]: r[1:] for r in ix.q(
        "SELECT f.id, p.kind, p.clock, f.kind, f.value, f.ctx_id FROM flow f "
        "JOIN proc p ON p.id=f.proc_id WHERE f.body_id=?", (body_id,))}
    touched: dict[int, dict[str, set]] = {}
    for flow_id, role, name, lo, hi in ix.q(
            f"SELECT a.flow_id, a.role, {target}, a.lo, a.hi FROM access a "
            "JOIN flow f ON f.id=a.flow_id LEFT JOIN sym s ON s.id=a.sym_id "
            "WHERE f.body_id=?", (body_id,)):
        touched.setdefault(flow_id, {}).setdefault(role, set()).add((name, lo, hi))
    for flow_id, (pkind, clock, fkind, value, ctx_id) in flows.items():
        t = touched.get(flow_id, {})
        reads = frozenset(t.get("r", ()))
        conds = chain(ctx_id) | frozenset(t.get("c", ()))
        if fkind is not None:
            key = (fkind, clock or "", reads, conds)
            facts["asserts"][key] = facts["asserts"].get(key, 0) + 1
            continue
        for name, lo, hi in t.get("w", ()):
            facts["drivers"].setdefault(name, set()).add(
                (pkind, clock or "", value or "", lo, hi, reads, conds))
    for crel, port, dirn, expr, cid in ix.q(
            "SELECT c.rel, k.port, k.dir, k.expr, k.id FROM conn k JOIN child c "
            "ON c.id=k.child_id WHERE k.body_id=?", (body_id,)):
        facts["conns"][(crel, port)] = expr
        if dirn in ("out", "inout"):
            for name, lo, hi in ix.q(
                    f"SELECT {target}, a.lo, a.hi FROM conn_sym a LEFT JOIN sym s "
                    "ON s.id=a.sym_id WHERE a.conn_id=?", (cid,)):
                facts["drivers"].setdefault(name, set()).add(
                    ("port", f"{crel}.{port}", "", lo, hi, frozenset(), frozenset()))
    for port, kind, ref in ix.q(
            "SELECT i.port, i.kind, i.ref FROM child_ifconn i JOIN child c ON c.id=i.child_id "
            "WHERE c.body_id=?", (body_id,)):
        facts["conns"].setdefault(("(interface)", port), f"{kind}:{ref}")
    return facts


def driver_text(d: tuple) -> str:
    kind, clock, value, lo, hi, reads, conds = d
    if kind == "port":
        return f"output {clock} of an instance"
    text = kind + (f" @({clock})" if clock else "")
    if lo is not None:
        text += f" [bits {hi}:{lo}]"
    if value:
        text += f" = {value}"
    names = sorted({r[0] for r in reads})
    if names:
        text += " from " + " ".join(names[:6]) + (f" +{len(names) - 6}" if len(names) > 6
                                                  else "")
    cnames = sorted({c[0] for c in conds})
    if cnames:
        text += " if " + " ".join(cnames[:6]) + (f" +{len(cnames) - 6}" if len(cnames) > 6
                                                 else "")
    return text


def compare(a: dict, b: dict) -> list[tuple[str, str, str, dict]]:
    """Changes from elaboration a to b: (tag, name relative to the instance, text, data)."""
    out = []

    def keyed(kind: str, tag: str, show) -> None:
        old, new = a[kind], b[kind]
        for name in sorted(set(old) | set(new), key=str):
            label = name if isinstance(name, str) else ".".join(name)
            if name not in old:
                out.append((f"+{tag}", label, show(new[name]), dict(new=show(new[name]))))
            elif name not in new:
                out.append((f"-{tag}", label, show(old[name]), dict(old=show(old[name]))))
            elif old[name] != new[name]:
                out.append((f"~{tag}", label, f"{show(old[name])} -> {show(new[name])}",
                            dict(old=show(old[name]), new=show(new[name]))))

    keyed("params", "param", lambda v: str(v))
    keyed("ports", "port", lambda v: f"{v[0]} {v[1] or ''}".strip())
    keyed("sigs", "signal", lambda v: f"{v[0]} {v[1] or ''}".strip())
    keyed("conns", "conn", lambda v: "(unconnected)" if v is None else str(v))
    for name in sorted(set(a["drivers"]) & set(b["drivers"])):
        old, new = a["drivers"][name], b["drivers"][name]
        if old == new:
            continue
        gone = sorted(driver_text(d) for d in old - new)
        came = sorted(driver_text(d) for d in new - old)
        lines = [f"- {t}" for t in gone[:4]] + [f"+ {t}" for t in came[:4]]
        more = max(len(gone) - 4, 0) + max(len(came) - 4, 0)
        if more:
            lines.append(f"... +{more} more")
        out.append(("~drivers", name, f"{len(old)} -> {len(new)} drivers\n      "
                    + "\n      ".join(lines), dict(removed=gone, added=came)))
    for name in sorted(set(a["drivers"]) ^ set(b["drivers"])):
        if name in a["sigs"] and name in b["sigs"] or name in a["ports"] and name in b["ports"]:
            had = name in a["drivers"]
            ds = sorted(driver_text(d) for d in (a if had else b)["drivers"][name])
            out.append(("~drivers", name,
                        ("no longer driven, was: " if had else "now driven: ") + "; ".join(
                            ds[:3]), dict(removed=ds if had else [], added=[] if had else ds)))
    na, nb = sum(a["asserts"].values()), sum(b["asserts"].values())
    if a["asserts"] != b["asserts"]:
        lost = sum(max(n - b["asserts"].get(k, 0), 0) for k, n in a["asserts"].items())
        new = sum(max(n - a["asserts"].get(k, 0), 0) for k, n in b["asserts"].items())
        out.append(("~asserts", "(assertions)", f"{na} -> {nb}: {new} added or changed, "
                    f"{lost} removed or changed", dict(old=na, new=nb)))
    return out


def diff(ix: Index, out, old_path: str, root: str | None) -> None:
    """What changed from the index at old_path to this one."""
    try:
        old = Index(old_path)
    except Exception as ex:
        raise QueryError(f"cannot open the older index: {ex}") from ex
    old.cwd = ix.cwd
    out.head(f"from {old_path} (built {old.meta('built')}, tops {old.meta('tops')}) "
             f"to this index (built {ix.meta('built')}, tops {ix.meta('tops')})")
    counts: dict[str, int] = {}

    def row(tag: str, text: str, **data) -> None:
        counts[tag] = counts.get(tag, 0) + 1
        out.row(f"{tag:9} {text}", change=tag, **data)

    def inside(path: str) -> bool:
        return not root or path == root or path.startswith(root + ".")

    # definitions
    d_old = {r[0]: r[1] for r in old.q("SELECT name, kind FROM def")}
    d_new = {r[0]: (r[1], r[2], r[3]) for r in ix.q("SELECT name, kind, file_id, line FROM def")}
    if not root:
        for name in sorted(set(d_new) - set(d_old)):
            kind, fid, line = d_new[name]
            row("+module", f"{kind} {name}  ({ix.at(fid, line)})", name=name)
        for name in sorted(set(d_old) - set(d_new)):
            row("-module", f"{d_old[name]} {name}", name=name)

    # instances
    sql = ("SELECT i.path, i.def_name, i.body_id, p.path FROM inst i "
           "LEFT JOIN inst p ON p.id=i.parent")
    i_old = {r[0]: r[1:] for r in old.q(sql) if inside(r[0])}
    i_new = {r[0]: r[1:] for r in ix.q(sql) if inside(r[0])}
    if root and not i_old and not i_new:
        raise QueryError(f"no instance at '{root}' in either index")
    for tag, mine, other, src in (("+inst", i_new, i_old, ix), ("-inst", i_old, i_new, old)):
        gone = set(mine) - set(other)
        for path in sorted(gone):
            module, body_id, parent = mine[path]
            if parent in gone:
                continue  # reported with the instance above it
            below = sum(1 for p in gone if p.startswith(path + "."))
            params = src.params_text(body_id, 4)
            row(tag, f"{path}  {module}" + (f"  [{params}]" if params else "")
                + (f"  (+{below} below)" if below else ""),
                signal=path, module=module, below=below)

    # instances in both: compare their elaborations, once per pair
    facts_old: dict = {}
    facts_new: dict = {}
    pairs: dict[tuple, list[str]] = {}
    for path in sorted(set(i_old) & set(i_new)):
        if i_old[path][0] != i_new[path][0]:
            row("~inst", f"{path}  module {i_old[path][0]} -> {i_new[path][0]}",
                signal=path, old=i_old[path][0], new=i_new[path][0])
            continue
        pairs.setdefault((i_old[path][1], i_new[path][1]), []).append(path)
    for (bo, bn), paths in sorted(pairs.items(), key=lambda kv: kv[1][0]):
        if bo not in facts_old:
            facts_old[bo] = body_facts(old, bo)
        if bn not in facts_new:
            facts_new[bn] = body_facts(ix, bn)
        if facts_old[bo] == facts_new[bn]:
            continue
        also = f"  (and {len(paths) - 1} more instances)" if len(paths) > 1 else ""
        for tag, name, text, data in compare(facts_old[bo], facts_new[bn]):
            row(tag, f"{paths[0]}.{name}  {text}{also}", signal=f"{paths[0]}.{name}",
                instances=len(paths), **data)
    if not counts:
        out.note("(no structural difference: same instances, parameters, ports, signals, "
                 "drivers and connections)")
    else:
        out.note("changes: " + ", ".join(f"{n} {tag}" for tag, n in counts.items()))
        out.note("legend: + added, - removed, ~ changed; a change inside a module is listed "
                 "once per elaboration, on its first instance")
