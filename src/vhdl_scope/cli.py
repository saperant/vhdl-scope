"""Command line entry point."""

from __future__ import annotations

import argparse
import sys

from . import __version__, db, explain, query
from .core import Index, QueryError

EPILOG = """\
names:  a full hierarchical path (top.u_core.u_fifo.wr_ptr), an entity-relative name
        (fifo.wr_ptr), a package member (pkg.NAME) or a bare name; * and ? are wildcards.
        Names are not case sensitive. A part of a signal is written with brackets:
        top.u.bus[7:0], top.u.mem[3], top.u.req.data.
build:  the top entity, the source files and GHDL options, e.g.
        vhdl-scope build --top soc_top rtl/*.vhd
        vhdl-scope build --top soc_top -gN_CHAN=2 --work=mylib -f files.f
output: one result per line as file:line: text. --json gives records instead.
"""


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vhdl-scope", description="Indexed RTL exploration (VHDL, via GHDL).",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="index file (default: nearest .vhdl-scope/index.db)")
    common.add_argument("--json", action="store_true", help="print JSON records")
    common.add_argument("--limit", type=int, default=60,
                        help="maximum result rows, 0 = no limit (default 60)")
    common.add_argument("--rebuild-if-stale", action="store_true",
                        help="first rebuild the index, with the arguments it was built "
                             "with, if a source file changed since")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def add(name: str, help_: str, *args: tuple) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, parents=[common], description=help_)
        for flags, kw in args:
            sp.add_argument(*flags, **kw)
        return sp

    b = sub.add_parser("build", help="elaborate the design with GHDL and write the index",
                       add_help=False)
    b.add_argument("ghdl_args", nargs=argparse.REMAINDER)

    name = (("name",), {})
    clocks = (("--clocks",), dict(action="store_true", help="also follow clock / event uses"))
    no_binds = (("--no-binds",), dict(action="store_true",
                                      help="leave out instances created by bind directives"))
    add("rebuild", "build the index again with the arguments it was built with",
        (("--if-stale",), dict(action="store_true",
                               help="only if a source or command file changed since")))
    add("status", "what the index holds and whether it is stale")
    add("files", "source files and what they define",
        (("pattern",), dict(nargs="?")))
    add("diags", "GHDL diagnostics recorded at build time",
        (("pattern",), dict(nargs="?")),
        (("--errors",), dict(action="store_true", help="errors only")))
    add("def", "where an entity, package, signal, generic, constant, type or subprogram is "
               "defined", name)
    add("refs", "every use of a symbol or entity", name,
        (("--role",), dict(choices=["r", "w", "c", "k", "p", "t", "x"],
                           help="only reads, writes (for a generic: overrides), control "
                                "uses, clock uses, port connections, uses as a type or "
                                "other uses")))
    add("insts", "where an entity is instantiated, with resolved generics", name)
    add("tree", "instance hierarchy",
        (("path",), dict(nargs="?")),
        (("--depth",), dict(type=int, default=3, help="levels to show (default 3)")))
    add("show", "summary of an instance (generics, port connections) or a signal", name)
    add("outline", "ports, generics, signals, processes and children of an entity, "
                   "the contents of a package, or the definitions in a file", name)
    add("drivers", "what assigns a signal: one step back, across the hierarchy", name, clocks,
        no_binds)
    add("loads", "what reads a signal: one step forward, across the hierarchy", name, clocks,
        no_binds)
    cone = [
        name, clocks, no_binds,
        (("--depth",), dict(type=int, default=6, help="levels to expand (default 6)")),
        (("--through-regs",), dict(action="store_true", help="do not stop at registers")),
        (("--data-only",), dict(action="store_true", help="ignore control dependencies")),
    ]
    add("fanin", "cone of logic that drives a signal, up to registers", *cone)
    add("fanout", "cone of logic that a signal drives, up to registers", *cone)
    add("path", "shortest data-flow path between two signals",
        (("src",), {}), (("dst",), {}), clocks, no_binds,
        (("--avoid",), dict(action="append", metavar="SIGNAL",
                            help="do not pass through this signal (repeatable)")),
        (("--data-only",), dict(action="store_true",
                                help="follow values only, not conditions and indexes")))
    add("asserts", "concurrent assertions below an instance, and what they read",
        (("root",), dict(nargs="?", help="instance path or entity (default: whole design)")))
    add("regs", "flops and latches below an instance, with clock and asynchronous reset",
        (("root",), dict(nargs="?", help="instance path or entity (default: whole design)")),
        (("--roots",), dict(action="store_true",
                            help="follow each clock / reset back through ports and plain "
                                 "assigns to where it is generated")), no_binds)
    add("cdc", "registers fed from another clock domain, and how the crossing is made",
        (("root",), dict(nargs="?", help="instance path or entity (default: whole design)")),
        (("--resets",), dict(action="store_true",
                             help="reset domains instead: registers fed from a register "
                                  "whose asynchronous reset they do not share")),
        (("--unsynced",), dict(action="store_true",
                               help="leave out crossings that look like a synchronizer")),
        no_binds)
    add("check", "structural findings: combinational loops, multiple drivers, undriven and "
                 "unread signals, floating inputs, latches, flops without a reset value",
        (("root",), dict(nargs="?", help="instance path or entity (default: whole design)")),
        (("--only",), dict(action="append", metavar="CATEGORY",
                           choices=["loop", "multidriven", "undriven", "floating", "latch",
                                    "noreset", "unread"],
                           help="loop, multidriven, undriven, floating, latch, noreset or unread "
                                "(repeatable)")),
        no_binds)
    add("fsm", "state machines below an instance: states, reset state and transitions",
        (("root",), dict(nargs="?", help="instance path or entity (default: whole design)")))
    add("whynot", "why something is not in the elaborated design: a generate branch that "
                  "is off, an entity outside the top",
        (("name",), dict(help="an instance, generate block or entity name, a path, or "
                              "file:line")))
    add("names", "what an instance or signal is called after synthesis (SDC, flattened "
                 "netlist, Yosys), or the RTL object behind such a name", name)
    add("diff", "what changed since an older index of the design: instances, generics, "
                "ports, signals, drivers, connections",
        (("old",), dict(help="the older index file (build it with `build --db FILE`)")),
        (("root",), dict(nargs="?", help="only this instance and what is below it")))
    add("graph", "signal-flow edges of an instance subtree, for graph tools (networkx)",
        (("root",), dict(nargs="?", help="instance path (default: whole design)")),
        (("--format",), dict(choices=["edges", "json"], default="edges",
                             help="edges: src<TAB>dst<TAB>role<TAB>kind<TAB>file:line; "
                                  "json: networkx node-link data")),
        (("--bits",), dict(action="store_true", help="keep bit ranges as separate nodes")),
        clocks, no_binds)
    add("sql", "run a read-only SQL query on the index", (("statement",), {}))
    add("schema", "print the index schema, for use with sql")
    return p


