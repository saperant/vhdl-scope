"""Spike: GHDL's elaborated instance tree, read from Python through libghdl.

The question: can a Python process get, from an unmodified libghdl.so, what
slang-scope gets from pyslang: the instance hierarchy with the value of every
generic, the generate branches that are on and off, and how each component
instance was bound, all tied to the syntax nodes of the analysed design?

pyGHDL.libghdl binds the analysis half (the AST). The elaborator is linked into
the same library but has no binding; this file calls its Ada symbols directly.

    python spike/elab_ctypes.py TOP [GENERIC=VALUE ...] -- FILE.vhd ...
"""

from __future__ import annotations

import sys
from ctypes import POINTER, Structure, c_bool, c_char_p, c_int32, c_int64, c_ubyte, c_uint32, c_void_p, cast

import pyGHDL.libghdl as lg
from pyGHDL.libghdl import errorout_memory, files_map, libraries, name_table
from pyGHDL.libghdl.vhdl import nodes, sem_lib

L = lg.libghdl
K = nodes.Iir_Kind


class Valtyp(Structure):
    """Elab.Vhdl_Values.Valtyp: a value and its (elaborated) type."""

    _fields_ = [("typ", c_void_p), ("val", c_void_p)]


def ada(name, restype, *argtypes):
    f = getattr(L, name)
    f.restype = restype
    f.argtypes = list(argtypes)
    return f


Node = c_int32
Inst = c_void_p

configure = ada("vhdl__configuration__configure", Node, c_int32, c_int32, c_int32)
add_verification_units = ada("vhdl__configuration__add_verification_units", None)
elab_top_unit = ada("elab__vhdl_insts__elab_top_unit", Inst, Node)
get_sub_instance = ada("elab__vhdl_context__get_sub_instance", Inst, Inst, Node)
get_component_instance = ada("elab__vhdl_context__get_component_instance", Inst, Inst)
get_generate_sub_instance = ada("elab__vhdl_context__get_generate_sub_instance", Inst, Inst, c_int32)
get_source_scope = ada("elab__vhdl_context__get_source_scope", Node, Inst)
get_value = ada("elab__vhdl_context__get_value", Valtyp, Inst, Node)
read_discrete = ada("elab__vhdl_values__read_discrete", c_int64, Valtyp)
get_type_width = ada("elab__vhdl_objtypes__get_type_width", c_uint32, c_void_p)
get_entity = ada("vhdl__utils__get_entity", Node, Node)
get_base_type = ada("vhdl__utils__get_base_type", Node, Node)


class Bounds(Structure):
    _fields_ = [("first", c_int32), ("last", c_int32)]


def add_generic_override(key: str, value: str) -> None:
    """Vhdl.Configuration.Add_Generic_Override (Name, Value : String): an Ada
    unconstrained array is passed as a data pointer and a bounds pointer."""
    f = L.vhdl__configuration__add_generic_override
    f.restype = None
    f.argtypes = [c_char_p, POINTER(Bounds), c_char_p, POINTER(Bounds)]
    k, v = key.encode(), value.encode()
    f(k, Bounds(1, len(k)), v, Bounds(1, len(v)))


def name(n: int) -> str:
    return name_table.Get_Name_Ptr(nodes.Get_Identifier(n))


def label(n: int) -> str:
    lab = nodes.Get_Label(n)
    return name_table.Get_Name_Ptr(lab) if lab else "<anon>"


def where(n: int) -> str:
    loc = nodes.Get_Location(n)
    f = files_map.Location_To_File(loc)
    return f"{name_table.Get_Name_Ptr(files_map.Get_File_Name(f))}:{files_map.Location_File_To_Line(loc, f)}"


def chain(first: int):
    n = first
    while n:
        yield n
        n = nodes.Get_Chain(n)


def check_errors(what: str) -> None:
    n = errorout_memory.Get_Nbr_Messages()
    for i in range(1, n + 1):
        print(f"  ghdl: {errorout_memory.Get_Error_Message(i)}", file=sys.stderr)
    errorout_memory.Clear_Errors()
    if n and c_int32.in_dll(L, "errorout__nbr_errors").value:
        sys.exit(f"errors during {what}")


