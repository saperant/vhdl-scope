"""Structural analyses on top of the tracer: clock and reset domain crossings, findings
(combinational loops, multiple drivers, undriven and unread signals, floating inputs, flops
without a reset value) and state machines.

They read the same facts as the trace commands. None of them is a sign-off tool: each
says what it looked at and where it can be wrong.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .core import Index, Inst, Node, QueryError, Sym, make_node, overlaps
from .trace import Tracer

UNKNOWN = "?"
PROCEDURAL = ("process", "function", "task")


def scope_insts(ix: Index, root: str | None) -> tuple[list[Inst], str | None]:
    """The instances a command looks at: one instance and everything below it, or the
    whole design. Returns them with a note when the name matched several instances."""
    if not root:
        return [Inst(*r) for r in ix.q("SELECT * FROM inst ORDER BY id")], None
    found = ix.find_insts(root)
    if not found:
        raise QueryError(f"no instance or entity matches '{root}'")
    note = None
    if len(found) > 1 and ix.inst_by_path(root) is None:
        note = f"note: {len(found)} instances match; showing those below {found[0].path}"
    top = found[0]
    rows = ix.q("SELECT * FROM inst WHERE id=? OR substr(path, 1, ?)=? ORDER BY id",
                (top.id, len(top.path) + 1, top.path + "."))
    return [Inst(*r) for r in rows], note


# --------------------------------------------------------------------- domains


class Domains:
    """Clock (or asynchronous reset) domain of registers, and for any signal the domains
    of the registers that reach it through combinational logic."""

    def __init__(self, ix: Index, tr: Tracer, *, resets: bool = False):
        self.ix, self.tr, self.resets = ix, tr, resets
        self.memo: dict[tuple, dict[str, Node]] = {}
        self._flows: dict[int, list] = {}

    def split(self, edge) -> tuple[list[Node], list[Node]]:
        """(clocks, asynchronous resets) of an edge of a clocked process: the signals of
        its event control that the process does not test, and those it does."""
        tested = {n.signal for r, n in edge.ends if r == "c"}
        ks = [n for r, n in edge.ends if r == "k"]
        return ([n for n in ks if n.signal not in tested],
                [n for n in ks if n.signal in tested])

    def label(self, edge) -> str:
        clocks, resets = self.split(edge)
        roots = sorted({self.ix.label(self.tr.source(n)) for n in (resets if self.resets
                                                                   else clocks)})
        if not roots:
            return "-" if self.resets else UNKNOWN
        return "+".join(roots)

    def step(self, node: Node) -> tuple[dict[str, Node] | None, list[Node]]:
        edges = self.tr.drivers(node, clocks=True)
        seq = [e for e in edges if e.seq]
        if seq:
            whole = make_node(node.inst, node.sym)
            return {self.label(e): whole for e in seq}, []
        return None, [n for e in edges for r, n in e.ends if r != "k"]

    def sources(self, start: Node) -> dict[str, Node]:
        """domain -> one register of that domain that feeds `start` combinationally.

        A depth-first walk that finds strongly connected components on the way (Tarjan):
        every signal of a combinational loop has the same answer, and each signal is
        expanded once however many registers ask for it."""
        memo = self.memo
        if start.key in memo:
            return memo[start.key]
        index: dict[tuple, int] = {}
        low: dict[tuple, int] = {}
        acc: dict[tuple, dict[str, Node]] = {}
        on_stack: set[tuple] = set()
        stack: list[tuple] = []
        frames: list[list] = []

        def push(node: Node) -> None:
            k = node.key
            index[k] = low[k] = len(index)
            stack.append(k)
            on_stack.add(k)
            term, succ = self.step(node)
            acc[k] = dict(term) if term else {}
            frames.append([k, succ, 0])

        push(start)
        while frames:
            frame = frames[-1]
            k, succ, i = frame
            if i < len(succ):
                frame[2] += 1
                nxt = succ[i]
                nk = nxt.key
                if nk in memo:
                    for dom, reg in memo[nk].items():
                        acc[k].setdefault(dom, reg)
                elif nk not in index:
                    push(nxt)
                elif nk in on_stack:
                    low[k] = min(low[k], index[nk])
                continue
            frames.pop()
            if frames:
                pk = frames[-1][0]
                low[pk] = min(low[pk], low[k])
                for dom, reg in acc[k].items():
                    acc[pk].setdefault(dom, reg)
            if low[k] == index[k]:
                while True:
                    m = stack.pop()
                    on_stack.discard(m)
                    memo[m] = acc[k]
                    if m == k:
                        break
        return memo[start.key]

    def seq_flows(self, body_id: int) -> list:
        got = self._flows.get(body_id)
        if got is None:
            got = self.ix.q(
                "SELECT f.id, f.file_id, f.line FROM flow f JOIN proc p ON p.id=f.proc_id "
                "WHERE f.body_id=? AND f.kind IS NULL AND p.seq=1 ORDER BY f.id", (body_id,))
            self._flows[body_id] = got
        return got


@dataclass
class Crossing:
    dst: Node
    src: Node
    src_domain: str
    dst_domain: str
    kind: str  # sync, 1-flop, logic; for a reset crossing: reset
    file_id: int | None
    line: int | None
    via: Node | None = None  # the signal of the destination's assignment that leads back


def crossings(ix: Index, insts: list[Inst], *, resets: bool = False,
              binds: bool = True) -> list[Crossing]:
    """Registers whose input comes from a register of another clock domain (or, with
    resets, from a register with an asynchronous reset they do not share)."""
    tr = Tracer(ix, skip_binds=not binds)
    dom = Domains(ix, tr, resets=resets)
    out: dict[tuple, Crossing] = {}
    for inst in insts:
        if inst.body_id is None or (not binds and tr.in_bind(inst)):
            continue
        for flow_id, file_id, line in dom.seq_flows(inst.body_id):
            edge = tr.flow_edge(inst, flow_id, ("w", "r", "c", "k"))
            mine = dom.label(edge)
            if mine == UNKNOWN:
                continue
            event = {n.signal for r, n in edge.ends if r == "k"}
            dsts = [n for r, n in edge.ends if r == "w"]
            own = {n.signal for n in dsts}
            ins = [(r, n) for r, n in edge.ends if r in ("r", "c") and n.signal not in event]
            mine_set = set(mine.split("+"))
            for role, sig in ins:
                if sig.signal in own:
                    continue  # the register reads itself
                for label, reg in dom.sources(sig).items():
                    if label == mine or label in (UNKNOWN, "-"):
                        continue
                    if resets and set(label.split("+")) <= mine_set:
                        continue
                    for d in dsts:
                        key = (d.signal, label)
                        if key in out:
                            continue
                        kind = "reset" if resets else classify(tr, dom, edge, role, sig, reg,
                                                              d, mine, own)
                        out[key] = Crossing(make_node(d.inst, d.sym), reg, label, mine, kind,
                                            file_id, line, sig)
    return list(out.values())


def classify(tr: Tracer, dom: Domains, edge, role: str, sig: Node, reg: Node, dst: Node,
             mine: str, own: set) -> str:
    """How a clock crossing arrives at its first register.

    sync: straight from one register of the other domain, and this register goes straight
    into another one of its own domain (or shifts within itself): a two-flop synchronizer.
    1-flop: straight from one register, but no second stage was found.
    logic: through combinational logic, or as a condition (an enable, a select)."""
    event = {n.signal for r, n in edge.ends if r == "k"}
    reads = {n.signal for r, n in edge.ends if r == "r" and n.signal not in own}
    ctrl = {n.signal for r, n in edge.ends if r == "c" and n.signal not in event
            and n.signal not in own}
    if role != "r" or len(reads) != 1 or ctrl:
        return "logic"
    if tr.source(sig).signal != reg.signal:
        return "logic"
    if any(n.signal in own for r, n in edge.ends if r == "r"):
        return "sync"  # q <= {q[0], d}
    return "sync" if next_flop(tr, dom, dst, mine) else "1-flop"


def next_flop(tr: Tracer, dom: Domains, node: Node, mine: str, limit: int = 40) -> bool:
    """Whether a register feeds another register of the same domain with nothing but
    wires in between."""
    todo = [make_node(node.inst, node.sym)]
    seen = {todo[0].key}
    while todo and len(seen) <= limit:
        cur = todo.pop()
        for e in tr.loads(cur):
            if e.flow_id is not None:
                _, rows = tr.flow_rows(e.flow_id, ("r",))
                if len({row[:4] for _, row in rows}) != 1:
                    continue
                if e.seq:
                    full = tr.flow_edge(e.ctx, e.flow_id, ("c", "k"))
                    if dom.label(full) == mine:
                        return True
                    continue
                if e.kind != "assign":
                    continue
            elif e.kind != "port":
                continue
            for _, nxt in e.ends:
                if nxt.key not in seen:
                    seen.add(nxt.key)
                    todo.append(nxt)
    return False


# -------------------------------------------------------------------- findings

CATEGORIES = {
    "loop": "combinational loop",
    "multidriven": "variable assigned by more than one process",
    "undriven": "read but never driven",
    "floating": "input port left unconnected",
    "latch": "signal that keeps its value on some path of a combinational process",
    "noreset": "flop that is never assigned a constant (no reset value)",
    "unread": "driven but never read",
}


@dataclass
class Finding:
    category: str
    path: str  # the signal (or port of an instance)
    text: str
    file_id: int | None
    line: int | None
    count: int = 1  # instances that share it
    more: list[str] = field(default_factory=list)


def findings(ix: Index, insts: list[Inst], only: set[str] | None = None,
             binds: bool = True) -> list[Finding]:
    want = set(CATEGORIES) if not only else only
    tr = Tracer(ix, skip_binds=not binds)
    if not binds:
        insts = [i for i in insts if not tr.in_bind(i)]
    out: list[Finding] = []
    if "loop" in want:
        out += loops(ix, tr, insts)
    # the rest is found per elaboration and checked on its first instance here (on every
    # instance for an interface, whose signals are driven by whoever it is connected to)
    by_body: dict[int, list[Inst]] = {}
    for i in insts:
        if i.body_id is not None:
            by_body.setdefault(i.body_id, []).append(i)
    kinds = {r[0]: r[1] for r in ix.q("SELECT id, kind FROM body")}
    for body_id, members in by_body.items():
        each = members if kinds.get(body_id) == "interface" else members[:1]
        n = 1 if len(each) > 1 else len(members)
        if "multidriven" in want:
            out += multidriven(ix, body_id, members[0], n)
        if "floating" in want:
            out += floating(ix, body_id, members[0], n)
        if "latch" in want:
            out += latches(ix, body_id, members[0], n)
        if "noreset" in want:
            out += noreset(ix, body_id, members[0], n)
        for inst in each:
            if "undriven" in want:
                out += undriven(ix, tr, body_id, inst, n)
            if "unread" in want:
                out += unread(ix, tr, body_id, inst, n)
    order = {c: n for n, c in enumerate(CATEGORIES)}
    out.sort(key=lambda f: order[f.category])
    return out


def loops(ix: Index, tr: Tracer, insts: list[Inst]) -> list[Finding]:
    """Strongly connected components of the combinational signal graph."""
    comb: dict[tuple, list] = {}

    def edges_of(node: Node) -> list:
        got = comb.get(node.key)
        if got is None:
            # an inout port connects both ways by nature: that is a bus, not a loop
            got = [e for e in tr.drivers(node)
                   if not e.seq and e.kind not in ("always_latch", "initial", "final",
                                                   "blackbox", "alias")
                   and not (e.kind == "port" and (node.sym.dir == "inout" or any(
                       n.sym.dir == "inout" for _, n in e.ends)))]
            comb[node.key] = got
        return got

    index: dict[tuple, int] = {}
    low: dict[tuple, int] = {}
    nodes: dict[tuple, Node] = {}
    on_stack: set[tuple] = set()
    stack: list[tuple] = []
    found: list[list[tuple]] = []

    def run(start: Node) -> None:
        frames: list[list] = []

        def push(node: Node) -> None:
            k = node.key
            nodes[k] = node
            index[k] = low[k] = len(index)
            stack.append(k)
            on_stack.add(k)
            frames.append([k, [n for e in edges_of(node) for _, n in e.ends], 0, False])

        push(start)
        while frames:
            frame = frames[-1]
            k, succ, i, _ = frame
            if i < len(succ):
                frame[2] += 1
                nxt = succ[i]
                nk = nxt.key
                if nk == k:
                    frame[3] = True
                elif nk not in index:
                    push(nxt)
                elif nk in on_stack:
                    low[k] = min(low[k], index[nk])
                continue
            frames.pop()
            if frames:
                pk = frames[-1][0]
                low[pk] = min(low[pk], low[k])
            if low[k] == index[k]:
                members = []
                while True:
                    m = stack.pop()
                    on_stack.discard(m)
                    members.append(m)
                    if m == k:
                        break
                if len(members) > 1 or frame[3]:
                    found.append(members)

    for inst in insts:
        if inst.body_id is None:
            continue
        for r in ix.q("SELECT * FROM sym WHERE body_id=? AND kind IN ('net','var') ORDER BY id",
                      (inst.body_id,)):
            node = make_node(inst, Sym(*r))
            if node.key not in index:
                run(node)

    out = []
    for members in found:
        inside = set(members)
        procs: set[tuple] = set()
        widened = False
        where = None
        for k in members:
            for e in edges_of(nodes[k]):
                if not any(n.key in inside for _, n in e.ends):
                    continue
                widened = widened or e.widened
                if e.flow_id is None:
                    procs.add(("port", e.file_id, e.line))
                else:
                    pid = ix.one("SELECT proc_id FROM flow WHERE id=?", (e.flow_id,))[0]
                    procs.add((e.kind, e.ctx.id if e.ctx else None, pid))
                if where is None or (e.file_id, e.line) < where:
                    where = (e.file_id, e.line)
        if len(procs) == 1 and next(iter(procs))[0] in (*PROCEDURAL, "gate"):
            # one process that reads a variable it assigned earlier (v := x; v := v or m):
            # an order of statements, not a loop
            continue
        names = sorted({ix.label(nodes[k]) for k in members})
        text = f"combinational loop through {len(names)} signals" if len(names) > 1 \
            else "combinational loop: the signal depends on itself"
        if widened:
            text += " [widened: crosses a port connected to an expression, may be false]"
        out.append(Finding("loop", names[0], text, where[0] if where else None,
                           where[1] if where else None, 1, names[1:]))
    out.sort(key=lambda f: f.path)
    return out


def multidriven(ix: Index, body_id: int, inst: Inst, n: int) -> list[Finding]:
    rows = ix.q(
        "SELECT a.sym_id, a.lo, a.hi, f.proc_id, p.kind, f.file_id, f.line FROM access a "
        "JOIN flow f ON f.id=a.flow_id JOIN proc p ON p.id=f.proc_id "
        "WHERE f.body_id=? AND a.role='w' AND a.sym_id IS NOT NULL "
        "AND p.kind NOT IN ('initial','final','function','task','gate','alias')", (body_id,))
    rows += [(r[0], r[1], r[2], -r[3], "port", r[4], r[5]) for r in ix.q(
        "SELECT c.sym_id, c.lo, c.hi, k.id, k.file_id, k.line FROM conn_sym c "
        "JOIN conn k ON k.id=c.conn_id WHERE k.body_id=? AND k.dir='out' "
        "AND c.sym_id IS NOT NULL", (body_id,))]
    by_sym: dict[int, list] = {}
    for r in rows:
        by_sym.setdefault(r[0], []).append(r)
    out = []
    for sym_id, ws in by_sym.items():
        if len({w[3] for w in ws}) < 2:
            continue
        sym = ix.sym(sym_id)
        if sym.kind != "var":
            continue  # a net may have several drivers (a tri-state bus)
        clash: dict[int, tuple] = {}
        for a in ws:
            for b in ws:
                if a[3] != b[3] and overlaps(a[1], a[2], b[1], b[2]):
                    clash.setdefault(a[3], a)
        if len(clash) < 2:
            continue
        sites = sorted({(w[5] or 0, w[6] or 0, w[4]) for w in clash.values()})
        text = f"assigned by {len(clash)} processes: " + ", ".join(
            f"{k} at {ix.at(f or None, ln)}" for f, ln, k in sites[:4]) + (
                f", +{len(sites) - 4} more" if len(sites) > 4 else "")
        out.append(Finding("multidriven", f"{inst.path}.{sym.rel}", text, sites[0][0] or None,
                           sites[0][1], n))
    return out


def floating(ix: Index, body_id: int, inst: Inst, n: int) -> list[Finding]:
    out = []
    for port, rel, module, fid, line in ix.q(
            "SELECT k.port, c.rel, c.def_name, k.file_id, k.line FROM conn k "
            "JOIN child c ON c.id=k.child_id WHERE k.body_id=? AND k.dir='in' "
            "AND k.expr IS NULL AND c.bind IS NULL ORDER BY k.id", (body_id,)):
        out.append(Finding("floating", f"{inst.path}.{rel}.{port}",
                           f"input {port} of {module} is not connected", fid, line, n))
    return out


def latches(ix: Index, body_id: int, inst: Inst, n: int) -> list[Finding]:
    """Signals of a process without a clock that some path through the process leaves
    unassigned: an `if` without `else` around every assignment. A case is complete in VHDL,
    so it covers when every alternative assigns."""
    out = []
    for pid, pfile, pline, pend in ix.q(
            "SELECT id, file_id, line, end_line FROM proc WHERE body_id=? AND kind='process' "
            "AND seq=0", (body_id,)):
        below: dict[int | None, list] = {}
        for cid, parent, kind in ix.q("SELECT id, parent, kind FROM ctx WHERE proc_id=?",
                                      (pid,)):
            below.setdefault(parent, []).append((cid, kind))
        writes = ix.q(
            "SELECT f.ctx_id, a.sym_id, a.lo, a.hi, f.file_id, f.line FROM flow f "
            "JOIN access a ON a.flow_id=f.id WHERE f.proc_id=? AND a.role='w' "
            "AND a.sym_id IS NOT NULL AND f.kind IS NULL ORDER BY f.id", (pid,))
        done: set[int] = set()
        for _ctx, sym_id, lo, hi, fid, line in writes:
            if sym_id in done:
                continue
            sym = ix.sym(sym_id)
            if sym.file_id == pfile and pline <= (sym.line or 0) <= (pend or pline):
                done.add(sym_id)  # a variable of the process
                continue
            # the levels with an assignment that covers this one
            at = {w[0] for w in writes if w[1] == sym_id and (
                w[2] is None or (lo is not None and w[2] <= lo and w[3] >= hi))}

            def assigned(level, at=at, below=below) -> bool:
                if level in at:
                    return True
                for cid, kind in below.get(level, ()):
                    if kind == "if":
                        other = [c for c, k in below.get(cid, ()) if k == "else"]
                        if other and assigned(cid) and assigned(other[0]):
                            return True
                    elif kind == "case":
                        items = [c for c, k in below.get(cid, ()) if k in ("item", "default")]
                        if items and all(assigned(c) for c in items):
                            return True
                return False

            if not assigned(None):
                done.add(sym_id)
                part = ix.label(make_node(inst, sym, lo, hi))
                out.append(Finding("latch", part, "not assigned on every path of the "
                                   "process: it keeps its value (a latch)", fid, line, n))
    return out


def noreset(ix: Index, body_id: int, inst: Inst, n: int) -> list[Finding]:
    out = []
    for sym_id, fid, line in ix.q(
            "SELECT a.sym_id, min(f.file_id), min(f.line) FROM access a "
            "JOIN flow f ON f.id=a.flow_id JOIN proc p ON p.id=f.proc_id "
            "WHERE f.body_id=? AND p.seq=1 AND a.role='w' AND f.kind IS NULL "
            "AND a.sym_id IS NOT NULL GROUP BY a.sym_id HAVING sum(f.value IS NOT NULL)=0 "
            "ORDER BY 3", (body_id,)):
        sym = ix.sym(sym_id)
        t = ix.tinfo(sym.type_id)
        if t is not None and t[0] == "u":
            continue  # a memory
        if ix.one("SELECT 1 FROM access a JOIN flow f ON f.id=a.flow_id WHERE a.sym_id=? "
                  "AND a.role='w' AND f.value IS NOT NULL LIMIT 1", (sym_id,)):
            continue  # an initial value
        out.append(Finding("noreset", f"{inst.path}.{sym.rel}",
                           f"flop x{sym.width or 1} is never assigned a constant",
                           fid, line, n))
    return out


# types that are not hardware signals: events, strings, real numbers (class handles,
# queues and covergroups have no width and are left out by that)
SOFT_TYPE = re.compile(r"^(event|string|chandle|real|shortreal|realtime|time|class\b|"
                       r"virtual\b|mailbox|semaphore|process)")


def plain_signals(ix: Index, body_id: int, where: str) -> list[Sym]:
    return [s for s in (Sym(*r) for r in ix.q(
        f"SELECT * FROM sym s WHERE s.body_id=? AND s.kind IN ('net','var') AND {where} "
        "ORDER BY s.id", (body_id,))) if s.width and not SOFT_TYPE.match(s.type or "")]


def undriven(ix: Index, tr: Tracer, body_id: int, inst: Inst, n: int) -> list[Finding]:
    out = []
    for sym in plain_signals(
            ix, body_id,
            "(s.dir IS NULL OR s.dir='out') "
            "AND NOT EXISTS (SELECT 1 FROM access a WHERE a.sym_id=s.id AND a.role='w') "
            "AND NOT EXISTS (SELECT 1 FROM conn_sym c JOIN conn k ON k.id=c.conn_id "
            "WHERE c.sym_id=s.id AND (k.dir IS NULL OR k.dir!='in'))"):
        node = make_node(inst, sym)
        if tr.drivers(node):
            continue
        if sym.dir == "out":
            text = "output port is never driven"
        elif tr.loads(node, clocks=True):
            text = "read but never driven"
        else:
            continue  # nothing reads it either: `unread` lists it as unused
        out.append(Finding("undriven", node.path, text, sym.file_id, sym.line, n))
    return out


def unread(ix: Index, tr: Tracer, body_id: int, inst: Inst, n: int) -> list[Finding]:
    out = []
    for sym in plain_signals(
            ix, body_id,
            "s.dir IS NULL AND lower(s.name) NOT LIKE '%unused%' "
            "AND NOT EXISTS (SELECT 1 FROM access a WHERE a.sym_id=s.id AND a.role!='w') "
            "AND NOT EXISTS (SELECT 1 FROM ctrl c WHERE c.sym_id=s.id) "
            "AND NOT EXISTS (SELECT 1 FROM ref r WHERE r.sym_id=s.id AND r.role NOT IN "
            "('w','p')) "
            "AND NOT EXISTS (SELECT 1 FROM conn_sym c JOIN conn k ON k.id=c.conn_id "
            "WHERE c.sym_id=s.id AND (k.dir IS NULL OR k.dir!='out'))"):
        node = make_node(inst, sym)
        if tr.loads(node, clocks=True):
            continue
        text = "driven but never read" if tr.drivers(node) else "unused: never driven, never read"
        out.append(Finding("unread", node.path, text, sym.file_id, sym.line, n))
    return out


# -------------------------------------------------------------- state machines


@dataclass
class Transition:
    src: str  # a state name, several joined by ", ", or * for any state
    dst: str  # a state name, or the right-hand side as written
    cond: str | list
    file_id: int | None
    line: int | None
    const: bool = True  # the next state is a constant, not an expression


@dataclass
class Fsm:
    reg: Sym
    next: Sym | None
    type: str | None
    states: list[tuple[str, str | None]]
    reset: str | None
    transitions: list[Transition]
    notes: list[str]
    field: str | None = None  # the member of a record register that holds the state
    part: tuple | None = None  # its bit range in the register
    next_part: tuple | None = None  # and in `next`


def chain(ix: Index, ctx_id: int | None) -> list[tuple]:
    """The condition levels around a flow, outermost first: (id, kind, text)."""
    out = []
    while ctx_id is not None:
        parent, kind, text = ix.one("SELECT parent, kind, text FROM ctx WHERE id=?", (ctx_id,))
        out.append((ctx_id, kind, text))
        ctx_id = parent
    out.reverse()
    return out


def fsms(ix: Index, body_id: int) -> list[Fsm]:
    """State registers of one elaboration and the transitions written for them."""
    out = []
    regs = [r[0] for r in ix.q(
        "SELECT DISTINCT a.sym_id FROM access a JOIN flow f ON f.id=a.flow_id "
        "JOIN proc p ON p.id=f.proc_id WHERE f.body_id=? AND p.seq=1 AND a.role='w' "
        "AND f.kind IS NULL AND a.sym_id IS NOT NULL ORDER BY a.sym_id", (body_id,))]
    seq_written = set(regs)
    for sym_id in regs:
        reg = ix.sym(sym_id)
        t = ix.tinfo(reg.type_id)
        if reg.kind != "var" or (t is not None and t[0] == "u"):
            continue
        states = []
        if reg.type:
            states = enum_states(ix, reg.type, body_id)
        got = fsm_of(ix, reg, states, seq_written)
        if got is not None:
            out.append(got)
        if t is not None and t[0] == "s":
            for field, lo, hi, tname in ix.q(
                    "SELECT name, lo, hi, tname FROM field WHERE type_id=? ORDER BY lo DESC",
                    (reg.type_id,)):
                states = enum_states(ix, tname, body_id) if tname else []
                if states:
                    got = field_fsm(ix, reg, field, lo, hi, tname, states, seq_written)
                    if got is not None:
                        out.append(got)
    return out


def enum_states(ix: Index, type_name: str, body_id: int) -> list:
    return [(r[0], r[1]) for r in ix.q(
        "SELECT name, min(value) FROM sym WHERE kind='enum' AND type=? AND (body_id=? "
        "OR body_id IN (SELECT id FROM body WHERE kind IN ('package','unit'))) "
        "GROUP BY name ORDER BY min(id)", (type_name, body_id))]


def flows_writing(ix: Index, sym_id: int) -> list:
    return ix.q(
        "SELECT DISTINCT f.id, f.file_id, f.line, f.ctx_id, f.value, p.seq, p.kind "
        "FROM access a JOIN flow f ON f.id=a.flow_id JOIN proc p ON p.id=f.proc_id "
        "WHERE a.sym_id=? AND a.role='w' AND f.kind IS NULL ORDER BY f.id", (sym_id,))


def data_reads(ix: Index, flow_id: int) -> set:
    return {tuple(r) for r in ix.q(
        "SELECT sym_id, fkind, fa, fb FROM access WHERE flow_id=? AND role='r'", (flow_id,))}


def loose(text: str) -> bool:
    """Whether a condition has an || or ?: outside parentheses, so that joining it to
    others with && would change what it says."""
    depth = 0
    for n, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and (ch == "?" or text.startswith("||", n)):
            return True
    return False


def fsm_of(ix: Index, reg: Sym, states: list, seq_written: set) -> Fsm | None:
    mine = (reg.id, None, None, None)
    own = [f for f in flows_writing(ix, reg.id) if f[5]]
    # the next-state variable: the one signal the register is loaded from
    sources = set()
    for f in own:
        if f[4] is None:
            sources |= data_reads(ix, f[0]) - {mine}
    nxt = None
    if len(sources) == 1:
        sid = next(iter(sources))[0]
        if sid is not None and sid not in seq_written:
            cand = ix.sym(sid)
            if cand.kind == "var" and cand.type == reg.type and cand.body_id == reg.body_id:
                nxt = cand
    reset = None
    flows = own
    if nxt is not None:
        consts = [f[4] for f in own if f[4] is not None]
        reset = consts[0] if consts else None
        flows = [f for f in flows_writing(ix, nxt.id) if not f[5]]
    hold = {mine} | ({(nxt.id, None, None, None)} if nxt else set())
    return fsm_from(ix, reg, nxt, reg.type, states, flows, {reg.name, reg.rel}, hold, reset)


def flows_writing_part(ix: Index, sym_id: int, lo: int, hi: int) -> list:
    """Flows that write bits lo..hi of a signal: the columns of flows_writing, then
    copy and the range of the write."""
    return [tuple(r) for r in ix.q(
        "SELECT DISTINCT f.id, f.file_id, f.line, f.ctx_id, f.value, p.seq, p.kind, f.copy, "
        "a.lo, a.hi FROM access a JOIN flow f ON f.id=a.flow_id JOIN proc p ON p.id=f.proc_id "
        "WHERE a.sym_id=? AND a.role='w' AND f.kind IS NULL ORDER BY f.id", (sym_id,))
        if overlaps(lo, hi, r[8], r[9])]


def field_fsm(ix: Index, reg: Sym, field: str, lo: int, hi: int, tname: str, states: list,
              seq_written: set) -> Fsm | None:
    """A state machine whose state is one member of a record register: `r.state` of
    `r <= r_next`, with the next state written to a member of r_next, or of a variable
    that is copied into it."""
    stages = [(reg.id, lo, hi)]  # the register, then what it is loaded from, back to front
    flows: list = []
    reset = None
    nxt = None
    for depth in range(4):
        sym_id, slo, shi = stages[-1]
        written = [f for f in flows_writing_part(ix, sym_id, slo, shi)
                   if bool(f[5]) == (depth == 0)]
        direct, sources = [], set()
        for f in written:
            src = None
            if f[7] and f[4] is None:
                reads = ix.q("SELECT sym_id, lo, hi FROM access WHERE flow_id=? AND role='r'",
                             (f[0],))
                if len(reads) == 1 and reads[0][0] is not None:
                    at = (reads[0][1] or 0) + slo - (f[8] or 0)
                    src = (reads[0][0], at, at + shi - slo)
            if src is None:
                direct.append(f[:7])
            elif src not in stages:
                sources.add(src)
        follow = None
        if len(sources) == 1:
            cand = next(iter(sources))
            if cand[0] not in seq_written and ix.sym(cand[0]).body_id == reg.body_id:
                follow = cand
        if follow is None:
            flows += direct
            break
        if depth == 0:
            consts = [f[4] for f in direct if f[4] is not None]
            reset = consts[0] if consts else None
            nxt = ix.sym(follow[0])
        else:
            flows += direct
        stages.append(follow)
    hold = {(s[0], None, None, None) for s in stages}
    names = {f"{ix.sym(s[0]).name}.{field}" for s in stages}
    m = fsm_from(ix, reg, nxt, tname, states, flows, names, hold, reset)
    if m is not None:
        m.field, m.part = field, (lo, hi)
        m.next_part = stages[1][1:] if nxt is not None else None
    return m


def fsm_from(ix: Index, reg: Sym, nxt: Sym | None, type_name: str | None, states: list,
             flows: list, sel_names: set, hold: set, reset: str | None) -> Fsm | None:
    """The transitions that `flows` write: the conditions around each, and the state it
    is written under (a case over, or a comparison with, one of sel_names)."""
    sel_names = {n.lower() for n in sel_names}
    compare = re.compile(r"\(?\s*(?:" + "|".join(re.escape(n) for n in sorted(sel_names))
                         + r")\s*==?\s*([\w:]+)\s*\)?", re.I)
    names = {s[0] for s in states}
    transitions: list[Transition] = []
    selected = False
    for fid, file_id, line, ctx_id, value, _seq, _kind in flows:
        levels = chain(ix, ctx_id)
        src, conds, is_reset = "*", [], False
        negate = False
        for n, (cid, kind, text) in enumerate(levels):
            if kind == "if":
                # the else branch is a child level: look ahead for it
                negate = n + 1 < len(levels) and levels[n + 1][1] == "else"
                tests = {r[0] for r in ix.q("SELECT sym_id FROM ctrl WHERE ctx_id=?", (cid,))}
                event = {r[0] for r in ix.q(
                    "SELECT sym_id FROM access WHERE flow_id=? AND role='k'", (fid,))}
                if tests & event and not negate:
                    is_reset = True  # under `if (!rst_ni)` of the event control
                    continue
                if tests & event:
                    continue  # the else of the reset test: the normal case
                m = compare.fullmatch(text or "")
                if m and not negate:
                    src, selected = m.group(1).rsplit("::", 1)[-1], True
                elif text:
                    conds.append(f"!({text})" if negate else text)
            elif kind == "case" and not (n + 1 < len(levels) and levels[n + 1][1] in (
                    "item", "default")):
                conds.append(f"an item of case ({text})")
            elif kind in ("item", "default"):
                sel = levels[n - 1][2] if n else None
                over_state = sel is not None and sel.strip("() ").lower() in sel_names
                if over_state:
                    selected = True
                    src = text if kind == "item" else "default"
                elif sel and re.fullmatch(r"\(?\s*(1'b1|1'd1|1|'1)\s*\)?", sel):
                    # case (1'b1): the item is the condition
                    conds.append((text or "?") if kind == "item" else "no item of the case")
                elif kind == "item" and sel:
                    conds.append(f"{sel} == {text}")
                elif sel:
                    conds.append(f"{sel}: default")
        if value is None:
            reads = data_reads(ix, fid)
            if reads and reads <= hold:
                continue  # state_d = state_q: stay
            dst = ix.src(file_id, line, 60)
            dst = dst.split("=", 1)[-1].strip(" ;<") if "=" in dst else "(computed)"
        else:
            dst = value.rsplit("::", 1)[-1]
        if is_reset and nxt is None:
            reset = reset or dst
            continue
        transitions.append(Transition(src, dst, conds, file_id, line, value is not None))
    # a synchronous reset: `if (rst) state <= S; else ...` from any state. Its condition
    # says nothing new on the other transitions
    for t in list(transitions):
        if t.src == "*" and len(t.cond) == 1 and re.search(r"rst|reset|clear|clr|init",
                                                           t.cond[0], re.I):
            for other in transitions:
                other.cond = [c for c in other.cond if c != f"!({t.cond[0]})"]
            if reset is None:
                reset = f"{t.dst} (if {t.cond[0]})"
                transitions.remove(t)
    for t in transitions:
        t.cond = " && ".join(f"({c})" if len(t.cond) > 1 and loose(c) else c for c in t.cond)
    const = [t for t in transitions if t.const]
    if not states and not (selected and len({t.dst for t in const}) >= 2):
        return None  # not an enum, and not a case over itself with constant next states
    if not const:
        return None  # a copy of some other state, not a machine of its own
    notes = []
    if names:
        listed = set()
        for t in transitions:
            listed |= {s.strip().rsplit("::", 1)[-1] for s in t.src.split(",")}
        rest = sorted(names - listed, key=[s[0] for s in states].index)
        for t in transitions:
            if t.src == "default" and rest:
                t.src = ", ".join(rest) + " (default)"
        reached = {t.dst for t in transitions} | ({reset.split()[0].rsplit("::", 1)[-1]}
                                                  if reset else set())
        unreached = [s[0] for s in states if s[0] not in reached]
        if unreached and all(t.const for t in transitions):
            notes.append("never entered: " + ", ".join(unreached))
        if selected and "*" not in listed and not any("default" in t.src for t in transitions):
            stuck = [s[0] for s in states if s[0] not in listed and s[0] in reached]
            if stuck:
                notes.append("no way out written for: " + ", ".join(stuck))
    return Fsm(reg, nxt, type_name if states else None, states,
               reset.rsplit("::", 1)[-1] if reset and " " not in reset else reset,
               transitions, notes)
