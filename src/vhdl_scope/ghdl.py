"""GHDL through libghdl: analysis (pyGHDL's binding) and elaboration (bound here).

pyGHDL.libghdl binds the analysed syntax tree. The elaborator (Elab.Vhdl_*) is linked
into the same shared library and has no C interface; this module calls its Ada symbols
with ctypes. An instance of the elaborated design is an opaque pointer, and everything in
it is looked up with the syntax node it elaborates: Get_Sub_Instance (instance, statement),
Get_Value (instance, declaration).

These symbols are internal to GHDL. What is read without an accessor function (two
discriminants and the element list of a record type) is checked by `self_test`.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import (
    POINTER,
    Structure,
    c_bool,
    c_char_p,
    c_int32,
    c_int64,
    c_ubyte,
    c_uint32,
    c_void_p,
    cast,
)

import pyGHDL.libghdl as lg
import pyGHDL.libghdl.utils as pyutils
from pyGHDL.libghdl import errorout_memory, files_map, libraries, name_table
from pyGHDL.libghdl.vhdl import flists, nodes, nodes_meta, sem_lib

L = lg.libghdl
K = nodes.Iir_Kind
Null = nodes.Null_Iir

__all__ = ["K", "L", "Null", "flists", "nodes", "nodes_meta", "pyutils"]


class GhdlError(Exception):
    pass


class Valtyp(Structure):
    """Elab.Vhdl_Values.Valtyp"""

    _fields_ = [("typ", c_void_p), ("val", c_void_p)]


class Memtyp(Structure):
    """Elab.Vhdl_Objtypes.Memtyp"""

    _fields_ = [("typ", c_void_p), ("mem", c_void_p)]


class Bound(Structure):
    """Elab.Vhdl_Objtypes.Bound_Type. dir: 0 = to, 1 = downto."""

    _fields_ = [("dir", c_ubyte), ("left", c_int32), ("right", c_int32), ("len", c_uint32)]


class _Bounds(Structure):
    _fields_ = [("first", c_int32), ("last", c_int32)]


def _ada(sym, restype, *argtypes):
    f = getattr(L, sym)
    f.restype = restype
    f.argtypes = list(argtypes)
    return f


Node = c_int32
Inst = c_void_p

configure = _ada("vhdl__configuration__configure", Node, c_int32, c_int32, c_int32)
_add_verification_units = _ada("vhdl__configuration__add_verification_units", None)
_apply_generic_override = _ada("vhdl__configuration__apply_generic_override", None, Node)
_instance_location = _ada("files_map__location_instance_to_location", c_int32, c_int32)
_check_top = _ada("vhdl__configuration__check_entity_declaration_top", None, Node, c_bool)
_entity_from_configuration = _ada("vhdl__utils__get_entity_from_configuration", Node, Node)
_elab_top_unit = _ada("elab__vhdl_insts__elab_top_unit", Inst, Node)

sub_instance = _ada("elab__vhdl_context__get_sub_instance", Inst, Inst, Node)
component_instance = _ada("elab__vhdl_context__get_component_instance", Inst, Inst)
generate_sub_instance = _ada("elab__vhdl_context__get_generate_sub_instance", Inst, Inst, c_int32)
source_scope = _ada("elab__vhdl_context__get_source_scope", Node, Inst)
get_value = _ada("elab__vhdl_context__get_value", Valtyp, Inst, Node)
_is_elaborated = _ada("elab__vhdl_context__is_elaborated", c_bool, Inst, Node)
_read_discrete = _ada("elab__vhdl_values__read_discrete", c_int64, Valtyp)
_read_discrete_mem = _ada("elab__vhdl_objtypes__read_discrete", c_int64, c_void_p, c_void_p)
_get_subtype_object = _ada("elab__vhdl_context__get_subtype_object", c_void_p, Inst, Node)
# the function of the two overloads (the procedure comes first in the package)
_synth_subtype = _ada("elab__vhdl_types__synth_subtype_indication__2", c_void_p, Inst, Node)
_get_memtyp = _ada("elab__vhdl_values__get_memtyp", Memtyp, Valtyp)
type_width = _ada("elab__vhdl_objtypes__get_type_width", c_uint32, c_void_p)
array_bound = _ada("elab__vhdl_objtypes__get_array_bound", Bound, c_void_p)
array_element = _ada("elab__vhdl_objtypes__get_array_element", c_void_p, c_void_p)
_synth_expression = _ada("synth__vhdl_expr__synth_expression", Valtyp, Inst, Node)

get_entity = _ada("vhdl__utils__get_entity", Node, Node)
base_type = _ada("vhdl__utils__get_base_type", Node, Node)
end_location = _ada("vhdl__elocations__get_end_location", c_int32, Node)

# Elab.Vhdl_Objtypes.Type_Kind
(T_BIT, T_LOGIC, T_DISCRETE, T_FLOAT, T_SLICE, T_VECTOR, T_UNB_VECTOR, T_ARRAY, T_ARRAY_UNB,
 T_UNB_ARRAY, T_UNB_RECORD, T_RECORD, T_ACCESS, T_FILE, T_PROTECTED) = range(15)
ARRAYS = (T_VECTOR, T_ARRAY)
LOGIC = "UX01ZWLH-"


def type_kind(typ: int) -> int:
    return cast(typ, POINTER(c_ubyte))[0]


def record_elements(typ: int) -> list[int]:
    """Types of the elements of a record type, in declaration order.

    Type_Type has no accessor for them: Rec (a pointer to {Len, E (1 .. Len)}, E an array
    of {Net_Off, Mem_Off, Typ}) follows Rec_Base in the variant part, at byte 32."""
    rec = cast(typ + 32, POINTER(c_void_p))[0]
    if not rec:
        return []
    n = cast(rec, POINTER(c_int32))[0]
    return [cast(rec + 8 + 24 * i + 16, POINTER(c_void_p))[0] for i in range(n)]


def generate_count(gen_inst: int) -> int:
    """Iterations of a for-generate: the discriminant Max_Objs of its instance."""
    return cast(gen_inst, POINTER(c_uint32))[0]


# ---------------------------------------------------------------- names, places


def ident(name_id: int) -> str:
    return name_table.Get_Name_Ptr(name_id) if name_id else ""


def name(n: int) -> str:
    return ident(nodes.Get_Identifier(n))


def label(n: int) -> str:
    return ident(nodes.Get_Label(n))


def chain(first: int):
    n = first
    while n:
        yield n
        n = nodes.Get_Chain(n)


class Sources:
    """Source files as GHDL holds them: path, text, and the position of a location."""

    def __init__(self):
        self.paths: dict[int, str] = {}
        self.texts: dict[int, str] = {}
        self.ok: dict[int, bool] = {}

    def regular(self, sfe: int) -> bool:
        """A file on disk. GHDL also has file entries for the text of std.standard and
        for instantiated packages, which have no lines to ask for."""
        ok = self.ok.get(sfe)
        if ok is None:
            ok = self.ok[sfe] = os.path.isfile(self.path(sfe))
        return ok

    def path(self, sfe: int) -> str:
        p = self.paths.get(sfe)
        if p is None:
            d = ident(files_map.Get_Directory_Name(sfe))
            name = ident(files_map.Get_File_Name(sfe))
            p = self.paths[sfe] = os.path.normpath(os.path.join(d, name))
        return p

    def text(self, sfe: int) -> str:
        t = self.texts.get(sfe)
        if t is None:
            n = files_map.Get_File_Length(sfe)
            raw = ctypes.string_at(files_map.Get_File_Buffer_voidp(sfe), n)
            t = self.texts[sfe] = raw.decode("latin-1")
        return t

    def loc(self, location: int) -> tuple[int, int, int, int] | None:
        """(file entry, line, column, offset in the file), None for no location."""
        for _ in range(8):
            if not location:
                return None
            # inside an instantiated package the text is a copy without lines of its own
            # (under the name of the file it was copied from): where it was instantiated
            outer = _instance_location(location)
            if not outer:
                break
            location = outer
        sfe = files_map.Location_To_File(location)
        if not sfe or not self.regular(sfe):
            return None
        line = files_map.Location_File_To_Line(location, sfe)
        col = files_map.Location_File_Line_To_Offset(location, sfe, line) + 1
        return sfe, line, col, files_map.Location_File_To_Pos(location, sfe)

    def line_of(self, location: int) -> int | None:
        p = self.loc(location)
        return p[1] if p else None


# ---------------------------------------------------------------- the design


def messages() -> list[tuple[str, str, int, int, int]]:
    """(severity, text, file entry, line, column) of what GHDL reported since the last
    call. Group 0 is a whole message, 1 the first part of one, 2 / 3 its continuation."""
    out = []
    n = errorout_memory.Get_Nbr_Messages()
    for i in range(1, n + 1):
        r = errorout_memory.Get_Error_Record(i)
        text = errorout_memory.Get_Error_Message(i)
        if r.group in (2, 3) and out:
            sev, first, *rest = out[-1]
            out[-1] = (sev, first + " " + text, *rest)
            continue
        # Errorout.Msgid: notes, then warnings, then Msgid_Error, Msgid_Fatal last
        sev = "error" if r.id >= _MSGID_ERROR else ("note" if r.id == _MSGID_NOTE else "warning")
        out.append((sev, text, r.file, r.line, r.offset + 1))
    errorout_memory.Clear_Errors()
    return out


_MSGID_ERROR = _MSGID_NOTE = 0  # set by init


def version() -> str:
    import pyGHDL

    return getattr(pyGHDL, "__version__", "?")


def n_errors() -> int:
    return c_int32.in_dll(L, "errorout__nbr_errors").value


def _flag(sym: str, value: bool) -> None:
    c_bool.in_dll(L, sym).value = value


def add_generic_override(key: str, value: str) -> None:
    """Vhdl.Configuration.Add_Generic_Override (Name, Value : String): an unconstrained
    array is passed as a pointer to the data and a pointer to the bounds."""
    f = L.vhdl__configuration__add_generic_override
    f.restype = None
    f.argtypes = [c_char_p, POINTER(_Bounds), c_char_p, POINTER(_Bounds)]
    k, v = key.encode(), value.encode()
    f(k, _Bounds(1, len(k)), v, _Bounds(1, len(v)))


_create_iir = _ada("vhdl__nodes__create_iir", Node, ctypes.c_int)
_location_copy = _ada("vhdl__nodes__location_copy", None, Node, Node)


def override_generics(entity: int, overrides: list[tuple[str, str]]) -> None:
    """-gNAME=VALUE for the top. GHDL takes integers, enumerations and strings; a real is
    done here the way GHDL does the others: a literal becomes the default value."""
    generics = {name(g).lower(): g for g in chain(nodes.Get_Generic_Chain(entity))}
    for key, value in overrides:
        g = generics.get(key.lower())
        t = base_type(nodes.Get_Type(g)) if g else Null
        if t and nodes.Get_Kind(t) == K.Floating_Type_Definition:
            try:
                number = float(value)
            except ValueError:
                raise GhdlError(f"-g{key}={value}: {key} is a real, and '{value}' is "
                                "not a number") from None
            lit = _create_iir(K.Floating_Point_Literal)
            _location_copy(lit, g)
            nodes.Set_Fp_Value(lit, number)
            nodes.Set_Type(lit, nodes.Get_Type(g))
            nodes.Set_Expr_Staticness(lit, nodes.Iir_Staticness.Locally)
            nodes.Set_Default_Value(g, lit)
        else:
            add_generic_override(key, value)


def init(options: list[str]) -> None:
    """Options (--std=08, -P..., --ieee=..., -frelaxed) and what ghdl's synthesis sets
    before it loads files; then the std library."""
    global _MSGID_ERROR, _MSGID_NOTE
    from pyGHDL.libghdl import errorout

    _MSGID_ERROR = int(errorout.Msgid.Msgid_Error)
    _MSGID_NOTE = int(errorout.Msgid.Msgid_Note)
    for o in options:
        if not lg.set_option(o):
            raise GhdlError(f"GHDL does not know the option {o}")
    _flag("flags__flag_elaborate", True)
    _flag("flags__flag_elaborate_with_outdated", True)
    _flag("vhdl__canon__canon_flag_concurrent_stmts", False)
    _flag("vhdl__canon__canon_flag_add_suspend_state", False)
    _flag("vhdl__scanner__flag_comment_keyword", True)
    _flag("vhdl__scanner__flag_pragma_comment", True)
    if lg.analyze_init_status() != 0:
        raise GhdlError("GHDL cannot load its standard libraries (is GHDL_PREFIX right?)")
    libraries.Load_Work_Library(True)


def set_work(library: str) -> None:
    ident_ = name_table.Get_Identifier(library.lower())
    c_int32.in_dll(L, "libraries__work_library_name").value = ident_
    libraries.Load_Work_Library(True)


def work_library() -> int:
    return c_int32.in_dll(L, "libraries__work_library_name").value


USER_FILES: set[int] = set()  # file entries of the design's own sources


def load_file(path: str) -> list[int]:
    """Parse a file and put its design units into the work library. Returns the units
    (not analysed yet: configuring the top analyses what it needs)."""
    sfe = files_map.Read_Source_File(name_table.Null_Identifier, name_table.Get_Identifier(path))
    if not sfe:
        raise GhdlError(f"cannot read {path}")
    USER_FILES.add(sfe)
    design_file = sem_lib.Load_File(sfe)
    units = []
    if design_file:
        unit = nodes.Get_First_Design_Unit(design_file)
        while unit:
            nxt = nodes.Get_Chain(unit)
            nodes.Set_Chain(unit, Null)
            libraries.Add_Design_Unit_Into_Library(unit, False)
            units.append(unit)
            unit = nxt
    return units


ELABORATED_UNITS: set[int] = set()
_PACKAGE_ELABORATED: dict[int, bool] = {}
_TOP: list[int] = []
_get_package_object = _ada("elab__vhdl_context__get_package_object", c_void_p, Inst, Node)


def package_elaborated(pkg: int) -> bool:
    """Whether a package (not a generic one) has an instance to read values from: it is in
    the configuration, so GHDL has annotated it, and elaboration has not dropped its
    instance, as it does for a package that nothing in the design uses."""
    got = _PACKAGE_ELABORATED.get(pkg)
    if got is None:
        unit = nodes.Get_Parent(pkg)
        got = _PACKAGE_ELABORATED[pkg] = bool(
            _TOP and unit in ELABORATED_UNITS and nodes.Get_Kind(unit) == K.Design_Unit
            and not nodes.Get_Package_Header(pkg) and _get_package_object(_TOP[0], pkg))
    return got


def elaborate(top: str, arch: str | None = None,
              overrides: list[tuple[str, str]] | None = None) -> int:
    """Configure and elaborate; the instance of the top architecture, 0 on errors."""
    arch_id = name_table.Get_Identifier(arch.lower()) if arch else name_table.Null_Identifier
    config = configure(work_library(), name_table.Get_Identifier(top.lower()), arch_id)
    if not config or n_errors():
        return 0
    _add_verification_units()
    entity = _entity_from_configuration(config)
    override_generics(entity, overrides or [])
    _apply_generic_override(entity)
    # what GHDL's own front ends do before elaboration: a top whose generics have no value
    # (or whose ports no bounds) is an error message here and an internal error later
    _check_top(entity, False)
    if n_errors():
        return 0
    top_inst = _elab_top_unit(nodes.Get_Library_Unit(config)) or 0
    # the evaluator allocates the frame of a function call in Instance_Pool, which
    # elaboration leaves unset when it is done: give it the pool synthesis would
    pool = ctypes.c_void_p.in_dll(L, "elab__vhdl_objtypes__instance_pool")
    if not pool.value:
        pool.value = ctypes.addressof(ctypes.c_char.in_dll(L, "elab__vhdl_objtypes__process_pool"))
    # the design units of the configuration: the packages among them have an instance
    # (the Elab_Flag that marks them is cleared again when elaboration ends)
    last = _ada("vhdl__configuration__design_units__last", c_int32)()
    # the table instance starts with the pointer to its elements
    table = ctypes.POINTER(c_int32).in_dll(L, "vhdl__configuration__design_units__t")
    ELABORATED_UNITS.update(table[i] for i in range(last))
    if top_inst:
        _TOP.append(top_inst)
    return top_inst


# ---------------------------------------------------------------- values


def discrete(vt: Valtyp) -> int | None:
    if not vt.typ or not vt.val or type_kind(vt.typ) > T_DISCRETE:
        return None
    return _read_discrete(vt)


def enum_literal(type_node: int, pos: int) -> int:
    """The literal at position pos of an enumeration type; Null for another type."""
    bt = base_type(type_node)
    if not bt or nodes.Get_Kind(bt) != K.Enumeration_Type_Definition:
        return Null
    lits = nodes.Get_Enumeration_Literal_List(bt)
    if not 0 <= pos < flists.Length(lits):
        return Null
    return flists.Get_Nth_Element(lits, pos)


def value_text(inst: int, decl: int, namer=name) -> str | None:
    """The elaborated value of a constant or generic as VHDL would write it; None for
    what is not read here (records, arrays of anything but bits and characters)."""
    vt = get_value(inst, decl)
    if not vt.typ or not vt.val:
        return None
    kind = type_kind(vt.typ)
    tnode = nodes.Get_Type(decl)
    if kind <= T_DISCRETE:
        v = _read_discrete(vt)
        lit = enum_literal(tnode, v)
        return namer(lit) if lit else str(v)
    if kind == T_FLOAT:
        # through the memory of the value: Read_Fp64 takes only one of the value kinds
        mt = _get_memtyp(vt)
        return repr(ctypes.c_double.from_address(mt.mem).value) if mt.mem else None
    if kind in ARRAYS:
        mt = _get_memtyp(vt)
        el = array_element(vt.typ)
        n = array_bound(vt.typ).len
        ek = type_kind(el)
        if not mt.mem or ek > T_DISCRETE or n > 4096:
            return None
        raw = ctypes.string_at(mt.mem, n)
        if ek == T_DISCRETE:
            # one byte an element: a string when the element type is character
            if type_width(el) != 8 or not _is_character(tnode):
                return None
            return '"' + raw.decode("latin-1") + '"'
        if ek == T_LOGIC:
            bits = "".join(LOGIC[b] if b < 9 else "?" for b in raw)
        else:
            bits = "".join("1" if b else "0" for b in raw)
        if n % 4 == 0 and n and set(bits) <= {"0", "1"}:
            return f'x"{int(bits, 2):0{n // 4}x}"'
        return f'"{bits}"'
    return None


def _is_character(tnode: int) -> bool:
    bt = base_type(tnode) if tnode else Null
    if not bt or not nodes_meta.Has_Element_Subtype(nodes.Get_Kind(bt)):
        return False
    el = nodes.Get_Element_Subtype(bt)
    eb = base_type(el) if el else Null
    if not eb or not nodes_meta.Has_Type_Declarator(nodes.Get_Kind(eb)):
        return False
    d = nodes.Get_Type_Declarator(eb)
    return bool(d) and name(d) == "character"


_ELABORATED_IN = None


def readable(decl: int) -> bool:
    """Whether Get_Value can be asked for decl from an instance of the design: it is
    declared in a region that elaboration makes an instance of. A constant of a process or
    a subprogram lives in a frame that exists only while that runs, and asking for it
    is an internal error in GHDL."""
    global _ELABORATED_IN
    if _ELABORATED_IN is None:
        _ELABORATED_IN = (K.Architecture_Body, K.Entity_Declaration, K.Block_Statement,
                          K.Generate_Statement_Body, K.For_Generate_Statement,
                          K.Package_Declaration, K.Package_Body)
    if not nodes_meta.Has_Parent(nodes.Get_Kind(decl)):
        return False
    p = nodes.Get_Parent(decl)
    if not p:
        return False
    pk = nodes.Get_Kind(p)
    if pk not in _ELABORATED_IN:
        return False
    if pk in (K.Package_Declaration, K.Package_Body):
        pkg = nodes.Get_Package(p) if pk == K.Package_Body else p
        if not pkg or nodes.Get_Kind(pkg) != K.Package_Declaration:
            return False
        if nodes.Get_Package_Header(pkg):  # a generic package: only its instances have values
            return False
        unit = nodes.Get_Parent(pkg)
        if not unit or nodes.Get_Kind(unit) != K.Design_Unit:
            return False  # a package nested in something else
        return package_elaborated(pkg)
    return True


def _declared(tnode: int) -> int:
    d = nodes.Get_Type_Declarator(tnode) if nodes_meta.Has_Type_Declarator(
        nodes.Get_Kind(tnode)) else Null
    return d


def _known_type(tnode: int) -> bool:
    """A named type or subtype whose elaborated form an instance holds."""
    d = _declared(tnode) if tnode else Null
    if not d:
        return False
    if readable(d):
        return True
    # std.standard is elaborated without being marked as the other packages are
    p = nodes.Get_Parent(d) if nodes_meta.Has_Parent(nodes.Get_Kind(d)) else Null
    return bool(p) and nodes.Get_Kind(p) == K.Package_Declaration and name(p) == "standard"


def declared_type(inst: int, decl: int) -> int:
    """The elaborated type of an object that elaboration itself skipped (a variable of a
    process): its subtype indication elaborated in the instance around it. 0 when that
    cannot be done safely: a type local to the process, bounds that are not constant."""
    t = nodes.Get_Type(decl)
    if not t:
        return 0
    if _declared(t):
        return (_get_subtype_object(inst, t) or 0) if _known_type(t) else 0
    k = nodes.Get_Kind(t)
    # an anonymous subtype: `std_logic_vector(W - 1 downto 0)`, `integer range 0 to N`
    if k == K.Array_Subtype_Definition:
        parent = nodes.Get_Parent_Type(t)
        el = nodes.Get_Element_Subtype(t)
        if not _known_type(parent) or not _known_type(el):
            return 0
        ranges = nodes.Get_Index_Constraint_List(t)
        if not ranges or flists.Length(ranges) != 1:
            return 0
        rng = flists.Get_Nth_Element(ranges, 0)
        if nodes.Get_Kind(rng) in (K.Integer_Subtype_Definition,
                                   K.Enumeration_Subtype_Definition):
            # analysis makes a subtype of the index out of `(7 downto 0)`
            if _declared(rng):
                rng = Null if not _known_type(rng) else rng
            else:
                rng = nodes.Get_Range_Constraint(rng)
                if rng and nodes.Get_Kind(rng) != K.Range_Expression:
                    rng = Null
        elif nodes.Get_Kind(rng) != K.Range_Expression:
            rng = Null
        if not rng or (nodes.Get_Kind(rng) == K.Range_Expression and not _safe(rng)):
            return 0
    elif k in (K.Integer_Subtype_Definition, K.Enumeration_Subtype_Definition):
        rng = nodes.Get_Range_Constraint(t)
        if not _known_type(base_type(t)) or not rng \
                or nodes.Get_Kind(rng) != K.Range_Expression or not _safe(rng):
            return 0
    else:
        return 0
    return _synth_subtype(inst, t) or 0


def _safe(expr: int, depth: int = 0) -> bool:
    """Whether GHDL's evaluator can be given the expression: every object it names can
    be read from an instance."""
    if not expr:
        return True
    if depth > 30:
        return False
    k = nodes.Get_Kind(expr)
    if k in (K.Simple_Name, K.Selected_Name, K.Character_Literal, K.Operator_Symbol):
        ent = nodes.Get_Named_Entity(expr)
        if not ent:
            return False
        ek = nodes.Get_Kind(ent)
        if ek in (K.Constant_Declaration, K.Interface_Constant_Declaration, K.Iterator_Declaration):
            return readable(ent)
        return ek in (K.Enumeration_Literal, K.Function_Declaration, K.Type_Declaration,
                      K.Subtype_Declaration, K.Unit_Declaration)
    if k in (K.Integer_Literal, K.Floating_Point_Literal, K.String_Literal8, K.Physical_Int_Literal,
             K.Enumeration_Literal, K.Null_Literal):
        return True
    for f in pyutils.fields_iter(expr):
        ft = nodes_meta.get_field_type(f)
        if ft == nodes_meta.types.Iir:
            attr = nodes_meta.get_field_attribute(f)
            if attr == nodes_meta.Attr.ANone:
                if not _safe(nodes_meta.Get_Iir(expr, f), depth + 1):
                    return False
            elif attr == nodes_meta.Attr.Chain:
                for c in chain(nodes_meta.Get_Iir(expr, f)):
                    if not _safe(c, depth + 1):
                        return False
        elif ft == nodes_meta.types.Iir_Flist:
            return False
    return True


def static_int(inst: int, expr: int) -> int | None:
    """Value of an integer or enumeration expression that elaboration can decide."""
    if not expr:
        return None
    k = nodes.Get_Kind(expr)
    if k == K.Integer_Literal:
        return nodes.Get_Value(expr)
    if k in (K.Simple_Name, K.Selected_Name, K.Character_Literal):
        ent = nodes.Get_Named_Entity(expr)
        if not ent:
            return None
        ek = nodes.Get_Kind(ent)
        if ek == K.Enumeration_Literal:
            return nodes.Get_Enum_Pos(ent)
        if ek in (K.Constant_Declaration, K.Interface_Constant_Declaration, K.Iterator_Declaration):
            return discrete(get_value(inst, ent)) if readable(ent) else None
        return None
    if k == K.Enumeration_Literal:
        return nodes.Get_Enum_Pos(expr)
    if k == K.Parenthesis_Expression:
        return static_int(inst, nodes.Get_Expression(expr))
    try:
        if nodes.Get_Expr_Staticness(expr) < nodes.Iir_Staticness.Globally:
            return None
    except Exception:
        return None
    if k in _ARITH:
        # do the usual operators here; anything else goes to GHDL's evaluator
        a = static_int(inst, nodes.Get_Left(expr))
        b = static_int(inst, nodes.Get_Right(expr))
        if a is not None and b is not None:
            try:
                return _ARITH[k](a, b)
            except (ZeroDivisionError, OverflowError, ValueError):
                return None
    if (k == K.Function_Call or k in _ARITH or k in _UNARY) and _safe(expr):
        return discrete(_synth_expression(inst, expr))
    return None


def _trunc_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


_ARITH = {
    K.Addition_Operator: lambda a, b: a + b,
    K.Substraction_Operator: lambda a, b: a - b,
    K.Multiplication_Operator: lambda a, b: a * b,
    K.Division_Operator: _trunc_div,
    K.Modulus_Operator: lambda a, b: a % b,
    K.Remainder_Operator: lambda a, b: a - b * _trunc_div(a, b),
    K.Exponentiation_Operator: lambda a, b: a**b if 0 <= b < 64 else None,
}
_UNARY = (K.Negation_Operator, K.Identity_Operator, K.Absolute_Operator)
