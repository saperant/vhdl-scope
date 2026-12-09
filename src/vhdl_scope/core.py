"""Read side of the index: connection wrapper, name resolution, small helpers."""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass

from . import db

# one step of a select: [3]  [7:4]  [8+:4]  [8-:4]  [bits 9:2]  .member
SELECT = re.compile(
    r"\[bits ?(?P<raw>\d+):(?P<raw2>\d+)\]"
    r"|\[(?P<a>-?\d+)(?:(?P<plus>[+-])?:(?P<b>-?\d+))?\]"
    r"|\.(?P<member>[A-Za-z_][A-Za-z0-9_$]*)")


class QueryError(Exception):
    """A query that cannot be answered as asked. The message is meant for the caller."""


@dataclass(frozen=True)
class Inst:
    id: int
    parent: int | None
    path: str
    name: str
    def_name: str
    body_id: int | None
    child_id: int | None
    depth: int


@dataclass(frozen=True)
class Sym:
    id: int
    body_id: int
    rel: str
    name: str
    kind: str
    dir: str | None
    type: str | None
    width: int | None
    value: str | None
    file_id: int | None
    line: int | None
    overridden: int | None = None
    type_id: int | None = None


@dataclass(frozen=True)
class Node:
    """A signal in the elaborated design: a body symbol seen through one instance."""

    inst: Inst
    sym: Sym
    lo: int | None = None
    hi: int | None = None

    @property
    def path(self) -> str:
        return f"{self.inst.path}.{self.sym.rel}"

    @property
    def key(self) -> tuple:
        """Identity for searches. Two bit ranges of one signal are different nodes."""
        return (self.inst.id, self.sym.id, self.lo, self.hi)

    @property
    def signal(self) -> tuple[int, int]:
        return (self.inst.id, self.sym.id)


def make_node(inst: Inst, sym: Sym, lo: int | None = None, hi: int | None = None) -> Node:
    """A node with its bit range normalised: the whole signal is always (None, None)."""
    if lo is not None and sym.width and lo <= 0 and hi >= sym.width - 1:
        lo = hi = None
    return Node(inst, sym, lo, hi)


def overlaps(lo1, hi1, lo2, hi2) -> bool:
    if lo1 is None or lo2 is None:
        return True
    return lo1 <= hi2 and lo2 <= hi1


def like(pattern: str) -> tuple[str, str]:
    """Translate a user glob into a SQL operator and operand."""
    if "*" in pattern or "?" in pattern:
        return "GLOB", pattern
    return "=", pattern


