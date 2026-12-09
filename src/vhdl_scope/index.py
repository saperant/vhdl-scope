"""Build the index: GHDL elaboration -> SQLite facts.

GHDL elaborates every instance on its own. The index stores symbols, processes and data
flow once per *body*: an architecture with one set of generic values and port types.
Instances that agree on those share a body, and the instance tree refers to bodies.

The syntax tree (pyGHDL) says what is written; the elaborated instance (ghdl.py) says
which generate branches exist, what a generic is worth and how wide a signal is.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
import traceback

from . import __version__, db
from . import ghdl as G
from .ghdl import K, Null, nodes, nodes_meta, pyutils
from .vtext import after_word, clean, scan

MAX_INSTANCES = 5_000_000
MAX_FIELDS = 4000

SIGNALS = (K.Signal_Declaration, K.Interface_Signal_Declaration)
VARIABLES = (K.Variable_Declaration, K.Interface_Variable_Declaration)
OBJECTS = SIGNALS + VARIABLES
CONSTANTS = (K.Constant_Declaration, K.Interface_Constant_Declaration, K.Iterator_Declaration)
NAMES = (K.Simple_Name, K.Selected_Name, K.Character_Literal, K.Operator_Symbol, K.Reference_Name)
SELECTS = (K.Indexed_Name, K.Slice_Name, K.Selected_Element)
PROCESSES = (K.Sensitized_Process_Statement, K.Process_Statement)
EDGES = ("rising_edge", "falling_edge")
MODE = {
    nodes.Iir_Mode.In_Mode: "in", nodes.Iir_Mode.Out_Mode: "out",
    nodes.Iir_Mode.Inout_Mode: "inout",
    nodes.Iir_Mode.Buffer_Mode: "out", nodes.Iir_Mode.Linkage_Mode: "inout",
}
CONC_ASSIGN = (K.Concurrent_Simple_Signal_Assignment, K.Concurrent_Conditional_Signal_Assignment,
               K.Concurrent_Selected_Signal_Assignment)


class BuildError(Exception):
    pass


def has(field: str, n: int) -> bool:
    """Whether node n has the field: an accessor on a node without it aborts in GHDL."""
    return getattr(nodes_meta, "Has_" + field)(nodes.Get_Kind(n))


class Scope:
    """A declarative region of a body: the architecture, a generate body, a block."""

    __slots__ = ("inst", "prefix", "parent")

    def __init__(self, inst: int, prefix: str, parent: Scope | None):
        self.inst, self.prefix, self.parent = inst, prefix, parent


class Body:
    def __init__(self, bid: int):
        self.id = bid
        self.syms: dict[tuple[int, int], int] = {}  # (scope instance, declaration) -> sym id
        self.rels: set[str] = set()


class Leaf:
    """A use of an object: the declaration, the bit range, where the name is."""

    __slots__ = ("decl", "lo", "hi", "loc", "off")

    def __init__(self, decl: int, lo, hi, loc: int, off=None):
        self.decl, self.lo, self.hi, self.loc, self.off = decl, lo, hi, loc, off


class Indexer:
    def __init__(self, con, top_inst: int):
        self.con = con
        self.top_inst = top_inst
        self.src = G.Sources()
        self.files: dict[int, int] = {}
        self.body_ids: dict[tuple, int] = {}
        self.body_rows: dict[int, list] = {}
        self.queue: list = []
        self.next_id = dict(sym=0, child=0, proc=0, flow=0, conn=0, ctx=0)
        self.warnings: list[str] = []
        self.rows: dict[str, list] = {
            k: [] for k in ("sym", "child", "proc", "flow", "access", "conn", "conn_sym", "ref",
                            "ctx", "ctrl", "field", "type", "gen")
        }
        self.global_syms: dict[int, int] = {}  # package declarations -> sym id
        self.type_by_ptr: dict[int, int | None] = {}
        self.type_by_key: dict[tuple, int] = {}
        self.tinfo: dict[int, tuple] = {}  # id -> (kind, left, right, elem, width, fields)
        self.names: dict[int, str] = {}
        self.n_dead = 0
        self.pending_refs: list = []
        self.def_rows: list = []
        self.max_line = 0
        self.sym_type: dict[int, int] = {}
        self.overridden: dict[int, set[str]] = {}
        self.arch_ends: list = []

    # ---------------------------------------------------------------- utilities

    def new_id(self, kind: str) -> int:
        self.next_id[kind] += 1
        return self.next_id[kind]

    def warn(self, msg: str) -> None:
        if len(self.warnings) < 200:
            self.warnings.append(msg)

    def file_id(self, sfe: int) -> int:
        fid = self.files.get(sfe)
        if fid is None:
            fid = self.files[sfe] = len(self.files) + 1
            path = self.src.path(sfe)
            try:
                st = os.stat(path)
                mtime, size = st.st_mtime, st.st_size
            except OSError:
                mtime = size = None
            self.con.execute("INSERT INTO file VALUES (?,?,?,?)", (fid, path, mtime, size))
        return fid

    def loc(self, location: int) -> tuple[int | None, int | None, int | None]:
        p = self.src.loc(location)
        if p is None:
            return None, None, None
        return self.file_id(p[0]), p[1], p[2]

    def at(self, n: int) -> tuple[int | None, int | None]:
        f, line, _ = self.loc(nodes.Get_Location(n))
        return f, line

    def text_at(self, location: int, stops: tuple[str, ...]) -> tuple[str, str]:
        p = self.src.loc(location)
        if p is None:
            return "", ""
        text, stop, _ = scan(self.src.text(p[0]), p[3], stops)
        return text, stop

    def name(self, decl: int) -> str:
        """The identifier as the declaration writes it (GHDL keeps names in lower case)."""
        s = self.names.get(decl)
        if s is None:
            s = G.name(decl)
            p = self.src.loc(nodes.Get_Location(decl))
            if p is not None and p[0] in G.USER_FILES:  # the libraries shout: STD_LOGIC
                written = self.src.text(p[0])[p[3]:p[3] + len(s)]
                if written.lower() == s:
                    s = written
            self.names[decl] = s
        return s

    def label(self, stmt: int, what: str = "") -> str:
        if nodes.Get_Label(stmt):
            return self.name(stmt)
        return f"{what or 'stmt'}@{self.at(stmt)[1]}"

    def last_line(self, n: int, depth: int = 0) -> int:
        """Largest line of anything below n: where a construct ends, nearly."""
        best = self.src.line_of(nodes.Get_Location(n)) or 0
        if depth > 60:
            return best
        for f in pyutils.fields_iter(n):
            if nodes_meta.get_field_type(f) != nodes_meta.types.Iir:
                continue
            attr = nodes_meta.get_field_attribute(f)
            if attr == nodes_meta.Attr.Chain:
                for c in G.chain(nodes_meta.Get_Iir(n, f)):
                    best = max(best, self.last_line(c, depth + 1))
            elif attr == nodes_meta.Attr.ANone:
                c = nodes_meta.Get_Iir(n, f)
                if c:
                    best = max(best, self.last_line(c, depth + 1))
        return best

    # ------------------------------------------------------------------- types

    def type_name(self, tnode: int) -> str:
        if not tnode:
            return "?"
        if has("Type_Declarator", tnode):
            d = nodes.Get_Type_Declarator(tnode)
            if d:
                return self.name(d)
        if has("Subtype_Type_Mark", tnode):
            m = nodes.Get_Subtype_Type_Mark(tnode)
            if m and nodes.Get_Kind(m) in NAMES:
                e = nodes.Get_Named_Entity(m)
                if e and has("Identifier", e):
                    return self.name(e)
        bt = G.base_type(tnode)
        if bt and bt != tnode:
            return self.type_name(bt)
        return "?"

    def element_node(self, tnode: int) -> int:
        if tnode and has("Element_Subtype", tnode):
            return nodes.Get_Element_Subtype(tnode)
        bt = G.base_type(tnode) if tnode else Null
        if bt and has("Element_Subtype", bt):
            return nodes.Get_Element_Subtype(bt)
        return Null

    def record_fields(self, tnode: int) -> list[tuple[str, int]]:
        bt = G.base_type(tnode) if tnode else Null
        if not bt or nodes.Get_Kind(bt) != K.Record_Type_Definition:
            return []
        out = []
        for el in pyutils.flist_iter(nodes.Get_Elements_Declaration_List(bt)):
            out.append((self.name(el), nodes.Get_Type(el)))
        return out

    def type_id(self, typ: int, tnode: int) -> int | None:
        """Id of the shape of an elaborated type (see the type table); None for one bit
        or for something without structure."""
        if not typ:
            return None
        if typ in self.type_by_ptr:
            return self.type_by_ptr[typ]
        self.type_by_ptr[typ] = None
        kind = G.type_kind(typ)
        width = G.type_width(typ)
        key = fields = None
        if kind in G.ARRAYS:
            b = G.array_bound(typ)
            el = G.array_element(typ)
            etid = self.type_id(el, self.element_node(tnode))
            if b.len:
                key = ("p", b.left, b.right, etid, width)
        elif kind == G.T_RECORD:
            els = G.record_elements(typ)
            named = self.record_fields(tnode)
            if len(els) == len(named) and width:
                fields = []
                hi = width - 1
                for (fname, fnode), ftyp in zip(named[:MAX_FIELDS], els, strict=False):
                    w = G.type_width(ftyp)
                    if w:
                        fields.append((fname, hi - w + 1, hi, self.type_id(ftyp, fnode),
                                       self.type_name(fnode)))
                    hi -= w
                key = ("s", None, None, None, width, tuple(fields))
        elif kind == G.T_DISCRETE and width > 1:
            key = ("p", width - 1, 0, None, width)
        if key is None:
            return None
        tid = self.type_by_key.get(key)
        if tid is None:
            tid = self.type_by_key[key] = len(self.type_by_key) + 1
            self.rows["type"].append((tid, *key[:5]))
            if fields:
                self.rows["field"].extend((tid, *f) for f in fields)
            self.tinfo[tid] = (*key[:5], {f[0].lower(): f[1:4] for f in fields or ()})
        self.type_by_ptr[typ] = tid
        return tid

    def type_text(self, typ: int, tnode: int) -> str:
        nm = self.type_name(tnode)
        named = tnode and has("Type_Declarator", tnode) and nodes.Get_Type_Declarator(tnode)
        if typ and not named and G.type_kind(typ) in G.ARRAYS:
            b = G.array_bound(typ)
            return f"{nm}({b.left} {'downto' if b.dir else 'to'} {b.right})"
        return nm

    # ----------------------------------------------------------------- symbols

    def add_sym(self, B: Body | None, scope_inst: int, decl: int, kind: str, rel: str, *,
                dirn=None, type_=None, width=None, value=None, overridden=None,
                type_id=None, name: str | None = None, body_id: int | None = None) -> int:
        sid = self.new_id("sym")
        fid, line = self.at(decl)
        if B is not None:
            if kind == "var":
                base, n = rel, 1
                while rel.lower() in B.rels:
                    n += 1
                    rel = f"{base}@{line}" if n == 2 else f"{base}@{line}.{n}"
                B.rels.add(rel.lower())
            B.syms[(scope_inst, decl)] = sid
            body_id = B.id
        else:
            self.global_syms[decl] = sid
        self.rows["sym"].append((sid, body_id, rel, name or self.name(decl), kind, dirn, type_,
                                 width, value, fid, line, overridden, type_id))
        if type_id is not None:
            self.sym_type[sid] = type_id
        return sid

    def lookup(self, B: Body, scope: Scope | None, decl: int) -> int | None:
        s = scope
        while s is not None:
            sid = B.syms.get((s.inst, decl))
            if sid is not None:
                return sid
            s = s.parent
        return self.global_syms.get(decl)

    def object_sym(self, B: Body, scope: Scope, decl: int, rel_prefix: str,
                   elaborated: bool = True) -> None:
        """A signal, port or variable."""
        k = nodes.Get_Kind(decl)
        tnode = nodes.Get_Type(decl)
        typ = 0
        if elaborated:
            try:
                typ = G.get_value(scope.inst, decl).typ or 0
            except Exception:
                typ = 0
        else:
            typ = G.declared_type(scope.inst, decl)
        dirn = None
        if k == K.Interface_Signal_Declaration:
            dirn = MODE.get(nodes.Get_Mode(decl), "in")
        self.add_sym(B, scope.inst, decl, "var", rel_prefix + self.name(decl), dirn=dirn,
                     type_=self.type_text(typ, tnode), width=G.type_width(typ) if typ else None,
                     type_id=self.type_id(typ, tnode) if typ else None)

    def constant_sym(self, B: Body | None, inst: int, decl: int, rel_prefix: str, kind: str,
                     overridden=None, body_id=None) -> None:
        tnode = nodes.Get_Type(decl)
        try:
            vt = G.get_value(inst, decl)
            value = G.value_text(inst, decl, self.name)
            width = G.type_width(vt.typ) if vt.typ else None
            ttext = self.type_text(vt.typ or 0, tnode)
        except Exception:
            value, width, ttext = None, None, self.type_name(tnode)
        if value is None and kind == "localparam" and has("Default_Value", decl) \
                and nodes.Get_Default_Value(decl):
            value = self.expr_text_of_decl(decl)  # not read (a record ...): as written
        if value is None and kind == "param":
            value = "?"  # a record, an array of something else than bits, or no value at all
        self.add_sym(B, inst, decl, kind, rel_prefix + self.name(decl), type_=ttext, width=width,
                     value=value, overridden=overridden, body_id=body_id)

    def expr_text_of_decl(self, decl: int) -> str | None:
        text, stop = self.text_at(nodes.Get_Location(decl), (";",))
        if ":=" in text:
            return clean(text.split(":=", 1)[1], 60) or None
        return None

    def type_decl_syms(self, B: Body | None, inst: int, decl: int, rel_prefix: str,
                       body_id=None) -> None:
        """A type: one typedef symbol, and one enum symbol per literal."""
        self.add_sym(B, inst, decl, "typedef", rel_prefix + self.name(decl), body_id=body_id)
        if nodes.Get_Kind(decl) != K.Type_Declaration:
            return
        tdef = nodes.Get_Type_Definition(decl)
        if not tdef or nodes.Get_Kind(tdef) != K.Enumeration_Type_Definition:
            return
        tname = self.name(decl)
        for lit in pyutils.flist_iter(nodes.Get_Enumeration_Literal_List(tdef)):
            if nodes.Get_Kind(lit) == K.Enumeration_Literal:
                self.add_sym(B, inst, lit, "enum", rel_prefix + self.name(lit), type_=tname,
                             value=str(nodes.Get_Enum_Pos(lit)), body_id=body_id)

    @staticmethod
    def implicit(d: int) -> bool:
        """A subprogram that a type declaration brings (an operator, to_string ...)."""
        return has("Implicit_Definition", d) and \
            nodes.Get_Implicit_Definition(d) != nodes.Iir_Predefined.PNone

    def decl_uses(self, B: Body, scope: Scope, d: int) -> None:
        """Constants, generics and types that a declaration names: in its subtype
        indication (bounds) and in its default value."""
        for field in ("Subtype_Indication", "Default_Value"):
            if has(field, d):
                n = getattr(nodes, "Get_" + field)(d)
                if n:
                    self.uses(B, scope, n, 0)

    def uses(self, B: Body, scope: Scope, n: int, depth: int) -> None:
        if not n or depth > 40:
            return
        k = nodes.Get_Kind(n)
        if k in NAMES:
            ent = nodes.Get_Named_Entity(n)
            if ent:
                ek = nodes.Get_Kind(ent)
                if ek in CONSTANTS or ek == K.Enumeration_Literal:
                    self.pending_refs.append((B, scope, ent, nodes.Get_Location(n), "x"))
                elif ek in (K.Type_Declaration, K.Subtype_Declaration):
                    self.pending_refs.append((B, scope, ent, nodes.Get_Location(n), "t"))
            if k != K.Selected_Name:
                return
        for f in pyutils.fields_iter(n):
            ft = nodes_meta.get_field_type(f)
            if ft == nodes_meta.types.Iir_Flist and f in (
                    nodes_meta.fields.Index_Constraint_List, nodes_meta.fields.Index_List):
                fl = nodes_meta.Get_Iir_Flist(n, f)
                if fl > 2:  # 0 null, 1 others, 2 all
                    for c in pyutils.flist_iter(fl):
                        self.uses(B, scope, c, depth + 1)
                continue
            if ft != nodes_meta.types.Iir:
                continue
            attr = nodes_meta.get_field_attribute(f)
            if attr in (nodes_meta.Attr.ANone, nodes_meta.Attr.Maybe_Ref):
                self.uses(B, scope, nodes_meta.Get_Iir(n, f), depth + 1)
            elif attr == nodes_meta.Attr.Chain:
                for c in G.chain(nodes_meta.Get_Iir(n, f)):
                    self.uses(B, scope, c, depth + 1)

    def declarations(self, B: Body, scope: Scope, decls: int, rel_prefix: str,
                     elaborated: bool = True) -> None:
        for d in G.chain(decls):
            try:
                k = nodes.Get_Kind(d)
                self.decl_uses(B, scope, d)
                if k in OBJECTS:
                    self.object_sym(B, scope, d, rel_prefix, elaborated)
                elif k == K.Constant_Declaration:
                    if elaborated:
                        self.constant_sym(B, scope.inst, d, rel_prefix, "localparam")
                    else:
                        self.add_sym(B, scope.inst, d, "localparam", rel_prefix + self.name(d),
                                     type_=self.type_name(nodes.Get_Type(d)),
                                     value=self.expr_text_of_decl(d))
                elif k in (K.Type_Declaration, K.Subtype_Declaration):
                    self.type_decl_syms(B, scope.inst, d, rel_prefix)
                elif k in (K.Function_Declaration, K.Procedure_Declaration):
                    if self.implicit(d):
                        continue  # the operators a type declaration brings
                    self.add_sym(B, scope.inst, d,
                                 "function" if k == K.Function_Declaration else "task",
                                 rel_prefix + self.name(d))
                elif k == K.Object_Alias_Declaration:
                    pass  # a use of the alias is a use of the object, see base()
            except Exception as ex:
                self.warn(f"declaration at {self.at(d)}: {ex!r}")

    # ------------------------------------------------------------- expressions

    def base(self, B: Body, scope: Scope, n: int):
        """(declaration, type id, lo, hi, [dynamic index expressions]) of a name that
        denotes an object or part of one; None for anything else. lo is None for the whole
        object."""
        k = nodes.Get_Kind(n)
        if k in NAMES:
            ent = nodes.Get_Named_Entity(n)
            if not ent:
                return None
            ek = nodes.Get_Kind(ent)
            if ek == K.Object_Alias_Declaration:
                return self.base(B, scope, nodes.Get_Name(ent))
            if ek not in OBJECTS:
                return None
            sid = self.lookup(B, scope, ent)
            tid = self.sym_type.get(sid) if sid is not None else None
            return ent, tid, None, None, []
        if k == K.Parenthesis_Expression:
            return self.base(B, scope, nodes.Get_Expression(n))
        if k not in SELECTS:
            return None
        b = self.base(B, scope, nodes.Get_Prefix(n))
        if b is None:
            return None
        decl, tid, lo, hi, dyn = b
        info = self.tinfo.get(tid) if tid is not None else None
        if k == K.Selected_Element:
            el = nodes.Get_Named_Entity(n)
            f = info[5].get(G.name(el)) if info and info[0] == "s" and el else None
            if f is None:
                return decl, None, lo, hi, dyn
            base_lo = lo or 0
            return decl, f[2], base_lo + f[0], base_lo + f[1], dyn
        if info is None or info[0] != "p":
            # no shape known: the whole of what the prefix is, indexes still count as reads
            if k == K.Indexed_Name:
                dyn = dyn + list(pyutils.flist_iter(nodes.Get_Index_List(n)))
            else:
                dyn = dyn + [nodes.Get_Suffix(n)]
            return decl, None, lo, hi, dyn
        if k == K.Indexed_Name:
            for idx in pyutils.flist_iter(nodes.Get_Index_List(n)):
                if info is None or info[0] != "p":
                    dyn = dyn + [idx]
                    tid = None
                    continue
                _, left, right, elem, width, _ = info
                n_el = abs(left - right) + 1
                ew = width // n_el
                if not ew:
                    return decl, None, lo, hi, dyn  # elements without bits (a null range)
                v = G.static_int(scope.inst, idx)
                if v is None or not min(left, right) <= v <= max(left, right):
                    dyn = dyn + [idx]
                    tid, info = None, None  # one element, which one is not known
                    continue
                base_lo = lo or 0
                lo = base_lo + abs(v - right) * ew
                hi = lo + ew - 1
                tid = elem
                info = self.tinfo.get(tid) if tid is not None else None
            return decl, tid, lo, hi, dyn
        # a slice
        rng = nodes.Get_Suffix(n)
        _, left, right, elem, width, _ = info
        n_el = abs(left - right) + 1
        ew = width // n_el
        if not ew:
            return decl, None, lo, hi, dyn
        bounds = self.range_bounds(scope, rng)
        if bounds is None:
            return decl, None, lo, hi, dyn + [rng]
        a, c = bounds
        inside = range(min(left, right), max(left, right) + 1)
        if a not in inside or c not in inside:
            return decl, None, lo, hi, dyn
        base_lo = lo or 0
        p1, p2 = abs(a - right), abs(c - right)
        return decl, None, base_lo + min(p1, p2) * ew, base_lo + (max(p1, p2) + 1) * ew - 1, dyn

    def range_bounds(self, scope: Scope, rng: int) -> tuple[int, int] | None:
        if nodes.Get_Kind(rng) != K.Range_Expression:
            return None
        a = G.static_int(scope.inst, nodes.Get_Left_Limit(rng))
        c = G.static_int(scope.inst, nodes.Get_Right_Limit(rng))
        if a is None or c is None:
            return None
        return a, c

    def leaves(self, B: Body, scope: Scope, n: int, out: list[Leaf], ctl: list[Leaf] | None = None,
               clocks: list[Leaf] | None = None, depth: int = 0) -> list[Leaf]:
        """Objects read by the expression n, appended to out. Index expressions that are
        not static go to ctl (out when ctl is None); the argument of an edge function, and
        the prefix of 'event, to clocks when that list is given."""
        if not n or depth > 200:
            return out
        k = nodes.Get_Kind(n)
        if k in NAMES or k in SELECTS:
            b = self.base(B, scope, n)
            if b is not None:
                decl, _tid, lo, hi, dyn = b
                out.append(Leaf(decl, lo, hi, nodes.Get_Location(n)))
                for d in dyn:
                    self.leaves(B, scope, d, ctl if ctl is not None else out, None, None, depth + 1)
                return out
            if k in NAMES:
                self.note_use(B, scope, n)
                return out
        elif k == K.Function_Call and clocks is not None:
            imp = nodes.Get_Implementation(n)
            if imp and G.name(imp) in EDGES:
                for a in G.chain(nodes.Get_Parameter_Association_Chain(n)):
                    if has("Actual", a):
                        self.leaves(B, scope, nodes.Get_Actual(a), clocks, None, None, depth + 1)
                return out
        elif k == K.Event_Attribute and clocks is not None:
            self.leaves(B, scope, nodes.Get_Prefix(n), clocks, None, None, depth + 1)
            return out
        for f in pyutils.fields_iter(n):
            ft = nodes_meta.get_field_type(f)
            if ft == nodes_meta.types.Iir:
                attr = nodes_meta.get_field_attribute(f)
                if attr == nodes_meta.Attr.ANone or (
                        attr == nodes_meta.Attr.Maybe_Ref and not nodes.Get_Is_Ref(n)):
                    self.leaves(B, scope, nodes_meta.Get_Iir(n, f), out, ctl, clocks, depth + 1)
                elif attr == nodes_meta.Attr.Chain:
                    for c in G.chain(nodes_meta.Get_Iir(n, f)):
                        self.leaves(B, scope, c, out, ctl, clocks, depth + 1)
            elif ft == nodes_meta.types.Iir_Flist and f == nodes_meta.fields.Index_List:
                for c in pyutils.flist_iter(nodes_meta.Get_Iir_Flist(n, f)):
                    self.leaves(B, scope, c, out, ctl, clocks, depth + 1)
        return out

    def note_use(self, B: Body, scope: Scope, n: int) -> None:
        """A name that is not a signal: a constant, generic, enumeration literal, function."""
        ent = nodes.Get_Named_Entity(n)
        if not ent:
            return
        ek = nodes.Get_Kind(ent)
        if ek in CONSTANTS or ek in (K.Enumeration_Literal, K.Function_Declaration):
            self.pending_refs.append((B, scope, ent, nodes.Get_Location(n), "x"))

    def enum_name(self, n: int) -> str | None:
        """The declared name when the expression is one enumeration literal."""
        while n and nodes.Get_Kind(n) == K.Parenthesis_Expression:
            n = nodes.Get_Expression(n)
        if not n:
            return None
        k = nodes.Get_Kind(n)
        ent = Null
        if k in NAMES:
            ent = nodes.Get_Named_Entity(n)
        elif k == K.Enumeration_Literal:
            ent = n
        if ent and nodes.Get_Kind(ent) == K.Enumeration_Literal and nodes.Get_Identifier(ent):
            s = self.name(ent)
            return s if s and s[0] != "'" else None
        return None

    def emit(self, table: str, owner: int, role, B: Body, scope: Scope, items: list[Leaf],
             ref_role: str | None = None) -> int:
        rows = self.rows[table]
        seen = set()
        for it in items:
            sid = self.lookup(B, scope, it.decl)
            if sid is None:
                continue
            if ref_role:
                fid, line, col = self.loc(it.loc)
                if fid is not None:
                    self.rows["ref"].append((sid, fid, line, col, ref_role))
            key = (sid, it.lo, it.hi, it.off)
            if key in seen:
                continue
            seen.add(key)
            if table == "conn_sym":
                rows.append((owner, sid, None, None, None, it.lo, it.hi, it.off))
            elif role is None:
                rows.append((owner, sid, None, None, None, it.lo, it.hi))
            else:
                rows.append((owner, role, sid, None, None, None, it.lo, it.hi))
        return len(seen)

    # ------------------------------------------------------------------- flows

    def add_flow(self, B: Body, scope: Scope, pid: int, stmt: int, targets: list[Leaf],
                 reads: list[Leaf], ctrl: list[Leaf], clocks, ctx, kind=None, value=None,
                 copy=None) -> None:
        if not targets and kind is None:
            return
        fid = self.new_id("flow")
        f, line = self.at(stmt)
        self.max_line = max(self.max_line, line or 0)
        if any(self.lookup(B, scope, r.decl) is not None for r in reads):
            value = None
        self.rows["flow"].append((fid, pid, B.id, f, line, ctx, kind, value, copy))
        self.emit("access", fid, "w", B, scope, targets, "w")
        self.emit("access", fid, "r", B, scope, reads, "r")
        if ctrl:
            self.emit("access", fid, "c", B, scope, ctrl, "c")
        if clocks:
            self.emit("access", fid, "k", B, scope, clocks)

    def cond(self, B: Body, scope: Scope, pid: int, ctx, exprs: list[int], kind: str,
             text: str | None, clocks: list[Leaf] | None = None) -> int | None:
        """Open a condition context below ctx for the signals these expressions read."""
        items: list[Leaf] = []
        for e in exprs:
            self.leaves(B, scope, e, items, None, clocks)
        if clocks:
            # `clk'event and clk = '1'`: the level test belongs to the edge
            edge = {c.decl for c in clocks}
            items = [i for i in items if i.decl not in edge]
        if not items:
            return ctx
        cid = self.new_id("ctx")
        if not self.emit("ctrl", cid, None, B, scope, items, "c"):
            self.next_id["ctx"] -= 1
            return ctx
        self.rows["ctx"].append((cid, ctx, pid, B.id, kind, text))
        return cid

    def branch(self, B: Body, pid: int, ctx, parent, kind: str, text: str | None = None):
        if ctx is None or ctx == parent:
            return ctx
        cid = self.new_id("ctx")
        self.rows["ctx"].append((cid, ctx, pid, B.id, kind, text))
        return cid

    def target(self, B: Body, scope: Scope, t: int, targets: list[Leaf], idx: list[Leaf]) -> None:
        if not t:
            return
        if nodes.Get_Kind(t) == K.Aggregate:
            for a in G.chain(nodes.Get_Association_Choices_Chain(t)):
                if has("Associated_Expr", a):
                    self.target(B, scope, nodes.Get_Associated_Expr(a), targets, idx)
            return
        b = self.base(B, scope, t)
        if b is None:
            return
        decl, _tid, lo, hi, dyn = b
        targets.append(Leaf(decl, lo, hi, nodes.Get_Location(t)))
        for d in dyn:
            self.leaves(B, scope, d, idx)

    def rhs_text(self, stmt: int) -> str | None:
        text, _ = self.text_at(nodes.Get_Location(stmt), (";",))
        for op in ("<=", ":="):
            if op in text:
                return clean(text.split(op, 1)[1], 60) or None
        return None

    def waveforms(self, B: Body, scope: Scope, chain_: int, reads: list[Leaf],
                  ctl: list[Leaf]) -> int:
        """Reads of a waveform chain; the value expression when there is exactly one."""
        only, n = Null, 0
        for w in G.chain(chain_):
            if nodes.Get_Kind(w) != K.Waveform_Element:
                continue
            v = nodes.Get_We_Value(w)
            self.leaves(B, scope, v, reads, ctl)
            only, n = v, n + 1
        return only if n == 1 else Null

    def assign(self, B: Body, scope: Scope, pid: int, s: int, ctx, clocks) -> None:
        k = nodes.Get_Kind(s)
        targets: list[Leaf] = []
        idx: list[Leaf] = []
        reads: list[Leaf] = []
        self.target(B, scope, nodes.Get_Target(s), targets, idx)
        value = None
        moved = Null  # the right-hand side, when there is one expression
        if k in (K.Simple_Signal_Assignment_Statement, K.Concurrent_Simple_Signal_Assignment):
            moved = v = self.waveforms(B, scope, nodes.Get_Waveform_Chain(s), reads, idx)
            value = (self.enum_name(v) if v else None) or self.rhs_text(s)
        elif k in (K.Conditional_Signal_Assignment_Statement,
                   K.Concurrent_Conditional_Signal_Assignment):
            for cw in G.chain(nodes.Get_Conditional_Waveform_Chain(s)):
                self.waveforms(B, scope, nodes.Get_Waveform_Chain(cw), reads, idx)
                self.leaves(B, scope, nodes.Get_Condition(cw), idx)
        elif k in (K.Selected_Waveform_Assignment_Statement,
                   K.Concurrent_Selected_Signal_Assignment):
            self.leaves(B, scope, nodes.Get_Expression(s), idx)
            for sw in G.chain(nodes.Get_Selected_Waveform_Chain(s)):
                if has("Associated_Chain", sw) and not nodes.Get_Same_Alternative_Flag(sw):
                    self.waveforms(B, scope, nodes.Get_Associated_Chain(sw), reads, idx)
        elif k == K.Variable_Assignment_Statement:
            moved = v = nodes.Get_Expression(s)
            self.leaves(B, scope, v, reads, idx)
            value = self.enum_name(v) or self.rhs_text(s)
            # `v := v or x` runs in sequence: the variable does not feed itself
            mine = {t.decl for t in targets}
            reads = [r for r in reads if r.decl not in mine]
        elif k == K.Conditional_Variable_Assignment_Statement:
            for ce in G.chain(nodes.Get_Conditional_Expression_Chain(s)):
                self.leaves(B, scope, nodes.Get_Expression(ce), reads, idx)
                self.leaves(B, scope, nodes.Get_Condition(ce), idx)
        else:
            return
        if idx:
            value = None
        copy = None
        if moved and not idx and len(targets) == 1 and len(reads) == 1 \
                and nodes.Get_Kind(moved) in NAMES + SELECTS:
            b = self.base(B, scope, moved)
            if b is not None and not b[4] and b[0] == reads[0].decl:
                copy = 1
        self.add_flow(B, scope, pid, s, targets, reads, idx, clocks, ctx, value=value,
                      copy=copy)

    def call(self, B: Body, scope: Scope, pid: int, s: int, ctx, clocks) -> None:
        """A procedure call: actuals of out / inout parameters are written, the rest read."""
        call = nodes.Get_Procedure_Call(s)
        imp = nodes.Get_Implementation(call)
        inter = nodes.Get_Interface_Declaration_Chain(imp) if imp and has(
            "Interface_Declaration_Chain", imp) else Null
        targets: list[Leaf] = []
        reads: list[Leaf] = []
        idx: list[Leaf] = []
        for a in G.chain(nodes.Get_Parameter_Association_Chain(call)):
            formal = inter
            if has("Formal", a) and nodes.Get_Formal(a):
                fb = nodes.Get_Formal(a)
                while nodes.Get_Kind(fb) in SELECTS:
                    fb = nodes.Get_Prefix(fb)
                formal = nodes.Get_Named_Entity(fb) if nodes.Get_Kind(fb) in NAMES else Null
            if inter:
                inter = nodes.Get_Chain(inter)
            if not has("Actual", a):
                continue
            actual = nodes.Get_Actual(a)
            mode = nodes.Iir_Mode.In_Mode
            if formal and has("Mode", formal):
                mode = nodes.Get_Mode(formal)
            if mode in (nodes.Iir_Mode.Out_Mode, nodes.Iir_Mode.Inout_Mode):
                self.target(B, scope, actual, targets, idx)
            if mode != nodes.Iir_Mode.Out_Mode:
                self.leaves(B, scope, actual, reads, idx)
        if targets:
            self.add_flow(B, scope, pid, s, targets, reads, idx, clocks, ctx)

    def choices_text(self, alt: int) -> str | None:
        text, stop = self.text_at(nodes.Get_Location(alt), ("=>",))
        if text.lstrip().lower().startswith("when"):
            text = after_word(text, "when")
        text = clean(text, 80)
        return text or None

    def choice_names(self, first: int) -> str | None:
        """Choices of one alternative, enumeration literals by their declared names."""
        parts = []
        c = first
        while c:
            k = nodes.Get_Kind(c)
            if k == K.Choice_By_Others:
                return None
            if k == K.Choice_By_Expression:
                nm = self.enum_name(nodes.Get_Choice_Expression(c))
                if nm is None:
                    return self.choices_text(first)
                parts.append(nm)
            else:
                return self.choices_text(first)
            c = nodes.Get_Chain(c)
            if not c or not nodes.Get_Same_Alternative_Flag(c):
                break
        return ", ".join(parts) or None

    def sequential(self, B: Body, scope: Scope, pid: int, stmts: int, ctx, clocks) -> None:
        for s in G.chain(stmts):
            try:
                self.statement(B, scope, pid, s, ctx, clocks)
            except Exception as ex:
                self.warn(f"statement at {self.at(s)}: {ex!r}")

    def statement(self, B: Body, scope: Scope, pid: int, s: int, ctx, clocks) -> None:
        k = nodes.Get_Kind(s)
        if k in (K.Simple_Signal_Assignment_Statement, K.Conditional_Signal_Assignment_Statement,
                 K.Selected_Waveform_Assignment_Statement, K.Variable_Assignment_Statement,
                 K.Conditional_Variable_Assignment_Statement):
            self.assign(B, scope, pid, s, ctx, clocks)
        elif k == K.If_Statement:
            self.if_chain(B, scope, pid, s, ctx, clocks, True)
        elif k == K.Case_Statement:
            sel = nodes.Get_Expression(s)
            text, _ = self.text_at(nodes.Get_Location(s), ("is",))
            c = self.cond(B, scope, pid, ctx, [sel], "case",
                          clean(after_word(text, "case"), 80) or None)
            alt = nodes.Get_Case_Statement_Alternative_Chain(s)
            while alt:
                group = alt
                nxt = nodes.Get_Chain(alt)
                while nxt and nodes.Get_Same_Alternative_Flag(nxt):
                    nxt = nodes.Get_Chain(nxt)
                if nodes.Get_Kind(group) == K.Choice_By_Others:
                    ic = self.branch(B, pid, c, ctx, "default")
                else:
                    ic = self.branch(B, pid, c, ctx, "item", self.choice_names(group))
                self.sequential(B, scope, pid, nodes.Get_Associated_Chain(group), ic, clocks)
                alt = nxt
        elif k in (K.For_Loop_Statement, K.While_Loop_Statement):
            c = ctx
            if k == K.While_Loop_Statement and nodes.Get_Condition(s):
                c = self.cond(B, scope, pid, ctx, [nodes.Get_Condition(s)], "loop", None)
            self.sequential(B, scope, pid, nodes.Get_Sequential_Statement_Chain(s), c, clocks)
        elif k == K.Procedure_Call_Statement:
            self.call(B, scope, pid, s, ctx, clocks)
        elif k == K.Assertion_Statement:
            reads: list[Leaf] = []
            self.leaves(B, scope, nodes.Get_Assertion_Condition(s), reads)
            if reads:
                self.add_flow(B, scope, pid, s, [], reads, [], (), ctx, kind="assert")

    def if_chain(self, B: Body, scope: Scope, pid: int, clause: int, ctx, clocks,
                 first: bool) -> None:
        """if / elsif / else: an elsif is an if inside the else of the one before."""
        while clause:
            cnd = nodes.Get_Condition(clause)
            stmts = nodes.Get_Sequential_Statement_Chain(clause)
            if not cnd:
                self.sequential(B, scope, pid, stmts, ctx, clocks)
                return
            text, _ = self.text_at(nodes.Get_Location(clause), ("then",))
            text = clean(after_word(text, "if" if first else "elsif"), 80)
            c = self.cond(B, scope, pid, ctx, [cnd], "if", text or None, [])
            self.sequential(B, scope, pid, stmts, c, clocks)
            clause = nodes.Get_Else_Clause(clause)
            if not clause:
                return  # no else: the check for latches counts on there being no level
            ctx, first = self.branch(B, pid, c, ctx, "else"), False

    def find_clocks(self, B: Body, scope: Scope, n: int, out: list[Leaf], depth: int = 0) -> None:
        """Signals of every edge test below n: rising_edge (c), c'event."""
        if not n or depth > 200:
            return
        k = nodes.Get_Kind(n)
        if k == K.Function_Call:
            imp = nodes.Get_Implementation(n)
            if imp and G.name(imp) in EDGES:
                self.leaves(B, scope, n, [], None, out)
                return
        elif k == K.Event_Attribute:
            self.leaves(B, scope, n, [], None, out)
            return
        elif k in NAMES:
            return
        for f in pyutils.fields_iter(n):
            if nodes_meta.get_field_type(f) != nodes_meta.types.Iir:
                continue
            attr = nodes_meta.get_field_attribute(f)
            if attr == nodes_meta.Attr.ANone or (
                    attr == nodes_meta.Attr.Maybe_Ref and not nodes.Get_Is_Ref(n)):
                self.find_clocks(B, scope, nodes_meta.Get_Iir(n, f), out, depth + 1)
            elif attr == nodes_meta.Attr.Chain:
                for c in G.chain(nodes_meta.Get_Iir(n, f)):
                    self.find_clocks(B, scope, c, out, depth + 1)

    def add_proc(self, B: Body, kind: str, seq: int, clock, stmt: int,
                 pid: int | None = None) -> int:
        pid = pid or self.new_id("proc")
        fid, line = self.at(stmt)
        self.rows["proc"].append((pid, B.id, kind, seq, clock, fid, line,
                                  max(self.max_line, line or 0)))
        return pid

    def process(self, B: Body, scope: Scope, p: int) -> None:
        rel = scope.prefix + self.label(p, "process") + "."
        self.declarations(B, scope, nodes.Get_Declaration_Chain(p), rel, elaborated=False)
        edge: list[Leaf] = []
        self.find_clocks(B, scope, nodes.Get_Sequential_Statement_Chain(p), edge)
        clocks: list[Leaf] = []
        text = None
        if edge:
            seen = set()
            for c in edge:
                if c.decl not in seen:
                    seen.add(c.decl)
                    clocks.append(c)
            names = [self.name(c.decl) for c in clocks]
            others: list[Leaf] = []
            if nodes.Get_Kind(p) == K.Sensitized_Process_Statement:
                sl = nodes.Get_Sensitivity_List(p)
                if sl > 1:  # 0: none, 1: process (all)
                    for e in pyutils.list_iter(sl):
                        self.leaves(B, scope, e, others)
            extra = []
            for o in others:
                if o.decl not in seen:
                    seen.add(o.decl)
                    clocks.append(o)
                    extra.append(self.name(o.decl))
            text = " or ".join([f"edge {n}" for n in names] + extra)
        pid = self.new_id("proc")
        self.max_line = 0
        self.sequential(B, scope, pid, nodes.Get_Sequential_Statement_Chain(p), None, tuple(clocks))
        self.add_proc(B, "process", int(bool(edge)), text, p, pid)

    # ------------------------------------------------------------- concurrent

    def concurrent(self, B: Body, scope: Scope, stmts: int) -> None:
        for s in G.chain(stmts):
            try:
                self.concurrent_stmt(B, scope, s)
            except Exception as ex:
                self.warn(f"concurrent statement at {self.at(s)}: {ex!r}\n{traceback.format_exc()}")

    def concurrent_stmt(self, B: Body, scope: Scope, s: int) -> None:
        k = nodes.Get_Kind(s)
        if k in CONC_ASSIGN:
            self.max_line = 0
            pid = self.add_proc(B, "assign", 0, None, s)
            self.assign(B, scope, pid, s, None, ())
        elif k in PROCESSES:
            self.process(B, scope, s)
        elif k == K.Component_Instantiation_Statement:
            self.child(B, scope, s)
        elif k == K.Concurrent_Procedure_Call_Statement:
            self.max_line = 0
            pid = self.add_proc(B, "process", 0, None, s)
            self.call(B, scope, pid, s, None, ())
        elif k == K.Concurrent_Assertion_Statement:
            reads: list[Leaf] = []
            self.leaves(B, scope, nodes.Get_Assertion_Condition(s), reads)
            self.max_line = 0
            pid = self.add_proc(B, "assert", 0, None, s)
            self.add_flow(B, scope, pid, s, [], reads, [], (), None, kind="assert")
        elif k == K.Block_Statement:
            sub = G.sub_instance(scope.inst, s)
            if sub:
                sc = Scope(sub, scope.prefix + self.label(s, "block") + ".", scope)
                self.declarations(B, sc, nodes.Get_Declaration_Chain(s), sc.prefix)
                self.concurrent(B, sc, nodes.Get_Concurrent_Statement_Chain(s))
        elif k == K.If_Generate_Statement:
            self.if_generate(B, scope, s)
        elif k == K.For_Generate_Statement:
            self.for_generate(B, scope, s)
        elif k == K.Case_Generate_Statement:
            self.case_generate(B, scope, s)

    def gen_contents(self, body: int) -> str | None:
        """What a generate body that is off would instantiate: 'label:entity' words."""
        words: list[str] = []

        def walk(stmts: int, depth: int) -> None:
            for st in G.chain(stmts):
                kk = nodes.Get_Kind(st)
                if kk == K.Component_Instantiation_Statement:
                    words.append(f"{self.label(st)}:{self.unit_name(st)}")
                elif kk == K.Block_Statement and depth < 8:
                    walk(nodes.Get_Concurrent_Statement_Chain(st), depth + 1)
                elif kk == K.For_Generate_Statement and depth < 8:
                    walk(nodes.Get_Concurrent_Statement_Chain(
                        nodes.Get_Generate_Statement_Body(st)), depth + 1)
                elif kk == K.If_Generate_Statement and depth < 8:
                    cl = st
                    while cl:
                        walk(nodes.Get_Concurrent_Statement_Chain(
                            nodes.Get_Generate_Statement_Body(cl)), depth + 1)
                        cl = nodes.Get_Generate_Else_Clause(cl)

        if body:
            walk(nodes.Get_Concurrent_Statement_Chain(body), 0)
        return " ".join(words[:40]) or None

    def gen_scope(self, B: Body, scope: Scope, sub: int, rel: str) -> None:
        body = G.source_scope(sub)
        sc = Scope(sub, rel + ".", scope)
        self.declarations(B, sc, nodes.Get_Declaration_Chain(body), sc.prefix)
        self.concurrent(B, sc, nodes.Get_Concurrent_Statement_Chain(body))

    def if_generate(self, B: Body, scope: Scope, s: int) -> None:
        rel = scope.prefix + self.label(s, "generate")
        sub = G.sub_instance(scope.inst, s)
        taken = G.source_scope(sub) if sub else Null
        clause, negated, first = s, [], True
        while clause:
            body = nodes.Get_Generate_Statement_Body(clause)
            cnd = nodes.Get_Condition(clause)
            fid, line = self.at(clause if not first else s)
            if cnd:
                text, _ = self.text_at(nodes.Get_Location(clause), ("generate",))
                text = clean(after_word(text, "if" if first else "elsif"), 100)
                kind, cond = ("if" if first else "else"), " && ".join(negated + [f"({text})"])
                negated.append(f"!({text})")
            else:
                kind, cond = "else", " && ".join(negated)
            on = body == taken
            self.rows["gen"].append((B.id, rel, kind, cond, int(on), fid, line,
                                     self.last_line(body) + 1,
                                     None if on else self.gen_contents(body)))
            if not on:
                self.n_dead += 1
            clause, first = nodes.Get_Generate_Else_Clause(clause), False
        if sub:
            self.gen_scope(B, scope, sub, rel)

    def case_generate(self, B: Body, scope: Scope, s: int) -> None:
        rel = scope.prefix + self.label(s, "generate")
        sub = G.sub_instance(scope.inst, s)
        taken = G.source_scope(sub) if sub else Null
        text, _ = self.text_at(nodes.Get_Location(s), ("generate",))
        sel = clean(after_word(text, "case"), 80)
        for alt in G.chain(nodes.Get_Case_Statement_Alternative_Chain(s)):
            if nodes.Get_Same_Alternative_Flag(alt):
                continue
            body = nodes.Get_Associated_Block(alt)
            if not body:
                continue
            fid, line = self.at(alt)
            on = body == taken
            if nodes.Get_Kind(alt) == K.Choice_By_Others:
                kind, cond = "default", f"({sel}) matches no other choice"
            else:
                kind, cond = "case", f"({sel}) = {self.choices_text(alt) or '?'}"
            self.rows["gen"].append((B.id, rel, kind, cond, int(on), fid, line,
                                     self.last_line(body) + 1,
                                     None if on else self.gen_contents(body)))
        if sub:
            self.gen_scope(B, scope, sub, rel)

    def for_generate(self, B: Body, scope: Scope, s: int) -> None:
        rel = scope.prefix + self.label(s, "generate")
        gen = G.sub_instance(scope.inst, s)
        n = G.generate_count(gen) if gen else 0
        it = nodes.Get_Parameter_Specification(s)
        body = nodes.Get_Generate_Statement_Body(s)
        text, _ = self.text_at(nodes.Get_Location(s), ("generate",))
        fid, line = self.at(s)
        self.rows["gen"].append((B.id, rel, "loop", "for " + clean(after_word(text, "for"), 100), n,
                                 fid, line, self.last_line(body) + 1,
                                 None if n else self.gen_contents(body)))
        for i in range(1, n + 1):
            sub = G.generate_sub_instance(gen, i)
            if not sub:
                continue
            v = G.discrete(G.get_value(sub, it))
            lit = G.enum_literal(nodes.Get_Type(it), v) if v is not None else Null
            self.gen_scope_iter(B, scope, sub, f"{rel}[{self.name(lit) if lit else v}]", it)

    def gen_scope_iter(self, B: Body, scope: Scope, sub: int, rel: str, it: int) -> None:
        body = G.source_scope(sub)
        sc = Scope(sub, rel + ".", scope)
        self.constant_sym(B, sub, it, sc.prefix, "localparam")
        self.declarations(B, sc, nodes.Get_Declaration_Chain(body), sc.prefix)
        self.concurrent(B, sc, nodes.Get_Concurrent_Statement_Chain(body))

    # --------------------------------------------------------------- instances

    def unit_name(self, stmt: int) -> str:
        u = nodes.Get_Instantiated_Unit(stmt)
        k = nodes.Get_Kind(u)
        if k in NAMES:
            e = nodes.Get_Named_Entity(u)
            return self.name(e) if e else G.name(u)
        if k == K.Entity_Aspect_Entity:
            en = nodes.Get_Entity_Name(u)
            e = nodes.Get_Named_Entity(en) if en and nodes.Get_Kind(en) in NAMES else Null
            return self.name(e) if e else "?"
        return "?"

    def body_of(self, inst: int, slot: tuple) -> tuple[int, bool]:
        """Body id of an elaborated architecture instance, and whether it is new."""
        arch = G.source_scope(inst)
        ent = G.get_entity(arch)
        key: list = [arch]
        for g in G.chain(nodes.Get_Generic_Chain(ent)):
            if nodes.Get_Kind(g) == K.Interface_Constant_Declaration:
                try:
                    vt = G.get_value(inst, g)
                    v = G.value_text(inst, g, self.name)
                    if v is None:
                        key.append(slot)  # a value that cannot be compared: a body of its own
                    key.append((v, G.type_width(vt.typ) if vt.typ else None))
                except Exception:
                    key.append(slot)
            else:
                key.append(slot)  # a generic type, package or subprogram
        for p in G.chain(nodes.Get_Port_Chain(ent)):
            try:
                typ = G.get_value(inst, p).typ
                key.append((G.type_width(typ), self.type_id(typ, nodes.Get_Type(p))))
            except Exception:
                key.append(slot)
        k = tuple(key)
        bid = self.body_ids.get(k)
        if bid is not None:
            return bid, False
        bid = self.body_ids[k] = len(self.body_ids) + 1
        self.body_rows[bid] = [bid, self.name(ent), "entity", None]
        return bid, True

    def child(self, B: Body, scope: Scope, s: int) -> None:
        crel = scope.prefix + self.label(s, "inst")
        cid = self.new_id("child")
        fid, line = self.at(s)
        sub = G.sub_instance(scope.inst, s)
        formal_scope = formal_inst = Null
        cbid = None
        def_name = self.unit_name(s)
        via_component = False
        if sub:
            src = G.source_scope(sub)
            if nodes.Get_Kind(src) == K.Component_Declaration:
                via_component = True
                formal_scope = src
                formal_inst = sub
                sub = G.component_instance(sub)
            if sub:
                arch = G.source_scope(sub)
                ent = G.get_entity(arch)
                def_name = self.name(ent)
                cbid, new = self.body_of(sub, ("slot", B.id, crel))
                if new:
                    self.queue.append((sub, cbid))
                if not via_component:
                    formal_scope, formal_inst = ent, sub
        self.rows["child"].append((cid, B.id, crel, crel.rsplit(".", 1)[-1], def_name, cbid,
                                   fid, line, None))
        # generics the instantiation sets
        set_here: set[str] = set()
        for a in G.chain(nodes.Get_Generic_Map_Aspect_Chain(s)):
            if has("Formal", a) and nodes.Get_Formal(a):
                f = nodes.Get_Formal(a)
                while nodes.Get_Kind(f) in SELECTS:
                    f = nodes.Get_Prefix(f)
                if nodes.Get_Kind(f) in NAMES:
                    set_here.add(G.ident(nodes.Get_Identifier(f)))
            if has("Actual", a):
                self.leaves(B, scope, nodes.Get_Actual(a), [])
        bind = self.binding(s) if via_component else Null
        for a in G.chain(nodes.Get_Generic_Map_Aspect_Chain(bind)) if bind else ():
            if not (has("Formal", a) and has("Actual", a) and nodes.Get_Formal(a)):
                continue
            f, act = nodes.Get_Formal(a), nodes.Get_Actual(a)
            if nodes.Get_Kind(f) not in NAMES:
                continue
            passed_on = act and nodes.Get_Kind(act) in NAMES and nodes.Get_Kind(
                nodes.Get_Named_Entity(act) or act) == K.Interface_Constant_Declaration
            if not passed_on:
                set_here.add(G.ident(nodes.Get_Identifier(f)))
        if cbid is not None and cbid not in self.overridden:
            self.overridden[cbid] = set_here
        self.connections(B, scope, s, cid, formal_scope, (fid, line), formal_inst,
                         self.bound_names(s) if via_component and cbid is not None else {})

    def formal_of(self, a: int, positional: int):
        """(interface declaration, lo, hi of the formal inside the port) of an association."""
        if has("Formal", a) and nodes.Get_Formal(a):
            f = nodes.Get_Formal(a)
            fb = f
            while nodes.Get_Kind(fb) in SELECTS:
                fb = nodes.Get_Prefix(fb)
            ent = nodes.Get_Named_Entity(fb) if nodes.Get_Kind(fb) in NAMES else Null
            return ent, f if f != fb else Null
        return positional, Null

    def binding(self, s: int) -> int:
        """The binding indication of a component instance: from a configuration
        declaration, or from a specification in the architecture."""
        for field in ("Component_Configuration", "Configuration_Specification"):
            if has(field, s):
                spec = getattr(nodes, "Get_" + field)(s)
                if spec and nodes.Get_Binding_Indication(spec):
                    return nodes.Get_Binding_Indication(spec)
        return Null

    def bound_names(self, s: int) -> dict[int, str]:
        """Port of the component -> the port of the entity it is bound to, where the
        binding (`for u : comp use entity e port map (a => i)`) gives it another name."""
        out: dict[int, str] = {}
        bind = self.binding(s)
        if not bind:
            return out
        for a in G.chain(nodes.Get_Port_Map_Aspect_Chain(bind)):
            if not (has("Formal", a) and has("Actual", a)):
                continue
            f, act = nodes.Get_Formal(a), nodes.Get_Actual(a)
            if not f or not act or nodes.Get_Kind(f) not in NAMES \
                    or nodes.Get_Kind(act) not in NAMES:
                continue
            port, comp_port = nodes.Get_Named_Entity(f), nodes.Get_Named_Entity(act)
            if port and comp_port and self.name(port).lower() != self.name(comp_port).lower():
                out[comp_port] = self.name(port)
        return out

    def connections(self, B: Body, scope: Scope, s: int, cid: int, formal_scope: int,
                    inst_loc, sub: int = Null, renamed: dict[int, str] | None = None) -> None:
        renamed = renamed or {}

        def pname(port: int) -> str:
            return renamed.get(port) or self.name(port)

        ports = list(G.chain(nodes.Get_Port_Chain(formal_scope))) if formal_scope else []
        connected: set[int] = set()
        pos, named = 0, False
        for a in G.chain(nodes.Get_Port_Map_Aspect_Chain(s)):
            k = nodes.Get_Kind(a)
            if has("Formal", a) and nodes.Get_Formal(a):
                named = True
            elif named:
                continue  # analysis adds an `open` for a port the map leaves out
            if k == K.Association_Element_By_Individual:
                continue  # the head analysis puts before `p.a => x, p.b => y`
            positional = ports[pos] if pos < len(ports) else Null
            port, part = self.formal_of(a, positional)
            if not named:
                pos += 1
            if not port:
                continue
            connected.add(port)
            dirn = MODE.get(nodes.Get_Mode(port), "in") if has("Mode", port) else "in"
            fid, line = self.at(a)
            if fid is None:
                fid, line = inst_loc
            conn_id = self.new_id("conn")
            if k == K.Association_Element_Open or not has("Actual", a):
                self.rows["conn"].append((conn_id, cid, B.id, pname(port), dirn,
                                          self.port_default(port, dirn), fid, line))
                continue
            actual = nodes.Get_Actual(a)
            text, _ = self.text_at(nodes.Get_Location(a), (",",))
            if "=>" in text:
                text = text.split("=>", 1)[1]
            if part:
                # the formal is where the association starts in the source
                whole, _ = self.text_at(self.name_start(part), (",",))
                if "=>" in whole:
                    text = whole
            self.rows["conn"].append((conn_id, cid, B.id, pname(port), dirn, clean(text, 120),
                                      fid, line))
            items: list[Leaf] = []
            b = self.base(B, scope, actual) if nodes.Get_Kind(actual) in NAMES + SELECTS else None
            if b is not None:
                decl, _tid, lo, hi, dyn = b
                off = 0 if not dyn else None
                if part and off is not None:
                    off = self.formal_offset(scope, sub, port, part)
                items.append(Leaf(decl, lo, hi, nodes.Get_Location(actual), off))
                idx: list[Leaf] = []
                for d in dyn:
                    self.leaves(B, scope, d, idx)
                for leaf in idx:
                    sid = self.lookup(B, scope, leaf.decl)
                    f2, l2, c2 = self.loc(leaf.loc)
                    if sid is not None and f2 is not None:
                        self.rows["ref"].append((sid, f2, l2, c2, "c"))
            else:
                self.leaves(B, scope, actual, items)
            self.emit("conn_sym", conn_id, None, B, scope, items, "p")
        for p in ports:
            if p not in connected and nodes.Get_Kind(p) == K.Interface_Signal_Declaration:
                conn_id = self.new_id("conn")
                dirn = MODE.get(nodes.Get_Mode(p), "in")
                self.rows["conn"].append((conn_id, cid, B.id, pname(p), dirn,
                                          self.port_default(p, dirn), *inst_loc))

    def name_start(self, n: int) -> int:
        """Location of the first identifier of a selected / indexed / sliced name."""
        while nodes.Get_Kind(n) in SELECTS:
            n = nodes.Get_Prefix(n)
        return nodes.Get_Location(n)

    def port_default(self, port: int, dirn: str) -> str | None:
        """What an input that is left open is worth: its default value, when it has one."""
        if dirn == "in" and has("Default_Value", port) and nodes.Get_Default_Value(port):
            text = self.expr_text_of_decl(port)
            return f"{text} (default)" if text else "(default)"
        return None

    def formal_offset(self, scope: Scope, sub: int, port: int, part: int) -> int | None:
        """Bit of the port that an individually associated formal (`p.field => s`,
        `p(3 downto 0) => s`) starts at; None when the shape of the port is not known."""
        if not sub:
            return None
        try:
            tid = self.type_id(G.get_value(sub, port).typ, nodes.Get_Type(port))
        except Exception:
            return None
        got = self.part_range(scope, part, tid)
        return got[1] if got else None

    def part_range(self, scope: Scope, n: int, root: int | None):
        """(type id, lo, hi) of a selection inside an object of type `root`; the indexes
        are static in `scope`. None when it cannot be placed."""
        k = nodes.Get_Kind(n)
        if k not in SELECTS:
            return (root, 0, None) if root is not None else None
        got = self.part_range(scope, nodes.Get_Prefix(n), root)
        info = self.tinfo.get(got[0]) if got and got[0] is not None else None
        if info is None:
            return None
        _, lo, _hi = got
        if k == K.Selected_Element:
            el = nodes.Get_Named_Entity(n)
            f = info[5].get(G.name(el)) if info[0] == "s" and el else None
            return (f[2], lo + f[0], lo + f[1]) if f else None
        if info[0] != "p":
            return None
        _, left, right, elem, width, _ = info
        ew = width // (abs(left - right) + 1)
        if not ew:
            return None
        inside = range(min(left, right), max(left, right) + 1)
        if k == K.Indexed_Name:
            idx = list(pyutils.flist_iter(nodes.Get_Index_List(n)))
            v = G.static_int(scope.inst, idx[0]) if len(idx) == 1 else None
            if v is None or v not in inside:
                return None
            return elem, lo + abs(v - right) * ew, lo + abs(v - right) * ew + ew - 1
        bounds = self.range_bounds(scope, nodes.Get_Suffix(n))
        if bounds is None or bounds[0] not in inside or bounds[1] not in inside:
            return None
        p1, p2 = sorted(abs(x - right) for x in bounds)
        return None, lo + p1 * ew, lo + (p2 + 1) * ew - 1

    def index_body(self, inst: int, bid: int) -> None:
        B = Body(bid)
        arch = G.source_scope(inst)
        ent = G.get_entity(arch)
        scope = Scope(inst, "", None)
        overridden = self.overridden.get(bid, set())
        for g in G.chain(nodes.Get_Generic_Chain(ent)):
            if nodes.Get_Kind(g) == K.Interface_Constant_Declaration:
                self.constant_sym(B, inst, g, "", "param", overridden=int(G.name(g) in overridden))
        for p in G.chain(nodes.Get_Port_Chain(ent)):
            if nodes.Get_Kind(p) == K.Interface_Signal_Declaration:
                self.object_sym(B, scope, p, "")
        for d in [*G.chain(nodes.Get_Generic_Chain(ent)), *G.chain(nodes.Get_Port_Chain(ent))]:
            self.decl_uses(B, scope, d)
        self.declarations(B, scope, nodes.Get_Declaration_Chain(ent), "")
        self.declarations(B, scope, nodes.Get_Declaration_Chain(arch), "")
        self.concurrent(B, scope, nodes.Get_Concurrent_Statement_Chain(ent))
        self.concurrent(B, scope, nodes.Get_Concurrent_Statement_Chain(arch))

    # ------------------------------------------------------------ whole design

    def index_units(self) -> None:
        """Definitions (entities, packages) of every library but std and ieee, and the
        declarations of the packages."""
        from pyGHDL.libghdl import libraries

        lib = libraries.Get_Libraries_Chain()
        while lib:
            lname = G.name(lib)
            if lname not in ("std", "ieee"):
                for df in G.chain(nodes.Get_Design_File_Chain(lib)):
                    for unit in G.chain(nodes.Get_First_Design_Unit(df)):
                        try:
                            self.index_unit(nodes.Get_Library_Unit(unit))
                        except Exception as ex:
                            self.warn(f"design unit: {ex!r}")
            lib = nodes.Get_Chain(lib)

    def index_unit(self, lu: int) -> None:
        k = nodes.Get_Kind(lu)
        if k == K.Entity_Declaration:
            fid, line = self.at(lu)
            self.def_rows.append([self.name(lu), "entity", fid, line, line, lu])
        elif k == K.Architecture_Body:
            self.arch_ends.append((lu, self.at(lu)))
        elif k == K.Package_Declaration:
            fid, line = self.at(lu)
            pname = self.name(lu)
            self.def_rows.append([pname, "package", fid, line, line, lu])
            key = ("package", lu)
            bid = self.body_ids[key] = len(self.body_ids) + 1
            self.body_rows[bid] = [bid, pname, "package", pname]
            elaborated = G.package_elaborated(lu)
            for d in G.chain(nodes.Get_Declaration_Chain(lu)):
                try:
                    dk = nodes.Get_Kind(d)
                    if dk == K.Constant_Declaration:
                        if elaborated and G.readable(d):
                            self.constant_sym(None, self.top_inst, d, "", "localparam", body_id=bid)
                        else:
                            self.add_sym(None, 0, d, "localparam", self.name(d), body_id=bid,
                                         value=self.expr_text_of_decl(d))
                    elif dk in (K.Type_Declaration, K.Subtype_Declaration):
                        self.type_decl_syms(None, 0, d, "", body_id=bid)
                    elif dk in (K.Function_Declaration, K.Procedure_Declaration):
                        if self.implicit(d):
                            continue
                        kind = "function" if dk == K.Function_Declaration else "task"
                        self.add_sym(None, 0, d, kind, self.name(d), body_id=bid)
                except Exception as ex:
                    self.warn(f"package {pname}: {ex!r}")

    def flush(self) -> None:
        marks = {"sym": 13, "child": 9, "proc": 8, "flow": 9, "access": 8, "conn": 8,
                 "conn_sym": 8, "ref": 5, "ctx": 6, "ctrl": 7, "field": 6, "type": 6, "gen": 9}
        for table, n in marks.items():
            rows = self.rows[table]
            if rows:
                self.con.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * n)})", rows)
                rows.clear()

    def expand(self, top_name: str, top_def: str, top_bid: int) -> int:
        """Materialise the instance tree from the per-body child lists."""
        con = self.con
        children: dict[int, list] = {}
        for cid, bid, rel, name, def_name, cbody in con.execute(
                "SELECT id, body_id, rel, name, def_name, child_body FROM child ORDER BY id"):
            children.setdefault(bid, []).append((cid, rel, name, def_name, cbody))
        rows = [(1, None, top_name, top_name, top_def, top_bid, None, 0)]
        count = {top_bid: 1}
        canon = {top_bid: top_name}
        next_id = 1
        stack = [(1, top_name, top_bid, 0)]
        while stack:
            pid, ppath, bid, depth = stack.pop()
            for cid, rel, name, def_name, cbody in children.get(bid, ()):
                if next_id >= MAX_INSTANCES:
                    self.warn(f"instance tree truncated at {MAX_INSTANCES} instances")
                    stack.clear()
                    break
                next_id += 1
                path = ppath + "." + rel
                rows.append((next_id, pid, path, name, def_name, cbody, cid, depth + 1))
                if cbody is not None:
                    count[cbody] = count.get(cbody, 0) + 1
                    if cbody not in canon or (len(path), path) < (len(canon[cbody]), canon[cbody]):
                        canon[cbody] = path
                    stack.append((next_id, path, cbody, depth + 1))
            if len(rows) >= 100_000:
                con.executemany("INSERT INTO inst VALUES (?,?,?,?,?,?,?,?)", rows)
                rows.clear()
        con.executemany("INSERT INTO inst VALUES (?,?,?,?,?,?,?,?)", rows)
        con.executemany("UPDATE body SET n_inst=? WHERE id=?", [(n, b) for b, n in count.items()])
        con.executemany("UPDATE body SET canon_path=? WHERE id=?",
                        [(p, b) for b, p in canon.items()])
        return next_id

    def run(self) -> dict:
        self.index_units()
        self.flush()
        top = self.top_inst
        ent = top_bid = None
        if top:
            arch = G.source_scope(top)
            ent = G.get_entity(arch)
            top_bid, _ = self.body_of(top, ("top",))
            self.body_rows[top_bid][3] = self.name(ent)
            self.queue.append((top, top_bid))
        while self.queue:
            inst, bid = self.queue.pop()
            try:
                self.index_body(inst, bid)
            except Exception as ex:
                self.warn(f"body {self.body_rows[bid][1]}: {ex!r}\n{traceback.format_exc()}")
            self.resolve_refs()
            self.flush()
        ends = {G.get_entity(a): self.last_line(a) + 1 for a, _ in self.arch_ends}
        for row in self.def_rows:
            lu = row.pop()
            row[4] = ends.get(lu) or self.last_line(lu) + 1
        self.con.executemany(
            "INSERT INTO def(name, kind, file_id, line, end_line) VALUES (?,?,?,?,?)",
            self.def_rows)
        self.con.executemany("INSERT INTO body(id, def_name, kind, canon_path) VALUES (?,?,?,?)",
                             list(self.body_rows.values()))
        if not top:
            # nothing elaborated: the definitions are still worth having (def, outline)
            return {"tops": "", "instances": 0, "bodies": 0, "walk_fallbacks": 0,
                    "dead_branches": 0}
        n_inst = self.expand(self.name(ent), self.name(ent), top_bid)
        return {
            "tops": self.name(ent),
            "instances": n_inst,
            "bodies": sum(1 for r in self.body_rows.values() if r[2] != "package"),
            "walk_fallbacks": 0,
            "dead_branches": self.n_dead,
        }

    def resolve_refs(self) -> None:
        done = set()
        for B, scope, decl, location, role in self.pending_refs:
            sid = self.lookup(B, scope, decl)
            if sid is None:
                continue
            fid, line, col = self.loc(location)
            if fid is not None and (sid, fid, line, col) not in done:
                done.add((sid, fid, line, col))
                self.rows["ref"].append((sid, fid, line, col, role))
        self.pending_refs.clear()


