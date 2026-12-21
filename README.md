# vhdl-scope

> **vhdl-scope has moved to [saperant/hdl-scope](https://github.com/saperant/hdl-scope/tree/main/packages/vhdl-scope).**
> Development, issues and releases continue there, with this repository's history. The code
> here stays as it was at the move. To install from the new place:
>
> ```
> uv tool install 'git+https://github.com/saperant/hdl-scope#subdirectory=packages/vhdl-scope'
> ```

A cscope for elaborated VHDL, made for AI agents and for people in a terminal. It is the
sibling of [slang-scope](https://github.com/saperant/slang-scope) (SystemVerilog): the same index, the same commands,
the same output, with GHDL as the frontend.

`vhdl-scope build` analyses and elaborates the design once with GHDL and stores the facts in
SQLite (`.vhdl-scope/index.db`). Every query after that reads only the index.

```
$ vhdl-scope build --top soc_top -f files.f
indexed 9 instances (6 elaborations) of top soc_top into .vhdl-scope/index.db in 0.0s; GHDL reported 0 errors, 0 warnings

$ vhdl-scope tree
soc_top  soc_top
  gen_chan[0].u_channel  channel  [DEPTH=2 WITH_DBG=true]
    u_fifo  fifo  [WIDTH=8 DEPTH=2]
  gen_chan[1,3].u_channel  channel  x2  [DEPTH=4 WITH_DBG=false]
    u_fifo  fifo  [WIDTH=8 DEPTH=4]
  ...

$ vhdl-scope path soc_top.seed_i soc_top.sum_o
$ vhdl-scope whynot u_big
soc_top.vhd:42: generate block gen_big in soc_top is off: it needs (BIG_FIFO), with BIG_FIFO = false
```

## What is in the index

What text search cannot give, because it comes from elaboration:

- the instance tree, with the value every generic has in every instance (`2 ** (i mod 2 + 1)`
  is `4`), and which generate branches exist
- the width and shape of every signal after the generics are applied; record fields and
  array elements as bit ranges, so `req.data` and `mem[3]` are traced alone
- what each process and concurrent assignment writes, what it reads as data, as a condition
  and as a clock; port connections of every instance
- on top of those: drivers, loads, cones, paths, registers with their clock and asynchronous
  reset, clock domain crossings, state machines, structural findings

## Commands

`vhdl-scope --help` lists them; they are slang-scope's.

| Question | Command |
|---|---|
| What is in this design? | `status`, `tree`, `files`, `diags` |
| Where is it defined, where is it used? | `def NAME`, `refs NAME`, `outline ENTITY` |
| Where is an entity instantiated, with which generics? | `insts ENTITY`, `show INSTANCE` |
| What drives / reads this signal? | `drivers`, `loads` (one step), `fanin`, `fanout` (cones) |
| How does A reach B? | `path A B` |
| Registers, clocks, resets, crossings | `regs`, `cdc` |
| State machines | `fsm` |
| Loops, multiple drivers, undriven, unread, open inputs, latches | `check` |
| Why is this not in the design? | `whynot NAME` |
| What changed since another index? | `diff OLD.db` |
| Anything else | `sql`, `schema`, `graph`; the Python API `vhdl_scope.Design` |

Names: a full path (`soc_top.gen_chan[1].u_channel.u_fifo.mem`), an entity-relative name
(`fifo.mem`), a package member (`soc_pkg.state_t`) or a bare name, with `*` and `?`. Names
are not case sensitive and are printed as declared. A part of a signal is written with
brackets, as slang-scope does: `bus[7:0]`, `mem[3]`, `req.data[3:0]`; bit 0 is the rightmost
bit of the signal.

## Build

```
vhdl-scope build --top ENTITY [--arch NAME] [--work=LIB] [-gNAME=VALUE] [--std=08] [-f LIST] FILES...
```

Files are analysed in the order given (GHDL needs a package before its users). `--work=LIB`
applies to the files after it; a `-f` list holds the same arguments, one or more per line,
`#` comments. Other `-`/`--` options go to GHDL. One top per index. `rebuild [--if-stale]`
runs the same build again; every query takes `--rebuild-if-stale`.

## Words

The schema is shared with slang-scope, so a few words in the output are SystemVerilog's:

| VHDL | in the index |
|---|---|
| signal, port, variable | `var` |
| generic | `param` |
| constant, generate parameter | `localparam` |
| type, subtype | `typedef`; an enumeration literal is `enum` |
| procedure | `task` |
| process / concurrent assignment / concurrent assert | proc kind `process` / `assign` / `assert` |

A process is sequential when it has `rising_edge`, `falling_edge` or `'event`; the signals
of the sensitivity list that it also tests are its asynchronous resets.

## Limits

- **GHDL has to accept the design.** An analysis error in a unit that the top needs means no
  hierarchy (the errors are in `diags`; `def` and `outline` still work). GHDL options go
  through: `-frelaxed` for code that needs it, `--std=93`.
- An entity instantiated directly (`entity work.x`) must be in the build; the build names
  the ones that are missing. Only an instance of a *component* without a matching entity
  becomes a black box.
- The generics of the top need a value: a default, or `-gNAME=VALUE` (integers,
  enumerations, strings, bit vectors, reals).
- Values of generics and constants are read for scalars, enumerations, reals, bit vectors
  and strings. Records and other arrays are shown as written, or as `?`.
- A variable of a process has its elaborated type when the type is declared outside the
  process. Subprogram bodies are not followed: a call reads its `in` arguments and writes
  its `out` arguments.
- A whole assignment (`r <= r_next`, `v := r`) keeps bit positions, so a member of a record
  is traced alone through the two-process style. An expression (`a & b`, a function call)
  does not: every bit of the target depends on every bit read.
- `check` reports a latch only for the plain case: a signal that some path of a process
  without a clock leaves unassigned.
- The ports of a `block` are not in the index. Not tried: VHDL-2019 interfaces, external
  names, PSL.
- No self-check against the frontend's own driver analysis (slang-scope's `--self-check`).

## Install

The index is built through `libghdl`, and through more of it than GHDL's Python binding
exposes: the elaborator (`Elab.Vhdl_*`) is called directly with ctypes, and a few record
layouts are read from memory. That ties vhdl-scope to **GHDL 6.1.0**, built with
`--enable-libghdl --enable-synth`, and to the `pyGHDL` of the same source tree. There is no
wheel that brings them, so the supported way to run it is the container:

```
.devcontainer/build.sh                      # the image: GHDL from source, pyGHDL, nvc
.devcontainer/build.sh run pytest -q
.devcontainer/build.sh run python -m vhdl_scope.cli build --top soc_top -f files.f
```

(or open the folder in VS Code with Dev Containers). The query side needs only Python and
SQLite: an index built in the container can be read anywhere.

## Licence

vhdl-scope's own code, everything in this repository, is under the MIT licence
([LICENSE](LICENSE)). The repository holds no third-party code.

What it needs at run time has its own terms:

| | licence | how it is used |
|---|---|---|
| [GHDL](https://github.com/ghdl/ghdl) (`libghdl`, `pyGHDL`) | GPL-2.0-or-later | loaded as a shared library to build an index |
| [nvc](https://github.com/nickg/nvc) | GPL-3.0-or-later | in the development image only, as a second opinion; not used by the code |

Building an index runs vhdl-scope and libghdl in one process, so that combination is under
the GPL's terms: whoever passes on something that contains both (a container image, a
bundle) has to meet the GPL for it, GHDL's source offer included. That is why this
repository ships neither: the Containerfile builds GHDL from its source on your machine.
The query side (everything but `ghdl.py` and `index.py`) reads only SQLite and does not
load GHDL.

## Layout

- `src/vhdl_scope/ghdl.py`: the binding (pyGHDL for the syntax tree, ctypes for elaboration)
- `src/vhdl_scope/index.py`: the walk over elaborated instances that writes the index;
  runs in a process of its own, because libghdl holds one design per process and ends the
  process on an internal error
- `core.py`, `query.py`, `trace.py`, `checks.py`, `explain.py`, `diff.py`, `api.py`, `cli.py`:
  the query side, taken from slang-scope
- `tests/fixtures/soc`, `zoo`, `cfg`: the designs the tests run on
- `spike/`: the first experiments against libghdl, and `sweep.py`, which builds an index
  with every entity of a file list as the top and reports what breaks (used on open-logic)
