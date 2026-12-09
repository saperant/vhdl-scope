"""Spike: assignments as flows, read from the analysed AST through pyGHDL.

One line per assignment of every architecture under TOP: the signal written,
the signals read as data, the signals read as control (enclosing if / case
conditions), and the clock when a condition is an edge. This is the per-body
half of the index; elab_ctypes.py is the per-instance half.

    python spike/flows.py TOP -- FILE.vhd ...
"""

from __future__ import annotations

import sys

import pyGHDL.libghdl.utils as pyutils
from elab_ctypes import K, chain, get_entity, get_source_scope, get_sub_instance, label, load, name, parse_args, where
from elab_ctypes import get_component_instance
from pyGHDL.libghdl.vhdl import nodes, nodes_meta

SIGNALS = (K.Signal_Declaration, K.Interface_Signal_Declaration)
NAMES = (K.Simple_Name, K.Selected_Name)
EDGES = ("rising_edge", "falling_edge")


def signals(n: int, out: list[str], clocks: list[str] | None = None) -> list[str]:
    """Names of the signals read in the expression N, in source order."""
    if not n:
        return out
    k = nodes.Get_Kind(n)
    if k in NAMES:
        ent = nodes.Get_Named_Entity(n)
        if ent and nodes.Get_Kind(ent) in SIGNALS and name(ent) not in out:
            out.append(name(ent))
        return out
    if k == K.Function_Call and clocks is not None:
        imp = nodes.Get_Implementation(n)
        if imp and name(imp) in EDGES:
            signals(nodes.Get_Parameter_Association_Chain(n), clocks)
            return out
    for f in pyutils.fields_iter(n):
        if nodes_meta.get_field_type(f) != nodes_meta.types.Iir:
            continue
        attr = nodes_meta.get_field_attribute(f)
        if attr == nodes_meta.Attr.ANone or (attr == nodes_meta.Attr.Maybe_Ref and not nodes.Get_Is_Ref(n)):
            signals(nodes_meta.Get_Iir(n, f), out, clocks)
        elif attr == nodes_meta.Attr.Chain:
            for c in chain(nodes_meta.Get_Iir(n, f)):
                signals(c, out, clocks)
    return out


def target_name(t: int) -> str:
    """The signal a target names, with the selection as written kept out."""
    while nodes.Get_Kind(t) in (K.Indexed_Name, K.Slice_Name, K.Selected_Element):
        t = nodes.Get_Prefix(t)
    ent = nodes.Get_Named_Entity(t) if nodes.Get_Kind(t) in NAMES else 0
    return name(ent) if ent else "?"


def target_index_reads(t: int, out: list[str]) -> None:
    while nodes.Get_Kind(t) in (K.Indexed_Name, K.Slice_Name, K.Selected_Element):
        if nodes.Get_Kind(t) == K.Indexed_Name:
            for i in pyutils.flist_iter(nodes.Get_Index_List(t)):
                signals(i, out)
        elif nodes.Get_Kind(t) == K.Slice_Name:
            signals(nodes.Get_Suffix(t), out)
        t = nodes.Get_Prefix(t)


def emit(stmt: int, target: int, data: list[str], ctrl: list[str], clocks: list[str], pad: str) -> None:
    ctrl = list(ctrl)
    target_index_reads(target, ctrl)
    parts = [f"{target_name(target)} <="]
    parts.append("data{" + " ".join(data) + "}" if data else "(constant)")
    if ctrl:
        parts.append("ctrl{" + " ".join(ctrl) + "}")
    if clocks:
        parts.append("clock{" + " ".join(clocks) + "}")
    print(f"{pad}{where(stmt)}: {' '.join(parts)}")