def report_build(stats: dict, db_path: str) -> None:
    tops = stats["tops"].split()
    shown = " ".join(tops[:6]) + (f" (+{len(tops) - 6} more)" if len(tops) > 6 else "")
    print(f"indexed {stats['instances']} instances ({stats['bodies']} elaborations) of "
          f"top {shown or '(none)'} into {db_path} in "
          f"{float(stats['elab_seconds']) + float(stats['index_seconds']):.1f}s; "
          f"GHDL reported {stats['errors']} errors, {stats['warnings']} warnings")
    n_missing = len(stats["load_problems"].splitlines())
    if n_missing:
        first = stats["load_problems"].splitlines()[0].removeprefix("error: ")
        print(f"warning: {n_missing} inputs could not be loaded; the index covers the rest "
              f"(first: {first}; all of them in `vhdl-scope status`)")
    gone = stats.get("missing_units", "").split()
    if gone:
        print(f"warning: not in the build: {', '.join(gone[:6])}. An entity that is "
              "instantiated directly (`entity lib.name`) has to be analysed: add its file. "
              "Only an instance of a component declaration can stay a black box")
    if not int(stats["instances"]):
        print("warning: nothing was elaborated, so there is no hierarchy and no signal "
              "flow to query (is --top right? see `vhdl-scope diags`)")
    elif int(stats["errors"]):
        print("the index is usable despite the errors; see `vhdl-scope diags --errors`")


