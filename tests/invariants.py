"""Properties that must hold for any index, whatever the design.

Used by the test suite on the fixtures, and usable on any other index:

    python tests/invariants.py path/to/index.db [max signals]
"""

from __future__ import annotations

import random
import sys

from vhdl_scope.core import Index, Inst, Node, QueryError, Sym, make_node, overlaps
from vhdl_scope.trace import Tracer


def all_nodes(ix: Index, limit: int | None = None, seed: int = 1) -> list[Node]:
    """Every signal of every instance (or a random sample of them)."""
    rows = ix.q("SELECT i.id, s.id FROM inst i JOIN sym s ON s.body_id=i.body_id "
                "WHERE s.kind IN ('net','var')")
    if limit is not None and len(rows) > limit:
        rows = random.Random(seed).sample(rows, limit)
    return [make_node(ix.inst(r[0]), ix.sym(r[1])) for r in rows]


def has_end(edges, node: Node) -> bool:
    return any(n.signal == node.signal and overlaps(n.lo, n.hi, node.lo, node.hi)
               for e in edges for _, n in e.ends)


def check_symmetry(ix: Index, nodes: list[Node], clocks: bool = True) -> list[str]:
    """If B is a load of A, then A is a driver of B, and the other way round."""
    tr = Tracer(ix)
    problems = []
    for a in nodes:
        for forward, step, back in ((True, tr.loads, tr.drivers), (False, tr.drivers, tr.loads)):
            for e in step(a, clocks=clocks):
                for _role, b in e.ends:
                    if not has_end(back(b, clocks=clocks), a):
                        arrow = "->" if forward else "<-"
                        problems.append(
                            f"{ix.label(a)} {arrow} {ix.label(b)} ({ix.at(e.file_id, e.line)} "
                            f"{e.kind}) has no step back")
    return problems


def check_labels(ix: Index, nodes: list[Node]) -> list[str]:
    """Every name the tool prints can be given back to it and means the same bits."""
    tr = Tracer(ix)
    problems = []
    seen = set()
    for a in nodes:
        ends = [a] + [n for e in tr.drivers(a) + tr.loads(a) for _, n in e.ends]
        for n in ends:
            if n.key in seen:
                continue
            seen.add(n.key)
            label = ix.label(n)
            try:
                got, _ = ix.one_signal(label)
            except QueryError as ex:
                problems.append(f"{label}: {str(ex).splitlines()[0]}")
                continue
            if got.key != n.key:
                problems.append(f"{label} reads back as {ix.label(got)} "
                                f"({got.lo}, {got.hi}) instead of ({n.lo}, {n.hi})")
    return problems


def check_ranges(ix: Index) -> list[str]:
    """Stored bit ranges lie inside their signal."""
    problems = []
    for table in ("access", "conn_sym", "ctrl"):
        for rel, width, lo, hi in ix.q(
                f"SELECT s.rel, s.width, a.lo, a.hi FROM {table} a JOIN sym s ON s.id=a.sym_id "
                "WHERE a.lo IS NOT NULL AND s.width IS NOT NULL "
                "AND (a.lo < 0 OR a.hi < a.lo OR a.hi >= s.width) LIMIT 20"):
            problems.append(f"{table}: {rel}[{hi}:{lo}] outside width {width}")
    return problems


def check_tree(ix: Index) -> list[str]:
    """The instance tree is consistent with the bodies it points at."""
    problems = []
    for path, parent in ix.q("SELECT i.path, p.path FROM inst i JOIN inst p ON p.id=i.parent "
                             "WHERE substr(i.path, 1, length(p.path) + 1) != p.path || '.'"):
        problems.append(f"{path} is not below its parent {parent}")
    for bid, n, real in ix.q("SELECT b.id, b.n_inst, count(i.id) FROM body b LEFT JOIN inst i "
                             "ON i.body_id=b.id WHERE b.kind NOT IN ('package','unit') "
                             "GROUP BY b.id HAVING b.n_inst != count(i.id)"):
        problems.append(f"body {bid}: n_inst {n} but {real} instances")
    for (n,) in ix.q("SELECT count(*) FROM inst i JOIN child c ON c.id=i.child_id "
                     "WHERE coalesce(c.child_body, -1) != coalesce(i.body_id, -1)"):
        if n:
            problems.append(f"{n} instances whose body differs from their child record")
    return problems


def check_all(db_path: str, limit: int | None = None) -> dict[str, list[str]]:
    ix = Index(db_path)
    nodes = all_nodes(ix, limit)
    # following clocks from a clock root visits every register: only on small designs
    small = ix.one("SELECT count(*) FROM flow")[0] < 5000
    return {
        "symmetry": check_symmetry(ix, nodes, clocks=small),
        "labels": check_labels(ix, nodes),
        "ranges": check_ranges(ix),
        "tree": check_tree(ix),
    }


if __name__ == "__main__":
    result = check_all(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
    for name, problems in result.items():
        print(f"{name}: {len(problems)} problems")
        for p in problems[:15]:
            print("  " + p)
    sys.exit(1 if any(result.values()) else 0)

__all__ = ["Inst", "Sym", "check_all"]
