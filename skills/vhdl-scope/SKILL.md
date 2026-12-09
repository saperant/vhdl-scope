---
name: vhdl-scope
description: Explore VHDL RTL with an elaborated index instead of grep. Use when a question depends on the instance hierarchy, resolved generics, generate branches, clocks and registers, or on what drives or reads a signal across entity boundaries.
---

# vhdl-scope

`vhdl-scope` answers questions about VHDL that text search cannot: which instances exist and
with which generic values, what drives a signal through ports and records, what a signal
fans out to, which clock a register is on. It elaborates the design once with GHDL and
stores the facts in `.vhdl-scope/index.db`; queries read only that.

Use `rg` for free text and comments. Code that is not elaborated (generate branches that are
off, entities outside the top) has no signals in the index; `whynot NAME` says why.

## Build the index

```
vhdl-scope build --top soc_top -f files.f
vhdl-scope build --top core --work=mylib pkg.vhd core.vhd -gWIDTH=16
```

Files in dependency order (packages first). `--work=LIB` applies to the files after it.
Run `vhdl-scope status` first in a new session; `rebuild --if-stale`, or
`--rebuild-if-stale` on any query, after the sources change. If the build says nothing was
elaborated, read `vhdl-scope diags --errors`: GHDL must accept every unit the top needs,
and the generics of the top need a value (`-gNAME=VALUE`). `-frelaxed` and `--std=93` go to
GHDL.

## Names

- Full path: `soc_top.gen_chan[1].u_channel.u_fifo.wr_ptr_q` (generate indices in brackets)
- By entity: `fifo.wr_ptr_q` (any instance); package member: `soc_pkg.state_t`
- Bare name or wildcard: `wr_ptr_q`, `*fifo*`. Not case sensitive.
- Part of a signal, with brackets and bit 0 rightmost: `bus[7:0]`, `mem[3]`, `req.data[3:0]`.
  Anything the tool prints can be pasted back.

In the output a signal, port or variable is a `var`, a generic a `param`, a constant a
`localparam`, a type a `typedef`, a procedure a `task`.

## Which command

| Question | Command |
|---|---|
| What is in this design? | `status`, `tree --depth 2`, `files` |
| What did GHDL complain about? | `diags --errors` |
| Where is X defined / used? | `def X`, `refs X` (`--role w` writes only) |
| What is in this entity or package? | `outline NAME` |
| Where is an entity instantiated, with which generics? | `insts ENTITY` |
| Generics and port connections of one instance | `show PATH` |
| What assigns this signal? What reads it? | `drivers SIG`, `loads SIG` |
| The logic cone up to registers | `fanin SIG`, `fanout SIG` (`--through-regs`, `--depth N`) |
| How does A get to B? | `path A B` |
| Registers, their clock and async reset | `regs [ROOT]` |
| Clock domain crossings | `cdc [ROOT]` |
| State machines and transitions | `fsm [ROOT]` |
| Loops, multiple drivers, undriven, unread, open inputs, latches | `check [ROOT] [--only CAT]` |
| Why is this instance / block not there? | `whynot NAME` |
| What changed against another index? | `diff OLD.db` |
| Something else | `sql "SELECT ..."` with `schema` |

Every command takes `--json` and `--limit N`.

## Reading the output

- `<-` data, `<?` a condition, `<@` a clock; `[reg]` is where a cone stops.
- A black box is a component with no entity bound to it: the trace stops at its ports.
- A subprogram call is one step: it reads its `in` arguments and writes its `out`
  arguments.
- Two-process designs work member by member: `fanin top.r.state`, and `fsm` finds a state
  held in a member of a record register.
- `cdc` and `check` are structural hints, not sign-off.