# ---------------------------------------------------------------------- build


def read_args(args: list[str], base: str = "") -> list[str]:
    """Arguments with every `-f FILE` replaced by the words of that file."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-f" and i + 1 < len(args):
            path = os.path.join(base, args[i + 1])
            try:
                with open(path, encoding="utf-8") as fh:
                    words: list[str] = []
                    for line in fh:
                        words += shlex.split(os.path.expandvars(line), comments=True)
            except OSError as ex:
                raise BuildError(f"cannot read {path}: {ex.strerror}") from ex
            rel = os.path.dirname(path)
            out += read_args([w if w.startswith("-") or os.path.isabs(w) else os.path.join(rel, w)
                              for w in words], "")
            i += 2
            continue
        out.append(a)
        i += 1
    return out


def command_files(args: list[str]) -> list[list]:
    out = []
    for i, a in enumerate(args):
        if a == "-f" and i + 1 < len(args):
            try:
                st = os.stat(args[i + 1])
                out.append([args[i + 1], st.st_mtime, st.st_size])
            except OSError:
                out.append([args[i + 1], 0, 0])
    return out


USAGE = """usage: vhdl-scope build [--db FILE] --top ENTITY [--arch NAME] [options] FILE.vhd ...
       --work=LIB       library of the files that follow (default work)
       -gNAME=VALUE     override a generic of the top entity
       -f FILE          read more arguments (files, --work=) from FILE
       --std=08, -P DIR, --ieee=..., -frelaxed ...: passed to GHDL (default --std=08)"""


def build(args: list[str], db_path: str, *, quiet: bool = False) -> dict:
    """Analyse and elaborate with GHDL and write the index.

    GHDL runs in a process of its own: libghdl keeps the design in global state, so one
    process can elaborate once, and an internal error of GHDL ends the process it is in."""
    import sqlite3
    import subprocess

    proc = subprocess.run([sys.executable, "-m", "vhdl_scope.index", db_path, *args],
                          capture_output=True, text=True)
    err = proc.stderr.strip()
    if proc.returncode == 2:
        raise BuildError(err or "build failed")
    if proc.returncode != 0:
        tail = "\n".join(err.splitlines()[-4:])
        raise BuildError(f"GHDL stopped while the design was being indexed "
                         f"(exit status {proc.returncode}):\n{tail}")
    if err and not quiet:
        print(err, file=sys.stderr)
    con = sqlite3.connect(db_path)
    try:
        return dict(con.execute("SELECT key, value FROM meta"))
    finally:
        con.close()


def build_here(args: list[str], db_path: str) -> dict:
    """The build itself, in this process (once per process)."""
    t0 = time.time()
    words = read_args(args)
    top = arch = None
    options: list[str] = []
    overrides: list[tuple[str, str]] = []
    plan: list[tuple[str, str]] = []  # ('work', name) / ('file', path)
    i = 0
    while i < len(words):
        w = words[i]
        if w in ("--top", "--arch") and i + 1 < len(words):
            if w == "--top":
                top = words[i + 1]
            else:
                arch = words[i + 1]
            i += 2
            continue
        if w.startswith("--top="):
            top = w[6:]
        elif w.startswith("--work="):
            plan.append(("work", w[7:]))
        elif w.startswith("-g") and "=" in w:
            k, v = w[2:].split("=", 1)
            overrides.append((k, v))
        elif w.startswith("-"):
            options.append(w)
        else:
            plan.append(("file", w))
        i += 1
    if top is None:
        raise BuildError("no top entity: give --top ENTITY\n" + USAGE)
    if not any(k == "file" for k, _ in plan):
        raise BuildError("no source files\n" + USAGE)
    if not any(o.startswith("--std=") for o in options):
        options.insert(0, "--std=08")
    try:
        G.init(options)
    except G.GhdlError as ex:
        raise BuildError(str(ex)) from ex
    problems: list[str] = []
    for kind, v in plan:
        if kind == "work":
            G.set_work(v)
        elif not os.path.exists(v):
            problems.append(f"error: no such file: {v}")
        else:
            try:
                G.load_file(v)
            except G.GhdlError as ex:
                problems.append(f"error: {ex}")
    diags = G.messages()
    top_inst = 0
    if not G.n_errors():
        try:
            top_inst = G.elaborate(top, arch, overrides)
        except G.GhdlError as ex:
            raise BuildError(str(ex)) from ex
        diags += G.messages()
    t1 = time.time()
    con = db.create(db_path)
    ix = Indexer(con, top_inst)
    stats = ix.run()
    ix.flush()
    n_err = n_warn = 0
    rows = []
    missing: list[str] = []
    for sev, text, sfe, line, col in diags + G.messages():
        if sev == "note":
            continue
        n_err += sev == "error"
        n_warn += sev == "warning"
        m = re.search(r'unit "(\w+)" not found in library "(\w+)"', text)
        if m and f"{m[2]}.{m[1]}" not in missing:
            missing.append(f"{m[2]}.{m[1]}")
        rows.append((sev, "ghdl", clean(text, 300), ix.file_id(sfe) if sfe else None,
                     line or None, col))
    con.executemany("INSERT INTO diag VALUES (?,?,?,?,?,?)", rows)
    stats.update(
        inputs=json.dumps(command_files(args)),
        load_problems="\n".join(problems),
        missing_units=" ".join(missing),
        schema=db.SCHEMA_VERSION,
        version=__version__,
        ghdl=G.version(),
        args=" ".join(shlex.quote(a) for a in args),
        cwd=os.getcwd(),
        built=time.strftime("%Y-%m-%d %H:%M:%S"),
        errors=n_err,
        warnings=n_warn,
        elab_seconds=f"{t1 - t0:.2f}",
        index_seconds=f"{time.time() - t1:.2f}",
        index_warnings="\n".join(ix.warnings),
    )
    con.executemany("INSERT INTO meta VALUES (?,?)", [(k, str(v)) for k, v in stats.items()])
    db.finish(con, db_path)
    for w in ix.warnings[:5]:
        print(f"vhdl-scope: warning: {w.splitlines()[0]}", file=sys.stderr)
    return stats


if __name__ == "__main__":
    try:
        build_here(sys.argv[2:], sys.argv[1])
    except BuildError as ex:
        print(ex, file=sys.stderr)
        sys.exit(2)
