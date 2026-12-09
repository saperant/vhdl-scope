"""Analyse and elaborate only: tells a crash of GHDL's elaboration from one of the indexer.
    python spike/elab_only.py TOP WORKLIB FILES..."""
import sys

from vhdl_scope import ghdl as G

G.init(["--std=08", "-frelaxed"])
G.set_work(sys.argv[2])
for f in sys.argv[3:]:
    G.load_file(f)
print("loaded", file=sys.stderr)
top = G.elaborate(sys.argv[1])
print("elaborated", bool(top), G.n_errors(), file=sys.stderr)