def rebuild(db_arg: str | None, if_stale: bool, quiet: bool = False) -> int:
    """Run the build an index came from again, in the directory it was run in."""
    import os

    from . import index

    path = os.path.abspath(db.find_db(db_arg))
    args, cwd = db.build_recipe(path)
    if if_stale and not db.is_stale(path):
        if not quiet:
            print(f"{db.find_db(db_arg)} is up to date")
        return 0
    here = os.getcwd()
    try:
        os.chdir(cwd)
        stats = index.build(args, path, quiet=quiet)
    except OSError as ex:
        print(f"vhdl-scope: cannot rebuild in {cwd}: {ex}", file=sys.stderr)
        return 1
    except index.BuildError as ex:
        print(f"vhdl-scope: build failed: {ex}", file=sys.stderr)
        return 1
    finally:
        os.chdir(here)
    if quiet:
        print(f"vhdl-scope: rebuilt {db.find_db(db_arg)} (sources had changed)",
              file=sys.stderr)
    else:
        report_build(stats, db.find_db(db_arg))
    return 0


def run(argv: list[str]) -> int:
    p = parser()
    if not argv:
        p.print_help()
        return 2
    if argv[0] == "build":
        from . import index

        args = argv[1:]
        db_path = db.DEFAULT_DB
        while args[:1] == ["--db"] and len(args) > 1:
            db_path, args = args[1], args[2:]
        if not args or args in (["-h"], ["--help"]):
            print(index.USAGE, file=sys.stderr)
            return 2
        try:
            stats = index.build(args, db_path)
        except index.BuildError as ex:
            print(f"vhdl-scope: build failed: {ex}", file=sys.stderr)
            return 1
        report_build(stats, db_path)
        return 0

    a = p.parse_args(argv)
    out = query.Output(a.limit, a.json)
    try:
        c = a.cmd
        if c == "rebuild" or a.rebuild_if_stale:
            code = rebuild(a.db, c != "rebuild" or a.if_stale, quiet=c != "rebuild")
            if code or c == "rebuild":
                return code
        ix = Index(a.db)
        if c == "status":
            query.status(ix, out)
        elif c == "files":
            query.files(ix, out, a.pattern)
        elif c == "diags":
            query.diags(ix, out, a.errors, a.pattern)
        elif c == "def":
            query.define(ix, out, a.name)
        elif c == "refs":
            query.refs(ix, out, a.name, a.role)
        elif c == "insts":
            query.insts(ix, out, a.name)
        elif c == "tree":
            query.tree(ix, out, a.path, a.depth)
        elif c == "show":
            query.show(ix, out, a.name)
        elif c == "outline":
            query.outline(ix, out, a.name)
        elif c in ("drivers", "loads"):
            query.trace_step(ix, out, a.name, c == "loads", a.clocks, a.no_binds)
        elif c in ("fanin", "fanout"):
            query.trace_cone(ix, out, a.name, c == "fanout", a.depth, a.through_regs,
                             a.data_only, a.clocks, a.no_binds)
        elif c == "path":
            query.trace_path(ix, out, a.src, a.dst, a.clocks, a.avoid, a.no_binds,
                             a.data_only)
        elif c == "asserts":
            query.asserts(ix, out, a.root)
        elif c == "regs":
            query.regs(ix, out, a.root, a.roots, a.no_binds)
        elif c == "cdc":
            query.cdc(ix, out, a.root, a.resets, a.unsynced, a.no_binds)
        elif c == "check":
            query.check(ix, out, a.root, a.only, a.no_binds)
        elif c == "fsm":
            query.fsm(ix, out, a.root)
        elif c == "whynot":
            explain.whynot(ix, out, a.name)
        elif c == "names":
            explain.names(ix, out, a.name)
        elif c == "diff":
            from . import diff

            diff.diff(ix, out, a.old, a.root)
        elif c == "graph":
            if a.limit == 60:
                out.limit = 0  # a cut graph is of no use: all edges unless --limit is given
            query.graph(ix, out, a.root, a.format, a.clocks, a.no_binds, a.bits)
        elif c == "sql":
            query.sql(ix, out, a.statement)
        elif c == "schema":
            query.schema(ix, out)
        if c not in ("status", "schema") and not a.json:
            stale = db.stale_files(ix.con, 1)
            if stale:
                print(f"vhdl-scope: warning: index is stale ({stale[0]} changed); rebuild",
                      file=sys.stderr)
    except (QueryError, db.IndexError_) as ex:
        print(f"vhdl-scope: {ex}", file=sys.stderr)
        return 1
    text = out.render()
    if text:
        print(text)
    return 0


def main() -> None:
    try:
        sys.exit(run(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)


if __name__ == "__main__":
    main()