def sequential(stmts: int, ctrl: list[str], clocks: list[str], pad: str) -> None:
    for s in chain(stmts):
        k = nodes.Get_Kind(s)
        if k == K.Simple_Signal_Assignment_Statement:
            data: list[str] = []
            for w in chain(nodes.Get_Waveform_Chain(s)):
                signals(nodes.Get_We_Value(w), data)
            emit(s, nodes.Get_Target(s), data, ctrl, clocks, pad)
        elif k == K.If_Statement:
            clause, seen = s, list(ctrl)
            while clause:
                ck = list(clocks)
                cond = nodes.Get_Condition(clause)
                here = signals(cond, list(seen), ck)
                sequential(nodes.Get_Sequential_Statement_Chain(clause), here, ck, pad)
                seen = signals(cond, seen, [])  # an elsif is also under the earlier conditions
                clause = nodes.Get_Else_Clause(clause)
        elif k == K.Case_Statement:
            here = signals(nodes.Get_Expression(s), list(ctrl))
            for alt in chain(nodes.Get_Case_Statement_Alternative_Chain(s)):
                if not nodes.Get_Same_Alternative_Flag(alt):
                    sequential(nodes.Get_Associated_Chain(alt), here, clocks, pad)
        elif k in (K.For_Loop_Statement, K.While_Loop_Statement):
            sequential(nodes.Get_Sequential_Statement_Chain(s), ctrl, clocks, pad)


def concurrent(inst, stmts: int, path: str, depth: int) -> None:
    pad = "  " * depth
    for s in chain(stmts):
        k = nodes.Get_Kind(s)
        if k == K.Concurrent_Simple_Signal_Assignment:
            data: list[str] = []
            for w in chain(nodes.Get_Waveform_Chain(s)):
                signals(nodes.Get_We_Value(w), data)
            emit(s, nodes.Get_Target(s), data, [], [], pad)
        elif k == K.Concurrent_Conditional_Signal_Assignment:
            data, ctrl = [], []
            for cw in chain(nodes.Get_Conditional_Waveform_Chain(s)):
                for w in chain(nodes.Get_Waveform_Chain(cw)):
                    signals(nodes.Get_We_Value(w), data)
                signals(nodes.Get_Condition(cw), ctrl)
            emit(s, nodes.Get_Target(s), data, ctrl, [], pad)
        elif k in (K.Sensitized_Process_Statement, K.Process_Statement):
            print(f"{pad}process {label(s)}:")
            sequential(nodes.Get_Sequential_Statement_Chain(s), [], [], pad + "  ")
        elif k == K.Component_Instantiation_Statement:
            sub = get_sub_instance(inst, s)
            if nodes.Get_Kind(get_source_scope(sub)) == K.Component_Declaration:
                sub = get_component_instance(sub)
            arch = get_source_scope(sub)
            print(f"{pad}instance {label(s)} : {name(get_entity(arch))}")
            for a in chain(nodes.Get_Port_Map_Aspect_Chain(s)):
                if nodes.Get_Kind(a) == K.Association_Element_Open:
                    print(f"{pad}  {where(a)}: port {target_name(nodes.Get_Formal(a))} -- open")
                    continue
                actual = signals(nodes.Get_Actual(a), [])
                print(f"{pad}  {where(a)}: port {target_name(nodes.Get_Formal(a))} -- {' '.join(actual) or '(expression)'}")
            body(sub, f"{path}.{label(s)}", depth + 1)
        elif k == K.For_Generate_Statement:
            gen = get_sub_instance(inst, s)
            from elab_ctypes import get_generate_sub_instance

            sub = get_generate_sub_instance(gen, 1)  # every iteration has the same statements
            print(f"{pad}for-generate {label(s)} (first iteration shown):")
            concurrent(sub, nodes.Get_Concurrent_Statement_Chain(get_source_scope(sub)), path, depth + 1)
        elif k == K.If_Generate_Statement:
            sub = get_sub_instance(inst, s)
            if sub:
                print(f"{pad}if-generate {label(s)}:")
                concurrent(sub, nodes.Get_Concurrent_Statement_Chain(get_source_scope(sub)), path, depth + 1)


DONE: set[int] = set()


def body(inst, path: str, depth: int) -> None:
    arch = get_source_scope(inst)
    if arch in DONE:  # per body, not per instance (this spike: per architecture)
        print(f"{'  ' * depth}(flows of {name(get_entity(arch))} listed above)")
        return
    DONE.add(arch)
    concurrent(inst, nodes.Get_Concurrent_Statement_Chain(arch), path, depth)


if __name__ == "__main__":
    top = load(*parse_args(sys.argv[1:]))
    print(f"architecture of {name(get_entity(get_source_scope(top)))}:")
    body(top, name(get_entity(get_source_scope(top))), 1)
