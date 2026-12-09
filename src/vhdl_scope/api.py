"""Python interface to an index: hierarchy, signals, drivers, loads, cones, graphs.

    from vhdl_scope import Design

    d = Design.build(["-f", "files.f", "--top", "soc_top"])      # or Design.open()
    fifo = d.instance("soc_top.gen_chan[0].u_channel.u_fifo")
    fifo.params                      # {'Width': '8', 'Depth': '2'}
    for port in fifo.ports: ...      # Signal objects
    sig = d.signal("soc_top.sum_q")
    for step in sig.drivers():       # one assignment or port connection each
        step.kind, step.file, step.line, step.text, step.data, step.control
    g = d.graph("soc_top.u_bridge")  # networkx.DiGraph of the signal flow

Everything is read from the SQLite index; nothing here needs GHDL except `Design.build`.
Objects are light views: they compare equal when they denote the same thing, and all
relations (children, drivers, ...) are looked up when asked for.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass

from . import db
from .core import Index, Inst, Node, QueryError, Sym, make_node
from .trace import CHECKS, Edge, SearchLimit, Tracer

__all__ = ["Assertion", "ConeItem", "Crossing", "Design", "Finding", "Instance", "Module",
           "QueryError", "Register", "SearchLimit", "Signal", "StateMachine", "Step"]

ROLE_NAMES = {"r": "data", "c": "control", "k": "clock", "w": "write"}


class Instance:
    """One instance in the elaborated design (a module, interface or program instance)."""

    def __init__(self, design: Design, inst: Inst):
        self._d, self._i = design, inst

    def __repr__(self) -> str:
        return f"Instance({self.path!r}, module={self.module!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Instance) and other._i.id == self._i.id

    def __hash__(self) -> int:
        return hash(("inst", self._i.id))

    @property
    def path(self) -> str:
        return self._i.path

    @property
    def name(self) -> str:
        """Name inside the parent, through generate blocks: gen_chan[0].u_channel."""
        if self._i.parent is None:
            return self._i.path
        return self._i.path[len(self._d.ix.inst(self._i.parent).path) + 1:]

    @property
    def module(self) -> str:
        return self._i.def_name

    @property
    def definition(self) -> Module | None:
        return self._d.module(self._i.def_name)

    @property
    def depth(self) -> int:
        return self._i.depth

    @property
    def is_black_box(self) -> bool:
        """The module was not in the build: its ports and contents are unknown."""
        return self._i.body_id is None

    @property
    def elaboration(self) -> int | None:
        """Id shared by all instances that elaborate identically."""
        return self._i.body_id

    @property
    def parent(self) -> Instance | None:
        if self._i.parent is None:
            return None
        return Instance(self._d, self._d.ix.inst(self._i.parent))

    @property
    def children(self) -> list[Instance]:
        return [Instance(self._d, Inst(*r)) for r in self._d.ix.q(
            "SELECT * FROM inst WHERE parent=? ORDER BY id", (self._i.id,))]

    def walk(self) -> Iterator[Instance]:
        """This instance and everything below it, parents first."""
        todo = [self]
        while todo:
            inst = todo.pop()
            yield inst
            todo.extend(reversed(inst.children))

    @property
    def bind(self) -> str | None:
        """Target of the bind directive that created this instance, else None."""
        return self._d.ix.bind_of(self._i)

    def _site(self):
        if self._i.child_id is None:
            return None, None
        return self._d.ix.one("SELECT file_id, line FROM child WHERE id=?", (self._i.child_id,))

    @property
    def file(self) -> str | None:
        """File of the instantiation (of the bind directive for a bound instance)."""
        fid = self._site()[0]
        return self._d.ix.file(fid) if fid is not None else None

    @property
    def line(self) -> int | None:
        return self._site()[1]

    @property
    def params(self) -> dict[str, str]:
        """Parameter values of this instance, as elaborated."""
        return {p.name: p.value for p in self._d.ix.params(self._i.body_id)}

    @property
    def overridden_params(self) -> dict[str, str]:
        """Only the parameters that the instantiation set."""
        return {p.name: p.value for p in self._d.ix.params(self._i.body_id) if p.overridden}

    @property
    def localparams(self) -> dict[str, str]:
        return {p.name: p.value for p in self._d.ix.params(self._i.body_id, local=True)
                if p.kind == "localparam"}

    def _signals(self, where: str) -> list[Signal]:
        if self._i.body_id is None:
            return []
        return [Signal(self._d, make_node(self._i, Sym(*r))) for r in self._d.ix.q(
            f"SELECT * FROM sym WHERE body_id=? AND kind IN ('net','var') {where} ORDER BY id",
            (self._i.body_id,))]

    @property
    def ports(self) -> list[Signal]:
        return self._signals("AND dir IS NOT NULL AND rel=name")

    @property
    def signals(self) -> list[Signal]:
        """All nets and variables of the instance, ports included."""
        return self._signals("")

    @property
    def interface_ports(self) -> dict[str, tuple[str, str | None]]:
        """Interface ports: name -> (path of the interface instance bound, modport)."""
        return {r[0]: (r[1], r[2]) for r in self._d.ix.q(
            "SELECT port, target, modport FROM ifconn WHERE inst_id=?", (self._i.id,))}

    @property
    def connections(self) -> dict[str, str | None]:
        """Port name -> the expression connected to it in the parent (None: unconnected)."""
        if self._i.child_id is None:
            return {}
        return self._d.ix.connections(self._i.child_id)

    def signal(self, name: str) -> Signal:
        """A signal of this instance, with an optional select: 'mem[3]', 'req.data[7:0]'."""
        return self._d.signal(f"{self.path}.{name}")

    @property
    def assertions(self) -> list[Assertion]:
        return self._d.assertions(self)

    @property
    def registers(self) -> list[Register]:
        """Flops and latches of this instance and everything below it."""
        return self._d.registers(self)


class Signal:
    """A net or variable of one instance, or a bit range of it."""

    def __init__(self, design: Design, node: Node):
        self._d, self._n = design, node

    def __repr__(self) -> str:
        return f"Signal({self.path!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Signal) and other._n.key == self._n.key

    def __hash__(self) -> int:
        return hash(("sig", self._n.key))

    @property
    def path(self) -> str:
        """Full name including the select: top.u_a.bus[7:0]."""
        return self._d.ix.label(self._n)

    @property
    def base_path(self) -> str:
        """Full name of the whole signal, without a select."""
        return self._n.path

    @property
    def name(self) -> str:
        return self._n.sym.rel

    @property
    def instance(self) -> Instance:
        return Instance(self._d, self._n.inst)

    @property
    def kind(self) -> str:
        """'net' or 'var'."""
        return self._n.sym.kind

    @property
    def direction(self) -> str | None:
        """'in', 'out', 'inout' or 'ref' for a port, else None."""
        return self._n.sym.dir

    @property
    def is_port(self) -> bool:
        return self._n.sym.dir is not None

    @property
    def type(self) -> str | None:
        return self._n.sym.type

    @property
    def width(self) -> int:
        """Width in bits of what this object denotes (the selected range)."""
        if self._n.lo is None:
            return self._n.sym.width or 1
        return self._n.hi - self._n.lo + 1

    @property
    def bits(self) -> tuple[int, int] | None:
        """(lo, hi) offsets from the least significant bit, None for the whole signal."""
        return None if self._n.lo is None else (self._n.lo, self._n.hi)

    @property
    def whole(self) -> Signal:
        return Signal(self._d, make_node(self._n.inst, self._n.sym))

    @property
    def file(self) -> str:
        return self._d.ix.file(self._n.sym.file_id)

    @property
    def line(self) -> int | None:
        return self._n.sym.line

    def select(self, text: str) -> Signal:
        """A part of this signal: sig.select('[3]'), sig.select('.data[7:0]')."""
        return self._d.signal(self.base_path + text)

    def drivers(self, *, clocks: bool = False, binds: bool = True) -> list[Step]:
        """What assigns this signal: one step back, across the hierarchy."""
        return [Step(self._d, e) for e in self._d.tracer(binds).drivers(self._n, clocks=clocks)]

    def loads(self, *, clocks: bool = False, binds: bool = True) -> list[Step]:
        """What reads this signal: one step forward, across the hierarchy."""
        return [Step(self._d, e) for e in self._d.tracer(binds).loads(self._n, clocks=clocks)]

    @property
    def is_register(self) -> bool:
        """Assigned in an edge-triggered process."""
        return any(s.registered for s in self.drivers())

    @property
    def is_primary_input(self) -> bool:
        return self._n.inst.parent is None and self._n.sym.dir == "in"

    @property
    def is_primary_output(self) -> bool:
        return self._n.inst.parent is None and self._n.sym.dir == "out"

    def source(self, limit: int = 200) -> Signal:
        """Where this signal comes from: followed back through port connections and plain
        `assign a = b` wires until something else drives it (logic, a register, a black
        box, a top-level port) or it has more than one driver. For a clock or a reset this
        is the root of its tree inside the design."""
        return Signal(self._d, self._d.tracer().source(self._n, limit))

    def _cone(self, forward: bool, depth, through_regs, data_only, clocks, binds, limit):
        tr = self._d.tracer(binds)
        for level, role, nxt, edge, state in tr.cone(
                self._n, forward=forward, depth=depth, through_regs=through_regs,
                data_only=data_only, clocks=clocks, max_nodes=limit):
            sig = Signal(self._d, nxt) if isinstance(nxt, Node) else None
            text = nxt if isinstance(nxt, str) else None
            yield ConeItem(level + 1, ROLE_NAMES.get(role, role), sig, Step(self._d, edge),
                           state or "expanded", text)

    def fanin(self, depth: int = 6, *, through_regs: bool = False, data_only: bool = False,
              clocks: bool = False, binds: bool = True, limit: int = 100_000
              ) -> Iterator[ConeItem]:
        """The logic cone that drives this signal, depth first. Stops at registers unless
        through_regs. See ConeItem.state for why a branch ends."""
        return self._cone(False, depth, through_regs, data_only, clocks, binds, limit)

    def fanout(self, depth: int = 6, *, through_regs: bool = False, data_only: bool = False,
               clocks: bool = False, binds: bool = True, limit: int = 100_000
               ) -> Iterator[ConeItem]:
        """The logic cone that this signal drives, depth first."""
        return self._cone(True, depth, through_regs, data_only, clocks, binds, limit)

    def path_to(self, other: Signal, *, clocks: bool = False, binds: bool = True,
                avoid: list[Signal] | None = None, data_only: bool = False
                ) -> list[tuple[Signal, Step | None]] | None:
        """Shortest path from this signal to another: [(signal, step into it)]. Each step
        has .role: data, or control when the signal only decides whether or where the next
        one is assigned (data_only leaves those out). None when there is no path. Raises
        SearchLimit when the search was cut short."""
        skip = frozenset(s._n.signal for s in avoid or ())
        tr = self._d.tracer(binds)
        chain = tr.path(self._n, other._n, clocks=clocks, avoid=skip, data_only=data_only)
        if chain is None:
            return None
        out = []
        for (n, e), role in zip(chain, tr.path_roles, strict=True):
            step = Step(self._d, e) if e else None
            if step is not None:
                step.role = ROLE_NAMES.get(role, role)
            out.append((Signal(self._d, n), step))
        return out


class Step:
    """One step of data flow: an assignment, a port connection, a gate or an assertion."""

    def __init__(self, design: Design, edge: Edge):
        self._d, self._e = design, edge
        self.role: str | None = None  # set on the steps of a path: data / control / clock

    def __repr__(self) -> str:
        return f"Step({self.kind} at {self.file}:{self.line})"

    @property
    def kind(self) -> str:
        """always_ff, always_comb, always_latch, always, initial, assign, gate, task,
        function, port, blackbox, assert, assume or cover."""
        return self._e.kind

    @property
    def file(self) -> str:
        return self._d.ix.file(self._e.file_id)

    @property
    def line(self) -> int | None:
        return self._e.line

    @property
    def text(self) -> str:
        """The source line, with whitespace collapsed."""
        return self._d.ix.src(self._e.file_id, self._e.line, 100_000)

    @property
    def registered(self) -> bool:
        """The assignment is in an edge-triggered process."""
        return self._e.seq

    @property
    def clock(self) -> str | None:
        """Event control of the process, e.g. 'posedge clk_i or negedge rst_ni'."""
        return self._e.clock

    @property
    def detail(self) -> str | None:
        """For a port step: '.port(expression) of instance.path'."""
        return self._e.detail or None

    @property
    def is_port(self) -> bool:
        return self._e.kind in ("port", "blackbox")

    @property
    def is_assertion(self) -> bool:
        return self._e.kind in CHECKS

    @property
    def bound(self) -> bool:
        """A connection of an instance created by a bind directive."""
        return self._e.bound

    @property
    def widened(self) -> bool:
        """A bit range could not be followed through this port connection (it is an
        expression), so the far side is the whole signal."""
        return self._e.widened

    @property
    def instance(self) -> Instance | None:
        """The instance whose code this step is in."""
        return Instance(self._d, self._e.ctx) if self._e.ctx is not None else None

    @property
    def ends(self) -> list[tuple[str, Signal]]:
        """The signals on the far side: (role, signal), role data / control / clock."""
        return [(ROLE_NAMES.get(r, r), Signal(self._d, n)) for r, n in self._e.ends]

    def _role(self, role: str) -> list[Signal]:
        return [Signal(self._d, n) for r, n in self._e.ends if r == role]

    @property
    def data(self) -> list[Signal]:
        return self._role("r")

    @property
    def control(self) -> list[Signal]:
        """Enclosing if / case / loop conditions, ?: selects and index expressions."""
        return self._role("c")

    @property
    def clocks(self) -> list[Signal]:
        return self._role("k")

    @property
    def signals(self) -> list[Signal]:
        return [Signal(self._d, n) for _, n in self._e.ends]

    @property
    def unresolved(self) -> list[str]:
        """Names on the far side that are not in the index (e.g. inside a black box)."""
        return list(self._e.unresolved)


@dataclass(frozen=True)
class ConeItem:
    """One line of a fan-in / fan-out cone.

    state: expanded (its own cone follows at depth + 1), reg (a register, the cone stops),
    regthru (a register, expanded because of through_regs), seen (expanded earlier),
    depth (cut by the depth limit), input / output (a port of a top), end (nothing drives or
    reads it), const (driven by a constant: signal is None), blackbox (goes into an unknown
    module: text describes the connection), check (read by an assertion), unresolved, limit.
    """

    depth: int
    role: str
    signal: Signal | None
    step: Step
    state: str
    text: str | None = None


@dataclass(frozen=True)
class Module:
    """A definition in the source: module, interface, program or package."""

    name: str
    kind: str
    file: str
    line: int
    end_line: int
    instance_count: int
    elaboration_count: int


@dataclass(frozen=True)
class Register:
    """A signal assigned in an edge-triggered process (flop) or in always_latch (latch).

    event is the event control as written. clocks are the signals in it that the process
    does not test; async_resets are those it does test (`if (!rst_ni)`), which is how an
    asynchronous set or reset is written."""

    signal: Signal
    kind: str
    event: str | None
    clocks: tuple[Signal, ...]
    async_resets: tuple[Signal, ...]
    file: str
    line: int


@dataclass(frozen=True)
class Assertion:
    """An assert / assume / cover, with the signals it looks at."""

    kind: str
    instance: Instance
    file: str
    line: int
    text: str
    clock: str | None
    signals: tuple[Signal, ...]
    disable: tuple[Signal, ...]


@dataclass(frozen=True)
class Crossing:
    """A register whose input comes from a register of another clock domain (or, for a
    reset crossing, from one with an asynchronous reset that it does not share).

    kind: sync (straight from one register into two flops in a row), 1-flop (straight from
    one register, no second flop found), logic (through combinational logic or as a
    condition), reset (a reset domain crossing). A domain is named by the signal where its
    clock or reset is generated; '-' is no asynchronous reset."""

    signal: Signal
    source: Signal
    kind: str
    src_domain: str
    dst_domain: str
    file: str
    line: int | None


@dataclass(frozen=True)
class Finding:
    """One result of Design.findings. category: loop, multidriven, undriven, floating,
    noreset or unread. instances is how many instances share it; signals lists the other
    members of a combinational loop."""

    category: str
    path: str
    text: str
    file: str
    line: int | None
    instances: int
    signals: tuple[str, ...]


@dataclass(frozen=True)
class StateMachine:
    """A state register and the transitions written for it. transitions are
    (from, to, condition, file, line); from is '*' when the assignment is not under a case
    item of the state. next is the next-state variable of a two-process machine."""

    signal: Signal
    next: Signal | None
    states: tuple[str, ...]
    reset: str | None
    transitions: tuple[tuple, ...]
    notes: tuple[str, ...]
    instances: int


class Design:
    """An opened index."""

    def __init__(self, db_path: str | None = None):
        # file names are reported relative to the directory the process is in right now
        self.ix = Index(db_path)
        self._tracers: dict[bool, Tracer] = {}

    @classmethod
    def of(cls, ix: Index) -> Design:
        """A Design over an index that is already open."""
        d = cls.__new__(cls)
        d.ix, d._tracers = ix, {}
        return d

    @classmethod
    def open(cls, db_path: str | None = None) -> Design:
        """Open an existing index (default: the nearest .vhdl-scope/index.db)."""
        return cls(db_path)

    @classmethod
    def build(cls, args: list[str], db_path: str | None = None) -> Design:
        """Elaborate with GHDL (same arguments as `vhdl-scope build`) and open the result."""
        from . import index

        db_path = db_path or db.DEFAULT_DB
        index.build(list(args), db_path, quiet=True)
        return cls(db_path)

    def tracer(self, binds: bool = True) -> Tracer:
        if binds not in self._tracers:
            self._tracers[binds] = Tracer(self.ix, skip_binds=not binds)
        return self._tracers[binds]

    # ------------------------------------------------------------------ facts

    @property
    def info(self) -> dict[str, str]:
        """Build facts: tops, args, cwd, built, errors, warnings, ghdl, ..."""
        return {r[0]: r[1] for r in self.ix.q("SELECT key, value FROM meta")}

    @property
    def stale_files(self) -> list[str]:
        """Source files that changed after the index was built."""
        return db.stale_files(self.ix.con, 1_000_000)

    @property
    def tops(self) -> list[Instance]:
        return [Instance(self, Inst(*r)) for r in self.ix.q(
            "SELECT * FROM inst WHERE parent IS NULL ORDER BY path")]

    @property
    def modules(self) -> list[Module]:
        return [self._module(r) for r in self.ix.q(
            "SELECT name, kind, file_id, line, end_line FROM def ORDER BY name")]

    def _module(self, r) -> Module:
        n_inst, n_body = self.ix.one(
            "SELECT count(*), count(DISTINCT body_id) FROM inst WHERE def_name=?", (r[0],))
        return Module(r[0], r[1], self.ix.file(r[2]), r[3], r[4], n_inst, n_body)

    def module(self, name: str) -> Module | None:
        r = self.ix.one("SELECT name, kind, file_id, line, end_line FROM def WHERE name=?",
                        (name,))
        return self._module(r) if r else None

    def instance(self, path: str) -> Instance:
        inst = self.ix.inst_by_path(path)
        if inst is None:
            raise QueryError(f"no instance at '{path}'")
        return Instance(self, inst)

    def instances(self, pattern: str) -> list[Instance]:
        """Instances by path or module name; * and ? are wildcards."""
        return [Instance(self, i) for i in self.ix.find_insts(pattern)]

    def signal(self, spec: str) -> Signal:
        """One signal by full path, module.name or bare name, with an optional select.
        Raises QueryError when nothing or more than one declaration matches."""
        return Signal(self, self.ix.one_signal(spec)[0])

    def signals(self, pattern: str) -> list[Signal]:
        """All matches of a name or wildcard (one instance per elaboration)."""
        return [Signal(self, n) for n in self.ix.find_signals(pattern)[0]]

    def path(self, src: str | Signal, dst: str | Signal, **kw):
        a = src if isinstance(src, Signal) else self.signal(src)
        b = dst if isinstance(dst, Signal) else self.signal(dst)
        return a.path_to(b, **kw)

    def binds(self) -> list[Instance]:
        """Every instance that a bind directive created."""
        return [Instance(self, Inst(*r)) for r in self.ix.q(
            "SELECT i.* FROM inst i JOIN child c ON c.id=i.child_id WHERE c.bind IS NOT NULL "
            "ORDER BY i.path")]

    def assertions(self, root: Instance | str | None = None) -> list[Assertion]:
        """Assertions, assumptions and covers in an instance and everything below it
        (the whole design when root is None)."""
        if isinstance(root, str):
            root = self.instance(root)
        insts = list(root.walk()) if root else [i for t in self.tops for i in t.walk()]
        out = []
        flows: dict[int, list] = {}
        tr = self.tracer()
        for inst in insts:
            bid = inst._i.body_id
            if bid is None:
                continue
            if bid not in flows:
                flows[bid] = self.ix.q(
                    "SELECT id, kind, file_id, line FROM flow WHERE body_id=? "
                    "AND kind IS NOT NULL ORDER BY id", (bid,))
            for fid, kind, file_id, line in flows[bid]:
                edge = tr.flow_edge(inst._i, fid, ("r", "c", "k"))
                clock = self.ix.one("SELECT p.clock FROM flow f JOIN proc p ON p.id=f.proc_id "
                                    "WHERE f.id=?", (fid,))[0]
                out.append(Assertion(
                    kind, inst, self.ix.file(file_id), line,
                    self.ix.src(file_id, line, 100_000), clock,
                    tuple(Signal(self, n) for r, n in edge.ends if r == "r"),
                    tuple(Signal(self, n) for r, n in edge.ends if r == "c")))
        return out

    def registers(self, root: Instance | str | None = None, *,
                  binds: bool = True) -> list[Register]:
        """Flops and latches in an instance and everything below it (the whole design when
        root is None), one entry per signal and event control. binds=False leaves out the
        registers of bound instances (monitors)."""
        if isinstance(root, str):
            root = self.instance(root)
        insts = list(root.walk()) if root else [i for t in self.tops for i in t.walk()]
        tr0 = self.tracer()
        if not binds:
            insts = [i for i in insts if not tr0.in_bind(i._i)]
        tr = self.tracer()
        flows: dict[int, list] = {}
        out: dict[tuple, Register] = {}
        for inst in insts:
            bid = inst._i.body_id
            if bid is None:
                continue
            if bid not in flows:
                flows[bid] = self.ix.q(
                    "SELECT f.id, p.kind, p.seq, p.clock, f.file_id, f.line FROM flow f "
                    "JOIN proc p ON p.id=f.proc_id WHERE f.body_id=? AND f.kind IS NULL "
                    "AND (p.seq=1 OR p.kind='always_latch') ORDER BY f.id", (bid,))
            for fid, _kind, seq, event, file_id, line in flows[bid]:
                edge = tr.flow_edge(inst._i, fid, ("w", "c", "k"))
                tested = {n.signal for r, n in edge.ends if r == "c"}
                ks = [n for r, n in edge.ends if r == "k"]
                clocks = tuple(Signal(self, n) for n in ks if n.signal not in tested)
                resets = tuple(Signal(self, n) for n in ks if n.signal in tested)
                for r, n in edge.ends:
                    if r != "w":
                        continue
                    key = (n.signal, event)
                    if key not in out:
                        whole = make_node(n.inst, n.sym)
                        out[key] = Register(Signal(self, whole), "flop" if seq else "latch",
                                            event, clocks, resets, self.ix.file(file_id), line)
        return list(out.values())

    def _scope(self, root: Instance | str | None) -> list[Inst]:
        from . import checks

        if isinstance(root, Instance):
            root = root.path
        return checks.scope_insts(self.ix, root)[0]

    def crossings(self, root: Instance | str | None = None, *, resets: bool = False,
                  binds: bool = True) -> list[Crossing]:
        """Clock domain crossings in an instance and below it (the whole design when root
        is None); with resets, reset domain crossings instead."""
        from . import checks

        return [Crossing(Signal(self, c.dst), Signal(self, c.src), c.kind, c.src_domain,
                         c.dst_domain, self.ix.file(c.file_id), c.line)
                for c in checks.crossings(self.ix, self._scope(root), resets=resets,
                                          binds=binds)]

    def findings(self, root: Instance | str | None = None, only: list[str] | None = None,
                 *, binds: bool = True) -> list[Finding]:
        """Structural findings: combinational loops, variables with several drivers,
        undriven and unread signals, floating inputs, flops without a reset value."""
        from . import checks

        return [Finding(f.category, f.path, f.text, self.ix.file(f.file_id), f.line, f.count,
                        tuple(f.more))
                for f in checks.findings(self.ix, self._scope(root),
                                         set(only) if only else None, binds=binds)]

    def state_machines(self, root: Instance | str | None = None) -> list[StateMachine]:
        """State machines, one per elaboration (on its first instance below root)."""
        from . import checks

        first: dict[int, list] = {}
        for i in self._scope(root):
            if i.body_id is not None:
                first.setdefault(i.body_id, [i, 0])[1] += 1
        out = []
        for body_id, (inst, n) in first.items():
            for m in checks.fsms(self.ix, body_id):
                out.append(StateMachine(
                    Signal(self, make_node(inst, m.reg, *(m.part or ()))),
                    Signal(self, make_node(inst, m.next, *(m.next_part or ())))
                    if m.next else None,
                    tuple(s[0] for s in m.states), m.reset,
                    tuple((t.src, t.dst, t.cond or None, self.ix.file(t.file_id), t.line)
                          for t in m.transitions), tuple(m.notes), n))
        return out

    def sql(self, statement: str, args: tuple = ()) -> list[tuple]:
        """Read-only SQL on the index (see `vhdl-scope schema`)."""
        return [tuple(r) for r in self.ix.q(statement, args)]

    # ------------------------------------------------------------------ graph

    def edges(self, root: Instance | str | None = None, *, clocks: bool = False,
              binds: bool = True, bits: bool = False) -> Iterator[dict]:
        """Signal-flow edges of an instance and everything below it (the whole design when
        root is None), each as a dict: src, dst, role (data / control / clock), kind,
        registered, file, line. Edges that leave the subtree are included, so the nodes
        outside it are its boundary. With bits, src and dst carry their select
        (top.bus[7:0]); otherwise bit ranges of one signal are merged."""
        if isinstance(root, str):
            root = self.instance(root)
        tr = self.tracer(binds)
        insts = list(root.walk()) if root else [i for t in self.tops for i in t.walk()]
        name = self.ix.label if bits else (lambda n: n.path)
        seen: set[tuple] = set()
        for inst in insts:
            for sig in inst.signals:
                for step, forward in ([(e, True) for e in tr.loads(sig._n, clocks=clocks)]
                                      + [(e, False) for e in tr.drivers(sig._n, clocks=clocks)]):
                    for role, other in step.ends:
                        if forward:
                            src, dst = name(sig._n), name(other)
                        else:
                            # only needed for sources outside the subtree
                            if root is None or other.inst.path.startswith(root.path + ".") \
                                    or other.inst.id == root._i.id:
                                continue
                            src, dst = name(other), name(sig._n)
                        key = (src, dst, role, step.file_id, step.line)
                        if key in seen:
                            continue
                        seen.add(key)
                        yield {"src": src, "dst": dst, "role": ROLE_NAMES.get(role, role),
                               "kind": step.kind, "registered": step.seq,
                               "file": self.ix.file(step.file_id), "line": step.line}

    def graph(self, root: Instance | str | None = None, *, clocks: bool = False,
              binds: bool = True, bits: bool = False):
        """The signal flow as a networkx.MultiDiGraph (needs networkx).

        Nodes are signal paths with attributes instance, module, kind, direction, width,
        file, line, register. Edges go from a signal to the signals it feeds, with
        attributes role, kind, registered, file, line. Names are the hierarchical paths of
        the elaborated design, the same ones a flattened synthesis netlist is derived from.
        """
        import networkx as nx

        g = nx.MultiDiGraph()
        g.graph.update(tops=self.info.get("tops", ""), root=root.path if isinstance(
            root, Instance) else root)
        for e in self.edges(root, clocks=clocks, binds=binds, bits=bits):
            for end in (e["src"], e["dst"]):
                if end not in g:
                    g.add_node(end, **self._node_attrs(end))
            if e["registered"] and e["role"] != "clock":
                g.nodes[e["dst"]]["register"] = True
            g.add_edge(e["src"], e["dst"], **{k: v for k, v in e.items()
                                              if k not in ("src", "dst")})
        return g

    def _node_attrs(self, path: str) -> dict:
        try:
            n = self.ix.one_signal(path)[0]
        except QueryError:
            return {}
        s = n.sym
        return {"instance": n.inst.path, "module": n.inst.def_name, "kind": s.kind,
                "direction": s.dir, "width": s.width or 1, "file": self.ix.file(s.file_id),
                "line": s.line, "register": False}

    def node_link(self, root: Instance | str | None = None, **kw) -> dict:
        """The same graph as plain data in networkx node-link form, without networkx:
        networkx.node_link_graph(data, edges="links") rebuilds it."""
        nodes: dict[str, dict] = {}
        links = []
        for e in self.edges(root, **kw):
            for end in (e["src"], e["dst"]):
                if end not in nodes:
                    nodes[end] = {"id": end, **self._node_attrs(end)}
            if e["registered"] and e["role"] != "clock":
                nodes[e["dst"]]["register"] = True
            links.append({"source": e["src"], "target": e["dst"],
                          **{k: v for k, v in e.items() if k not in ("src", "dst")}})
        return {"directed": True, "multigraph": True,
                "graph": {"tops": self.info.get("tops", ""), "cwd": os.getcwd()},
                "nodes": list(nodes.values()), "links": links}
