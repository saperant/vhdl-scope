"""Signal tracing across the hierarchy: one-step drivers / loads, cones and paths.

The index stores data flow per body. Tracing walks (instance, symbol) pairs and crosses
instance boundaries through port connections, interface ports and hierarchical references.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from types import GeneratorType

from .core import Index, Inst, Node, make_node, overlaps

READ_ROLES = ("r", "c", "k")
CHECKS = ("assert", "assume", "cover")


@dataclass
class Edge:
    """One step of data flow, seen from the node that was asked about."""

    kind: str  # always_ff always_comb assign gate ... | port | blackbox
    file_id: int | None
    line: int | None
    seq: bool = False
    clock: str | None = None
    detail: str = ""  # e.g. ".d(m[3:0]) of top.u_core"
    # other end of the step: (role, node). role: r data, c control, k clock, w written
    ends: list[tuple[str, Node]] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    flow_id: int | None = None
    # a bit range could not be carried across a port connection: the far side is the whole
    # signal, so the step may connect bits that are not connected in the design
    widened: bool = False
    bound: bool = False  # a connection of an instance that a bind directive created
    ctx: Inst | None = None  # the instance whose code this step is in


class Tracer:
    def __init__(self, ix: Index, *, skip_binds: bool = False):
        self.ix = ix
        self.skip_binds = skip_binds
        self._foreign: dict[str, bool] = {}
        self._flow_rows: dict[tuple, tuple] = {}
        self._in_bind: dict[int, bool] = {}
        self._sources: dict[tuple, Node] = {}

    # ------------------------------------------------------------ foreign refs

    def foreign_path(self, inst: Inst, fkind: str, fa: str, fb: str | None) -> str | None:
        if fkind == "port":
            row = self.ix.one("SELECT target FROM ifconn WHERE inst_id=? AND port=?",
                              (inst.id, fa))
            if row is None:
                return None
            return row[0] + ("" if fb.startswith("[") else ".") + fb
        if fkind == "down":
            return f"{inst.path}.{fa}"
        return fa

    def piece(self, inst: Inst, row, edge: Edge) -> Node | None:
        """The node an access / conn_sym row points at; None (noted on the edge) when the
        row refers to something outside the index."""
        sym_id, fkind, fa, fb, lo, hi = row
        if sym_id is not None:
            return make_node(inst, self.ix.sym(sym_id), lo, hi)
        path = self.foreign_path(inst, fkind, fa, fb)
        got = self.ix.resolve_abs(path) if path else None
        if got and got[1] is not None:
            return make_node(got[0], got[1], lo, hi)
        edge.unresolved.append(path or f"{inst.path}.{fa}.{fb}")
        return None

    def to_node(self, inst: Inst, row, edge: Edge, role: str) -> None:
        """Turn an access / conn_sym row into a node on the edge."""
        got = self.piece(inst, row, edge)
        if got is not None:
            edge.ends.append((role, got))

    def port_to_parent(self, port: Node, parent: Inst, conn_id: int, edge: Edge) -> None:
        """Add the signals of a connection in the parent that the bits of `port` connect to."""
        for *row, off in self.ix.q(
                "SELECT sym_id, fkind, fa, fb, lo, hi, off FROM conn_sym WHERE conn_id=?",
                (conn_id,)):
            p = self.piece(parent, tuple(row), edge)
            if p is None:
                continue
            if port.lo is None:
                edge.ends.append(("r", p))
                continue
            base = p.lo or 0
            width = (p.hi - p.lo + 1) if p.lo is not None else p.sym.width
            if off is None or not width:
                edge.widened = True
                edge.ends.append(("r", p))
                continue
            lo, hi = max(port.lo, off), min(port.hi, off + width - 1)
            if lo <= hi:
                edge.ends.append(("r", make_node(p.inst, p.sym, base + lo - off, base + hi - off)))

    def parent_to_port(self, sig: Node, lo, hi, off, child: Inst, port, edge: Edge) -> None:
        """Add the bits of a child's port that `sig` connects to through a connection piece
        covering bits lo..hi of the signal."""
        if off is None:
            edge.widened = sig.lo is not None
            edge.ends.append(("r", make_node(child, port)))
            return
        base = lo or 0
        top = hi if lo is not None else (sig.sym.width - 1 if sig.sym.width else None)
        if top is None:
            edge.widened = sig.lo is not None
            edge.ends.append(("r", make_node(child, port)))
            return
        a, b = (base, top) if sig.lo is None else (max(sig.lo, base), min(sig.hi, top))
        if a <= b:
            edge.ends.append(("r", make_node(child, port, off + a - base, off + b - base)))

    def foreign_hits(self, node: Node, table: str) -> list[tuple[Inst, tuple]]:
        """Rows of `table` in other bodies that point at this node through an interface port,
        a downward hierarchical reference or an absolute reference.

        Returns (context instance, row) with row = (owner id, lo, hi[, role]).
        """
        ix = self.ix
        if not self.has_foreign(table):
            return []
        inst, rel = node.inst, node.sym.rel
        if table == "access":
            base = ("SELECT f.body_id, a.flow_id, a.lo, a.hi, a.role "
                    "FROM access a INDEXED BY access_foreign JOIN flow f ON f.id=a.flow_id "
                    "WHERE a.fkind=? AND a.fa=?")
        elif table == "ctrl":
            base = ("SELECT f.body_id, a.ctx_id, a.lo, a.hi "
                    "FROM ctrl a INDEXED BY ctrl_foreign JOIN ctx f ON f.id=a.ctx_id "
                    "WHERE a.fkind=? AND a.fa=?")
        else:
            base = ("SELECT f.body_id, a.conn_id, a.lo, a.hi, a.off "
                    "FROM conn_sym a INDEXED BY conn_sym_foreign JOIN conn f ON f.id=a.conn_id "
                    "WHERE a.fkind=? AND a.fa=?")
        out: list[tuple[Inst, tuple]] = []
        # interface ports bound to this instance (or to the array it is an element of)
        targets = [(inst.path, rel)]
        if inst.path.endswith("]"):
            cut = inst.path.rfind("[")
            targets.append((inst.path[:cut], f"{inst.path[cut:]}.{rel}"))
        for tpath, member in targets:
            for inst_id, port in ix.q("SELECT inst_id, port FROM ifconn WHERE target=?",
                                      (tpath,)):
                user = ix.inst(inst_id)
                for r in ix.q(base + " AND a.fb=?", ("port", port, member)):
                    if r[0] == user.body_id:
                        out.append((user, tuple(r[1:])))
        # hierarchical references from ancestors
        anc = inst
        down = rel
        while anc.parent is not None:
            parent = ix.inst(anc.parent)
            down = f"{anc.path[len(parent.path) + 1:]}.{down}"
            anc = parent
            for r in ix.q(base, ("down", down)):
                if r[0] == anc.body_id:
                    out.append((anc, tuple(r[1:])))
        # absolute references
        for r in ix.q(base, ("abs", node.path)):
            ctx = ix.first_inst(r[0])
            if ctx is not None:
                out.append((ctx, tuple(r[1:])))
        return out

    def has_foreign(self, table: str) -> bool:
        """Whether the design has any cross-body reference at all (most signals have none)."""
        got = self._foreign.get(table)
        if got is None:
            index = f"{table}_foreign"
            got = self.ix.one(f"SELECT 1 FROM {table} INDEXED BY {index} "
                              "WHERE fkind IN ('port','down','abs') LIMIT 1") is not None
            self._foreign[table] = got
        return got

    # ------------------------------------------------------------------ flows

    def flow_edge(self, inst: Inst, flow_id: int, want: tuple[str, ...],
                  through: tuple[Node, int | None, int | None] | None = None) -> Edge:
        """The edge of a flow. `through` is (node asked about, lo, hi of the access of the
        flow that touches it): when the flow copies an object as it is, the other side is
        narrowed to the bits that correspond to the node."""
        f, rows = self.flow_rows(flow_id, want)
        edge = Edge(f[6] or f[0], f[3], f[4], bool(f[1]) and f[6] is None,
                    f[2] if f[6] is None or f[6] == f[0] else None, flow_id=flow_id, ctx=inst)
        for role, row in rows:
            self.to_node(inst, row, edge, role)
        if f[7] and through is not None and through[0].lo is not None:
            node, alo, _ahi = through
            first = max(node.lo - (alo or 0), 0)
            last = node.hi - (alo or 0)
            ends = []
            for role, n in edge.ends:
                if role in ("r", "w"):
                    base = n.lo or 0
                    top = n.hi if n.lo is not None else (n.sym.width or 0) - 1
                    if top >= base:
                        n = make_node(n.inst, n.sym, base + first, min(base + last, top))
                ends.append((role, n))
            edge.ends = ends
        return edge

    def flow_rows(self, flow_id: int, want: tuple[str, ...]):
        """What a flow touches, as stored: the same for every instance of the body, so it is
        kept (a module with a thousand instances asks for it a thousand times)."""
        key = (flow_id, want)
        got = self._flow_rows.get(key)
        if got is not None:
            return got
        ix = self.ix
        f = tuple(ix.one("SELECT p.kind, p.seq, p.clock, f.file_id, f.line, f.ctx_id, f.kind, "
                         "f.copy "
                         "FROM flow f JOIN proc p ON p.id=f.proc_id WHERE f.id=?", (flow_id,)))
        marks = ",".join("?" * len(want))
        rows = [(role, tuple(row)) for role, *row in ix.q(
            f"SELECT role, sym_id, fkind, fa, fb, lo, hi FROM access "
            f"WHERE flow_id=? AND role IN ({marks})", (flow_id, *want))]
        if "c" in want:
            ctx = f[5]
            while ctx is not None:
                rows.extend(("c", tuple(row)) for row in ix.q(
                    "SELECT sym_id, fkind, fa, fb, lo, hi FROM ctrl WHERE ctx_id=?", (ctx,)))
                ctx = ix.one("SELECT parent FROM ctx WHERE id=?", (ctx,))[0]
        if len(self._flow_rows) > 200_000:
            self._flow_rows.clear()
        self._flow_rows[key] = (f, rows)
        return f, rows

    def flows_under(self, ctx_id: int) -> list[int]:
        """Flows controlled by a condition context: its own and those of nested contexts."""
        return [r[0] for r in self.ix.q(
            "WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL "
            "SELECT c.id FROM ctx c JOIN sub ON c.parent=sub.id) "
            "SELECT f.id FROM flow f JOIN sub ON f.ctx_id=sub.id", (ctx_id,))]

    def conn_edge(self, parent: Inst, conn_id: int, kind: str = "port") -> tuple[Edge, tuple]:
        ix = self.ix
        c = ix.one("SELECT c.child_id, c.port, c.dir, c.expr, c.file_id, c.line, ch.bind "
                   "FROM conn c JOIN child ch ON ch.id=c.child_id WHERE c.id=?", (conn_id,))
        edge = Edge(kind, c[4], c[5], bound=c[6] is not None, ctx=parent)
        return edge, tuple(c)

    def child_inst(self, parent: Inst, child_id: int) -> Inst | None:
        row = self.ix.one("SELECT * FROM inst WHERE parent=? AND child_id=?",
                          (parent.id, child_id))
        return Inst(*row) if row else None

    # ---------------------------------------------------------------- drivers

    def drivers(self, node: Node, *, clocks: bool = False) -> list[Edge]:
        edges = self._drivers(node, clocks=clocks)
        return self.without_binds(edges) if self.skip_binds else edges

    def loads(self, node: Node, *, clocks: bool = False) -> list[Edge]:
        edges = self._loads(node, clocks=clocks)
        return self.without_binds(edges) if self.skip_binds else edges

    def in_bind(self, inst: Inst) -> bool:
        """Whether an instance is, or sits below, an instance created by a bind directive."""
        got = self._in_bind.get(inst.id)
        if got is None:
            got = self.ix.bind_of(inst) is not None or (
                inst.parent is not None and self.in_bind(self.ix.inst(inst.parent)))
            self._in_bind[inst.id] = got
        return got

    def without_binds(self, edges: list[Edge]) -> list[Edge]:
        """Drop the steps that lead into bound instances (monitors, checkers)."""
        out = []
        for e in edges:
            if e.bound or (e.ctx is not None and self.in_bind(e.ctx)):
                continue
            if e.ends:
                e.ends = [(r, n) for r, n in e.ends if not self.in_bind(n.inst)]
                if not e.ends:
                    continue
            out.append(e)
        return out

    def _drivers(self, node: Node, *, clocks: bool = False) -> list[Edge]:
        ix = self.ix
        inst, sym = node.inst, node.sym
        want = READ_ROLES if clocks else ("r", "c")
        edges: list[Edge] = []
        seen_flows: set[tuple[int, int]] = set()

        def add_flow(ctx: Inst, flow_id: int, lo, hi) -> None:
            if (ctx.id, flow_id) not in seen_flows:
                seen_flows.add((ctx.id, flow_id))
                edges.append(self.flow_edge(ctx, flow_id, want, (node, lo, hi)))

        # assignments in the same body
        for flow_id, lo, hi in ix.q(
                "SELECT flow_id, lo, hi FROM access WHERE sym_id=? AND role='w'", (sym.id,)):
            if overlaps(node.lo, node.hi, lo, hi):
                add_flow(inst, flow_id, lo, hi)
        # assignments elsewhere, through interface ports and hierarchical references
        for ctx, (flow_id, lo, hi, role) in self.foreign_hits(node, "access"):
            if role == "w" and overlaps(node.lo, node.hi, lo, hi):
                add_flow(ctx, flow_id, lo, hi)
        # this is an input port: follow the connection in the parent
        if sym.dir in ("in", "inout") and inst.parent is not None and sym.rel == sym.name:
            parent = ix.inst(inst.parent)
            conns = ix.q("SELECT id FROM conn WHERE child_id=? AND port=?",
                         (inst.child_id, sym.name))
            for (conn_id,) in conns:
                edge, c = self.conn_edge(parent, conn_id)
                edge.detail = f".{c[1]}({c[3] if c[3] is not None else ''}) of {inst.path}"
                self.port_to_parent(node, parent, conn_id, edge)
                # a port associated part by part (`p.a => x, p.b => y`): only the parts asked
                if edge.ends or len(conns) == 1:
                    edges.append(edge)
        # an output port of a child instance drives this signal
        hits = [(inst, tuple(r)) for r in ix.q(
            "SELECT conn_id, lo, hi, off FROM conn_sym WHERE sym_id=?", (sym.id,))]
        hits += self.foreign_hits(node, "conn_sym")
        for ctx, (conn_id, lo, hi, off) in hits:
            if not overlaps(node.lo, node.hi, lo, hi):
                continue
            edge, c = self.conn_edge(ctx, conn_id)
            if c[2] not in (None, "out", "inout"):
                continue  # the other direction: not ours
            child = self.child_inst(ctx, c[0])
            if c[2] is None:
                edge.kind = "blackbox"
                name = child.path if child else "?"
                edge.detail = f".{c[1]}({c[3]}) of {name} (unbound component, direction unknown)"
                edges.append(edge)
            elif child is not None:
                edge.detail = f".{c[1]}({c[3]}) of {child.path}"
                port = ix.sym_in(child.body_id, c[1])
                if port is not None:
                    self.parent_to_port(node, lo, hi, off, child, port, edge)
                if edge.ends or port is None:
                    edges.append(edge)
        return edges

    # ------------------------------------------------------------------ loads

    def _loads(self, node: Node, *, clocks: bool = False) -> list[Edge]:
        ix = self.ix
        inst, sym = node.inst, node.sym
        roles = READ_ROLES if clocks else ("r", "c")
        edges: list[Edge] = []
        seen: set[tuple[int, int]] = set()

        def add_flow(ctx: Inst, flow_id: int, role: str, lo=None, hi=None) -> None:
            if (ctx.id, flow_id) in seen:
                return
            seen.add((ctx.id, flow_id))
            edge = self.flow_edge(ctx, flow_id, ("w",),
                                  (node, lo, hi) if role == "r" else None)
            edge.ends = [(role, n) for _, n in edge.ends]
            edges.append(edge)

        for flow_id, role, lo, hi in ix.q(
                "SELECT flow_id, role, lo, hi FROM access WHERE sym_id=? AND role!='w'",
                (sym.id,)):
            if role in roles and overlaps(node.lo, node.hi, lo, hi):
                add_flow(inst, flow_id, role, lo, hi)
        for ctx, (flow_id, lo, hi, role) in self.foreign_hits(node, "access"):
            if role in roles and overlaps(node.lo, node.hi, lo, hi):
                add_flow(ctx, flow_id, role, lo, hi)
        # conditions that read it control every assignment below them
        hits = [(inst, tuple(r)) for r in ix.q(
            "SELECT ctx_id, lo, hi FROM ctrl WHERE sym_id=?", (sym.id,))]
        hits += self.foreign_hits(node, "ctrl")
        for ctx, (ctx_id, lo, hi) in hits:
            if overlaps(node.lo, node.hi, lo, hi):
                for flow_id in self.flows_under(ctx_id):
                    add_flow(ctx, flow_id, "c")
        # this is an output port: follow the connection in the parent
        if sym.dir in ("out", "inout") and inst.parent is not None and sym.rel == sym.name:
            parent = ix.inst(inst.parent)
            for (conn_id,) in ix.q("SELECT id FROM conn WHERE child_id=? AND port=?",
                                   (inst.child_id, sym.name)):
                edge, c = self.conn_edge(parent, conn_id)
                edge.detail = f".{c[1]}({c[3] if c[3] is not None else ''}) of {inst.path}"
                self.port_to_parent(node, parent, conn_id, edge)
                if edge.ends or edge.unresolved:
                    edges.append(edge)
        # this signal feeds an input port of a child instance
        hits = [(inst, tuple(r)) for r in ix.q(
            "SELECT conn_id, lo, hi, off FROM conn_sym WHERE sym_id=?", (sym.id,))]
        hits += self.foreign_hits(node, "conn_sym")
        for ctx, (conn_id, lo, hi, off) in hits:
            if not overlaps(node.lo, node.hi, lo, hi):
                continue
            edge, c = self.conn_edge(ctx, conn_id)
            if c[2] not in (None, "in", "inout"):
                continue  # the other direction: not ours
            child = self.child_inst(ctx, c[0])
            if c[2] is None:
                edge.kind = "blackbox"
                name = child.path if child else "?"
                edge.detail = f".{c[1]}({c[3]}) of {name} (unbound component, direction unknown)"
                edges.append(edge)
            elif child is not None:
                edge.detail = f".{c[1]}({c[3]}) of {child.path}"
                port = ix.sym_in(child.body_id, c[1])
                if port is not None:
                    self.parent_to_port(node, lo, hi, off, child, port, edge)
                if edge.ends or port is None:
                    edges.append(edge)
        return edges

    def source(self, node: Node, limit: int = 200) -> Node:
        """Where a signal comes from: followed back through port connections and plain
        `assign a = b` wires until something else drives it (logic, a register, a black
        box, a top-level port) or it has more than one driver. For a clock or a reset this
        is the root of its tree inside the design."""
        memo = self._sources
        seen = {node.key}
        chain = [node.key]
        for _ in range(limit):
            if node.key in memo:
                node = memo[node.key]
                break
            # a bound monitor watches the net: it is not where the net comes from
            edges = self._drivers(node)
            edges = [e for e in edges if not e.bound] or edges
            if len(edges) != 1:
                break
            e = edges[0]
            if e.kind not in ("port", "assign") or len(e.ends) != 1 or e.ends[0][0] != "r" \
                    or e.unresolved:
                break
            nxt = e.ends[0][1]
            if nxt.key in seen:
                break
            seen.add(nxt.key)
            chain.append(nxt.key)
            node = nxt
        for key in chain:
            memo[key] = node
        return node

    def clocked_count(self, node: Node) -> int:
        return self.ix.one("SELECT count(*) FROM access WHERE sym_id=? AND role='k'",
                           (node.sym.id,))[0]

    # ------------------------------------------------------------------ cones

    def cone(self, start: Node, *, forward: bool, depth: int, through_regs: bool,
             data_only: bool, clocks: bool, max_nodes: int):
        """Depth-first cone. Yields (level, role, node, edge, state).

        node is None for a step with nothing on the other side (a constant).
        state: '' expanded below, 'seen' already printed, 'reg' stops at a register,
        'regthru' a register that is expanded below (--through-regs),
        'depth' cut by the depth limit, 'input' / 'output' primary port,
        'end' nothing drives (or reads) it, 'const', 'unresolved', 'limit'.
        """
        step = self.loads if forward else self.drivers
        seen: set[tuple] = {start.key}
        count = 0

        def expand(edges: list[Edge], level: int):
            nonlocal count
            for edge in edges:
                ends = [(r, n) for r, n in edge.ends if not (data_only and r != "r")]
                if edge.kind == "blackbox":
                    yield (level, "r", edge.detail, edge, "blackbox")
                elif forward and edge.kind in CHECKS and not ends:
                    yield (level, "r", None, edge, "check")
                elif not ends and not edge.unresolved and not forward:
                    yield (level, "r", None, edge, "const")
                for role, nxt in ends:
                    if count >= max_nodes:
                        yield (level, role, nxt, edge, "limit")
                        return
                    count += 1
                    yield visit(nxt, level, role, edge)
                for path in edge.unresolved:
                    yield (level, "r", path, edge, "unresolved")

        def visit(nxt: Node, level: int, role: str, edge: Edge):
            if nxt.key in seen:
                yield (level, role, nxt, edge, "seen")
                return
            seen.add(nxt.key)
            if forward and edge.seq and not through_regs:
                yield (level, role, nxt, edge, "reg")
                return
            edges = step(nxt, clocks=clocks)
            is_reg = edge.seq if forward else any(e.seq for e in edges)
            if is_reg and not through_regs:
                yield (level, role, nxt, edge, "reg")
            elif not edges:
                top_port = nxt.inst.parent is None and nxt.sym.dir is not None
                yield (level, role, nxt, edge,
                       ("output" if forward else "input") if top_port else "end")
            elif level + 1 >= depth:
                yield (level, role, nxt, edge, "depth")
            else:
                yield (level, role, nxt, edge, "regthru" if is_reg else "")
                yield expand(edges, level + 1)

        # the two generators hand each other over instead of recursing: a cone can be
        # thousands of levels deep
        stack = [expand(step(start, clocks=clocks), 0)]
        while stack:
            try:
                item = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            if isinstance(item, GeneratorType):
                stack.append(item)
            else:
                yield item

    # ------------------------------------------------------------------ paths

    def path(self, src: Node, dst: Node, *, clocks: bool = False, max_nodes: int = 40_000,
             avoid: frozenset = frozenset(), data_only: bool = False):
        """Shortest path from src to dst, as [(node, edge that led to it)]. A step is a
        data dependency or a control one (a condition, an index) unless data_only; the
        role of each step is left in self.path_roles, parallel to the result.

        Searches forward from src and backward from dst at the same time; the two meet when
        they reach overlapping bits of one signal. Signals in `avoid` (Node.signal values)
        are not passed through. Returns None when there is no path, and raises SearchLimit
        when the budget ran out before an answer.
        """
        self.path_roles = [None]
        if src.signal == dst.signal and overlaps(src.lo, src.hi, dst.lo, dst.hi):
            return [(src, None)]
        nodes: dict[tuple, Node] = {src.key: src, dst.key: dst}
        # fwd[k] = (previous key, edge) on the way from src; bwd[k] = (next key, edge) to dst
        fwd: dict[tuple, tuple | None] = {src.key: None}
        bwd: dict[tuple, tuple | None] = {dst.key: None}
        # keys reached per signal, to find the other side's overlapping bit ranges
        f_at: dict[tuple, list] = {src.signal: [src.key]}
        b_at: dict[tuple, list] = {dst.signal: [dst.key]}
        f_todo, b_todo = deque([src]), deque([dst])
        meet = None  # (key on the forward side, key on the backward side)
        while f_todo and b_todo and meet is None:
            if len(fwd) + len(bwd) > max_nodes:
                raise SearchLimit(len(fwd) + len(bwd))
            forward = len(f_todo) <= len(b_todo)
            todo, mine, mine_at, other_at = ((f_todo, fwd, f_at, b_at) if forward
                                             else (b_todo, bwd, b_at, f_at))
            step = self.loads if forward else self.drivers
            for _ in range(len(todo)):
                node = todo.popleft()
                for edge in step(node, clocks=clocks):
                    for role, nxt in edge.ends:
                        if nxt.key in mine or nxt.signal in avoid:
                            continue
                        if data_only and role != "r":
                            continue
                        mine[nxt.key] = (node.key, edge, role)
                        mine_at.setdefault(nxt.signal, []).append(nxt.key)
                        nodes[nxt.key] = nxt
                        for key in other_at.get(nxt.signal, ()):
                            if overlaps(nxt.lo, nxt.hi, key[2], key[3]):
                                meet = (nxt.key, key) if forward else (key, nxt.key)
                                break
                        if meet is not None:
                            break
                        todo.append(nxt)
                    if meet is not None:
                        break
                if meet is not None:
                    break
        if meet is None:
            return None
        chain = []
        roles = []
        key = meet[0]
        while key is not None:
            step_ = fwd[key]
            chain.append((nodes[key], step_[1] if step_ else None))
            roles.append(step_[2] if step_ else None)
            key = step_[0] if step_ else None
        chain.reverse()
        roles.reverse()
        key = meet[1]
        while bwd[key] is not None:
            nxt_key, edge, role = bwd[key]
            chain.append((nodes[nxt_key], edge))
            roles.append(role)
            key = nxt_key
        self.path_roles = roles
        return chain


class SearchLimit(Exception):
    """A search gave up after visiting this many signals."""