# -- values ---------------------------------------------------------------

# Elab.Vhdl_Objtypes.Type_Kind, the discriminant in the first byte of a type.
TYPE_KINDS = ["bit", "logic", "discrete", "float"]


def value_text(inst, decl: int) -> str:
    vt = get_value(inst, decl)
    if not vt.typ or not vt.val:
        return "?"
    kind = cast(vt.typ, POINTER(c_ubyte))[0]
    if kind > 2:
        return f"<type kind {kind}>"
    v = read_discrete(vt)
    base = get_base_type(nodes.Get_Type(decl))
    if nodes.Get_Kind(base) == K.Enumeration_Type_Definition:
        from pyGHDL.libghdl.vhdl import flists

        lits = nodes.Get_Enumeration_Literal_List(base)
        return name(flists.Get_Nth_Element(lits, v))
    return str(v)


def generics_text(inst, generic_chain: int) -> str:
    parts = []
    for g in chain(generic_chain):
        if nodes.Get_Kind(g) == K.Interface_Constant_Declaration:
            parts.append(f"{name(g)}={value_text(inst, g)}")
    return f"  [{' '.join(parts)}]" if parts else ""


def objects_text(inst, decls: int, pad: str) -> None:
    for d in chain(decls):
        k = nodes.Get_Kind(d)
        if k in (K.Signal_Declaration, K.Interface_Signal_Declaration):
            vt = get_value(inst, d)
            what = "port" if k == K.Interface_Signal_Declaration else "signal"
            print(f"{pad}  . {what} {name(d)}  width {get_type_width(vt.typ)}  ({where(d)})")


# -- the walk -------------------------------------------------------------


def walk_statements(inst, stmts: int, path: str, depth: int) -> None:
    for stmt in chain(stmts):
        walk_statement(inst, stmt, path, depth)


def walk_statement(inst, stmt: int, path: str, depth: int) -> None:
    pad = "  " * depth
    kind = nodes.Get_Kind(stmt)
    if kind == K.Component_Instantiation_Statement:
        sub = get_sub_instance(inst, stmt)
        scope = get_source_scope(sub)
        here = f"{path}.{label(stmt)}"
        if nodes.Get_Kind(scope) == K.Component_Declaration:
            bound = get_component_instance(sub)
            if not bound:
                print(f"{pad}{here}  component {name(scope)}  [not bound]  ({where(stmt)})")
                return
            arch = get_source_scope(bound)
            via = f" via component {name(scope)}"
            sub = bound
        else:
            arch, via = scope, ""
        ent = get_entity(arch)
        print(
            f"{pad}{here}  {name(ent)}({name(arch)}){via}"
            f"{generics_text(sub, nodes.Get_Generic_Chain(ent))}  ({where(stmt)})"
        )
        if SHOW_OBJECTS:
            objects_text(sub, nodes.Get_Port_Chain(ent), pad)
            objects_text(sub, nodes.Get_Declaration_Chain(arch), pad)
        walk_statements(sub, nodes.Get_Concurrent_Statement_Chain(arch), here, depth + 1)
    elif kind == K.If_Generate_Statement:
        sub = get_sub_instance(inst, stmt)
        if not sub:
            print(f"{pad}{path}.{label(stmt)}  if-generate OFF (no branch taken)  ({where(stmt)})")
            return
        body = get_source_scope(sub)
        clause, n = stmt, 0
        while clause and nodes.Get_Generate_Statement_Body(clause) != body:
            clause, n = nodes.Get_Generate_Else_Clause(clause), n + 1
        which = "if" if n == 0 else ("else" if not nodes.Get_Condition(clause) else f"elsif #{n}")
        print(f"{pad}{path}.{label(stmt)}  if-generate: {which} branch taken, body at {where(body)}")
        walk_statements(sub, nodes.Get_Concurrent_Statement_Chain(body), f"{path}.{label(stmt)}", depth + 1)
    elif kind == K.For_Generate_Statement:
        gen = get_sub_instance(inst, stmt)
        # Synth_Instance_Type's discriminant Max_Objs: one slot per iteration
        count = cast(gen, POINTER(c_uint32))[0]
        it = nodes.Get_Parameter_Specification(stmt)
        print(f"{pad}{path}.{label(stmt)}  for-generate x{count}  ({where(stmt)})")
        for i in range(1, count + 1):
            sub = get_generate_sub_instance(gen, i)
            body = get_source_scope(sub)
            idx = read_discrete(get_value(sub, it))
            walk_statements(
                sub, nodes.Get_Concurrent_Statement_Chain(body), f"{path}.{label(stmt)}({idx})", depth + 1
            )
    elif kind == K.Block_Statement:
        sub = get_sub_instance(inst, stmt)
        walk_statements(sub, nodes.Get_Concurrent_Statement_Chain(stmt), f"{path}.{label(stmt)}", depth)
    elif kind in (K.Sensitized_Process_Statement, K.Process_Statement):
        print(f"{pad}{path}.{label(stmt)}  process  ({where(stmt)})")