class Index:
    def __init__(self, path: str | None = None):
        self.con: sqlite3.Connection = db.open_ro(path)
        self.cwd = os.getcwd()
        self._files: dict[int, str] = {}
        self._lines: dict[int, list[str]] = {}
        self._inst: dict[int, Inst] = {}
        self._sym: dict[int, Sym] = {}
        self._types: dict[int, tuple | None] = {}

    # --------------------------------------------------------------- basics

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self.con.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()):
        return self.con.execute(sql, args).fetchone()

    def meta(self, key: str, default: str = "") -> str:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row[0] if row else default

    def file(self, file_id: int | None) -> str:
        """Display path of a file: relative to the working directory when below it."""
        if file_id is None:
            return "?"
        path = self._files.get(file_id)
        if path is None:
            row = self.one("SELECT path FROM file WHERE id=?", (file_id,))
            path = row[0] if row else "?"
            if os.path.isabs(path):
                rel = os.path.relpath(path, self.cwd)
                if not rel.startswith(".."):
                    path = rel
            self._files[file_id] = path
        return path

    # ------------------------------------------------------------- bit ranges

    def tinfo(self, type_id: int | None):
        """(kind, left, right, elem, width, fields) of a type shape, None for no shape."""
        if type_id is None:
            return None
        got = self._types.get(type_id)
        if got is None:
            row = self.one("SELECT kind, left, right, elem, width FROM type WHERE id=?",
                           (type_id,))
            fields = [tuple(r) for r in self.q(
                "SELECT name, lo, hi, ftype FROM field WHERE type_id=? ORDER BY lo DESC",
                (type_id,))] if row and row[0] == "s" else []
            got = (*row, fields) if row else None
            self._types[type_id] = got
        return got

    def describe(self, type_id: int | None, lo: int, hi: int, width: int | None,
                 top: bool = True) -> str:
        """Select text for bits lo..hi of something of this type: [2].data[7:4]."""
        t = self.tinfo(type_id)
        whole = bool(width) and lo <= 0 and hi >= width - 1
        if whole and t is not None and t[0] == "s" and len(t[5]) == 1 and not top:
            # a struct with one member: name the member, as the source does (reg2hw.ctrl.q)
            name, flo, fhi, ftype = t[5][0]
            return "." + name + self.describe(ftype, 0, fhi - flo, fhi - flo + 1, False)
        if whole:
            return ""
        if t is None:
            return f"[bits {hi}:{lo}]" if width != 1 else ""
        kind, left, right, elem, _w, fields = t
        if kind == "s":
            # a union has several members over the same bits: take the one that names the
            # range most directly
            best = None
            for name, flo, fhi, ftype in fields:
                if flo <= lo and hi <= fhi:
                    text = "." + name + self.describe(ftype, lo - flo, hi - flo,
                                                      fhi - flo + 1, False)
                    rank = ("[bits" in text, text.endswith("]"), len(text))
                    if best is None or rank < best[0]:
                        best = (rank, text)
            return best[1] if best else f"[bits {hi}:{lo}]"
        n = abs(left - right) + 1
        ew = (t[4] // n) if n else 1
        if not ew:
            return f"[bits {hi}:{lo}]"

        def index(pos: int) -> int:
            base = right if kind == "p" else left
            up = (left > right) if kind == "p" else (right > left)
            return base + pos if up else base - pos

        a, b = lo // ew, hi // ew
        if a == b:
            return f"[{index(a)}]" + self.describe(elem, lo - a * ew, hi - a * ew, ew, False)
        if lo % ew == 0 and (hi + 1) % ew == 0:
            ia, ib = index(a), index(b)
            first, second = (max(ia, ib), min(ia, ib)) if left > right else (min(ia, ib),
                                                                              max(ia, ib))
            return f"[{first}:{second}]"
        return f"[bits {hi}:{lo}]"

    def bits(self, n: Node) -> str:
        """Suffix that names the bit range of a node the way the source would: an index,
        a slice, a struct member. Empty for the whole signal."""
        if n.lo is None:
            return ""
        return self.describe(n.sym.type_id, n.lo, n.hi, n.sym.width)

    def select(self, sym: Sym, text: str) -> tuple[int | None, int | None]:
        """Bit range that a select written after a signal name refers to. Raises QueryError
        when the select does not fit the type of the signal."""
        lo, width, type_id = 0, sym.width, sym.type_id
        if not text:
            return None, None
        pos = 0
        whole = True
        while pos < len(text):
            m = SELECT.match(text, pos)
            if not m:
                raise QueryError(f"cannot read '{text[pos:]}' after {sym.rel}: expected "
                                 "[index], [left:right], [base+:width] or .member")
            pos = m.end()
            whole = False
            if m.group("raw") is not None:
                a, b = int(m.group("raw")), int(m.group("raw2"))
                lo, width, type_id = lo + min(a, b), abs(a - b) + 1, None
                continue
            t = self.tinfo(type_id)
            if m.group("member") is not None:
                name = m.group("member")
                hit = next((f for f in (t[5] if t else ()) if f[0] == name), None)
                if hit is None:
                    names = ", ".join(f[0] for f in t[5]) if t and t[0] == "s" else ""
                    raise QueryError(f"{sym.rel} has no member '{name}' here"
                                     + (f" (members: {names})" if names else
                                        " (it is not a struct at this point)"))
                lo, width, type_id = lo + hit[1], hit[2] - hit[1] + 1, hit[3]
                continue
            if t is None or t[0] == "s":
                if width == 1 and m.group("a") == "0" and m.group("b") is None:
                    continue
                raise QueryError(f"'{m.group(0)}' cannot be applied to {sym.rel}"
                                 + (": it is a struct here, select a member"
                                    if t else ": it has no dimension left to index"))
            kind, left, right, elem, twidth, _ = t
            n = abs(left - right) + 1
            ew = twidth // n if n else 1
            base = right if kind == "p" else left
            a = int(m.group("a"))
            if m.group("plus") is not None:
                w = int(m.group("b"))
                b = a + w - 1 if m.group("plus") == "+" else a - w + 1
            else:
                b = int(m.group("b")) if m.group("b") is not None else a
            for v in (a, b):
                if not min(left, right) <= v <= max(left, right):
                    raise QueryError(f"index {v} is outside {sym.rel}'s range "
                                     f"[{left}:{right}] at '{m.group(0)}'")
            pa, pb = abs(a - base), abs(b - base)
            lo += min(pa, pb) * ew
            if a == b:
                width, type_id = ew, elem
            else:
                width, type_id = (abs(pa - pb) + 1) * ew, None
        if whole:
            return None, None
        return lo, lo + (width or 1) - 1

    def label(self, n: Node) -> str:
        return n.path + self.bits(n)

    def at(self, file_id: int | None, line: int | None) -> str:
        return f"{self.file(file_id)}:{line}" if line else self.file(file_id)

    def src(self, file_id: int | None, line: int | None, limit: int = 110) -> str:
        """The source line, trimmed. Empty when the file cannot be read."""
        if file_id is None or not line:
            return ""
        lines = self._lines.get(file_id)
        if lines is None:
            row = self.one("SELECT path FROM file WHERE id=?", (file_id,))
            try:
                with open(row[0], encoding="utf-8", errors="replace") as f:
                    lines = f.read().split("\n")
            except (OSError, TypeError):
                lines = []
            self._lines[file_id] = lines
        if line > len(lines):
            return ""
        text = " ".join(lines[line - 1].split())
        return text if len(text) <= limit else text[: limit - 3] + "..."

    @staticmethod
    def src_text(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[: limit - 3] + "..."

    # ------------------------------------------------------------ row loaders

    def inst(self, inst_id: int) -> Inst:
        got = self._inst.get(inst_id)
        if got is None:
            got = Inst(*self.one("SELECT * FROM inst WHERE id=?", (inst_id,)))
            self._inst[inst_id] = got
        return got

    def inst_by_path(self, path: str) -> Inst | None:
        row = self.one("SELECT * FROM inst WHERE path=?", (path,))
        if row is None:
            return None
        got = Inst(*row)
        self._inst[got.id] = got
        return got

    def sym(self, sym_id: int) -> Sym:
        got = self._sym.get(sym_id)
        if got is None:
            got = Sym(*self.one("SELECT * FROM sym WHERE id=?", (sym_id,)))
            self._sym[sym_id] = got
        return got

    def sym_in(self, body_id: int | None, rel: str) -> Sym | None:
        if body_id is None:
            return None
        row = self.one("SELECT * FROM sym WHERE body_id=? AND rel=?", (body_id, rel))
        return Sym(*row) if row else None

    def connections(self, child_id: int) -> dict[str, str | None]:
        """Port -> what the instantiation connects to it. A port associated part by part
        has a row a part: they are joined."""
        out: dict[str, str | None] = {}
        for port, expr in self.q("SELECT port, expr FROM conn WHERE child_id=? ORDER BY id",
                                 (child_id,)):
            out[port] = expr if port not in out or out[port] is None else f"{out[port]}, {expr}"
        return out

    def bind_of(self, inst: Inst) -> str | None:
        """Target of the bind directive that created this instance, None for a normal one."""
        if inst.child_id is None:
            return None
        return self.one("SELECT bind FROM child WHERE id=?", (inst.child_id,))[0]

    def first_inst(self, body_id: int) -> Inst | None:
        row = self.one("SELECT * FROM inst WHERE body_id=? ORDER BY depth, path LIMIT 1",
                       (body_id,))
        return Inst(*row) if row else None

    def params(self, body_id: int | None, *, local: bool = False) -> list[Sym]:
        if body_id is None:
            return []
        kinds = "('param','typeparam','localparam')" if local else "('param','typeparam')"
        return [Sym(*r) for r in self.q(
            f"SELECT * FROM sym WHERE body_id=? AND kind IN {kinds} AND rel=name ORDER BY id",
            (body_id,))]

    def params_text(self, body_id: int | None, limit: int = 6) -> str:
        """Parameters that the instantiation set, as 'NAME=value ...'."""
        ps = [p for p in self.params(body_id) if p.overridden]
        parts = [f"{p.name}={p.value}" for p in ps[:limit]]
        if len(ps) > limit:
            parts.append(f"+{len(ps) - limit}")
        return " ".join(parts)

    # ------------------------------------------------------------- resolution

    def resolve_abs(self, path: str) -> tuple[Inst, Sym | None, str] | None:
        """Split an absolute path into (instance, symbol, remainder).

        Finds the longest prefix that is an instance. The symbol is None when the remainder
        is empty or does not name a symbol of that instance's body.
        """
        inst = self.inst_by_path(path)
        if inst is not None:
            return inst, None, ""
        cut = len(path)
        while True:
            cut = path.rfind(".", 0, cut)
            if cut < 0:
                return None
            inst = self.inst_by_path(path[:cut])
            if inst is not None:
                rest = path[cut + 1:]
                return inst, self.sym_in(inst.body_id, rest), rest

    def _cuts(self, text: str) -> list[int]:
        """Places where a signal name may end and a select begin, longest name first."""
        return [len(text)] + [n for n in range(len(text) - 1, 0, -1) if text[n] in ".["]

    def _in_instance(self, inst: Inst, rest: str) -> Node | None:
        """rest = signal name (through generate blocks) + optional select, in one instance."""
        error = None
        for cut in self._cuts(rest):
            sym = self.sym_in(inst.body_id, rest[:cut])
            if sym is None or sym.kind not in ("net", "var"):
                continue
            try:
                return make_node(inst, sym, *self.select(sym, rest[cut:]))
            except QueryError as ex:
                error = error or ex
        if error:
            raise error
        return None

    def find_signals(self, spec: str) -> tuple[list[Node], str | None]:
        """Resolve a user signal spec to nodes. Returns (nodes, note)."""
        spec = spec.replace("\\", "").strip()
        got = self.resolve_abs(spec)
        if got and got[1] is not None:
            return [make_node(got[0], got[1])], None
        if got and got[2]:
            n = self._in_instance(got[0], got[2])
            if n is not None:
                return [n], None
        error = None
        for cut in self._cuts(spec):
            nodes = self._signals_by_name(spec[:cut])
            if not nodes:
                continue
            out = []
            for n in nodes:
                try:
                    out.append(make_node(n.inst, n.sym, *self.select(n.sym, spec[cut:])))
                except QueryError as ex:
                    error = error or ex
            if out:
                return out, None
        if error:
            raise error
        return [], None

    def _signals_by_name(self, text: str) -> list[Node]:
        rows: list = []
        if "." in text and "*" not in text:
            head, rel = text.split(".", 1)
            rows = self.q(
                "SELECT s.* FROM sym s JOIN body b ON b.id=s.body_id "
                "WHERE b.def_name=? AND s.rel=? AND s.kind IN ('net','var')", (head, rel))
        if not rows and "::" not in text:
            op, val = like(text)
            rows = self.q(
                f"SELECT * FROM sym WHERE (name {op} ? OR rel {op} ?) AND kind IN ('net','var') "
                "LIMIT 400", (val, val))
        nodes = []
        for r in rows:
            s = Sym(*r)
            inst = self.first_inst(s.body_id)
            if inst is not None:
                nodes.append(make_node(inst, s))
        return nodes

    def one_signal(self, spec: str) -> tuple[Node, str | None]:
        """Resolve to exactly one node or explain why not."""
        nodes, _ = self.find_signals(spec)
        if not nodes:
            raise QueryError(f"no signal matches '{spec}'" + self.suggest(spec))
        distinct = {(n.sym.body_id, n.sym.rel) for n in nodes}
        if len(distinct) > 1:
            lines = [f"'{spec}' is ambiguous, {len(distinct)} candidates:"]
            for n in nodes[:15]:
                where = self.at(n.sym.file_id, n.sym.line)
                lines.append(f"  {n.path}  ({n.inst.def_name}, {where})")
            if len(nodes) > 15:
                lines.append(f"  ... +{len(nodes) - 15} more")
            raise QueryError("\n".join(lines))
        node = nodes[0]
        note = None
        n_inst = self.one("SELECT n_inst FROM body WHERE id=?", (node.sym.body_id,))[0]
        given = self.resolve_abs(spec.replace("\\", "").strip())
        if n_inst > 1 and not (given and given[0].id == node.inst.id):
            note = (f"note: {n_inst} instances share this elaboration of {node.inst.def_name}; "
                    f"using {node.inst.path}")
        return node, note

    def suggest(self, spec: str) -> str:
        tail = re.split(r"[\[.]", spec.rsplit(".", 1)[-1])[0] or spec
        rows = self.q("SELECT DISTINCT name FROM sym WHERE name LIKE ? LIMIT 6",
                      (f"%{tail}%",))
        if not rows:
            got = self.resolve_abs(spec)
            if got and got[2]:
                return f" ('{got[0].path}' is an instance, but it has no symbol '{got[2]}')"
            return ""
        return "; similar names: " + ", ".join(r[0] for r in rows)

    def find_insts(self, spec: str) -> list[Inst]:
        inst = self.inst_by_path(spec)
        if inst is not None:
            return [inst]
        op, val = like(spec)
        rows = self.q(f"SELECT * FROM inst WHERE path {op} ? OR def_name {op} ? "
                      "ORDER BY depth, path LIMIT 2000", (val, val))
        return [Inst(*r) for r in rows]
