"""Run the build worker with a call trace of the indexer, to find the call that made GHDL
abort (an Ada exception ends the process without a Python traceback).
    python spike/trace_build.py DB BUILD-ARGS... 2>&1 | tail"""
import sys

from vhdl_scope import index


def tracer(frame, event, arg):
    co = frame.f_code
    if event == "call" and "vhdl_scope" in co.co_filename:
        loc = ""
        for k in ("s", "n", "expr", "decl", "stmt"):
            v = frame.f_locals.get(k)
            if isinstance(v, int) and v:
                loc = f" {k}={v}"
                break
        print(f"{co.co_name}{loc}", file=sys.stderr, flush=True)
    return None


sys.settrace(tracer)
index.build_here(sys.argv[2:], sys.argv[1])