SHOW_OBJECTS = False


def load(top: str, overrides: list[str], files: list[str]):
    """Analyse FILES, configure and elaborate TOP; return its instance."""
    lg.set_option("--std=08")
    for o in overrides:
        if o.startswith("--"):
            if not lg.set_option(o):
                sys.exit(f"unknown option {o}")
        else:
            add_generic_override(*o.split("=", 1))
    # What ghdlsynth's Synth_Compile_Init sets up
    c_bool.in_dll(L, "flags__flag_elaborate").value = True
    c_bool.in_dll(L, "flags__flag_elaborate_with_outdated").value = True
    c_bool.in_dll(L, "vhdl__canon__canon_flag_concurrent_stmts").value = False
    c_bool.in_dll(L, "vhdl__canon__canon_flag_add_suspend_state").value = False
    if lg.analyze_init_status() != 0:
        sys.exit("libghdl: cannot load the standard libraries")
    libraries.Load_Work_Library(True)

    for path in files:
        sfe = files_map.Read_Source_File(name_table.Null_Identifier, name_table.Get_Identifier(path))
        design_file = sem_lib.Load_File(sfe)
        check_errors(f"parsing {path}")
        unit = nodes.Get_First_Design_Unit(design_file)
        while unit:
            nxt = nodes.Get_Chain(unit)
            nodes.Set_Chain(unit, nodes.Null_Iir)
            libraries.Add_Design_Unit_Into_Library(unit, False)
            unit = nxt

    work = c_int32.in_dll(L, "libraries__work_library_name").value
    config = configure(work, name_table.Get_Identifier(top), name_table.Null_Identifier)
    check_errors("configuration")
    if not config:
        sys.exit(f"cannot configure {top}")
    add_verification_units()
    ada("vhdl__configuration__apply_generic_override", None, Node)(
        ada("vhdl__utils__get_entity_from_configuration", Node, Node)(config)
    )

    top_inst = elab_top_unit(nodes.Get_Library_Unit(config))
    check_errors("elaboration")
    if not top_inst:
        sys.exit("elaboration failed")
    return top_inst


def parse_args(argv: list[str]):
    split = argv.index("--")
    return argv[0], argv[1:split], argv[split + 1 :]


def main(argv: list[str]) -> None:
    global SHOW_OBJECTS
    if argv[0] == "--objects":
        SHOW_OBJECTS, argv = True, argv[1:]
    top_inst = load(*parse_args(argv))
    arch = get_source_scope(top_inst)
    ent = get_entity(arch)
    print(f"{name(ent)}  {name(ent)}({name(arch)}){generics_text(top_inst, nodes.Get_Generic_Chain(ent))}")
    walk_statements(top_inst, nodes.Get_Concurrent_Statement_Chain(arch), name(ent), 1)


if __name__ == "__main__":
    main(sys.argv[1:])
