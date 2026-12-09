"""Build an index with every entity of a file list as the top, one after another, and
report what goes wrong: build failures, index warnings, broken invariants, commands that
fail. A way to shake the indexer with a library of independent entities.

    python spike/sweep.py --work=olo -f compile_order.txt [only-this-entity ...]
"""

import os
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tests"))
from invariants import check_all  # noqa: E402

CLI = [sys.executable, "-m", "vhdl_scope.cli"]


def run(*args):
    p = subprocess.run([*CLI, *args], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def main():
    args, only = [], []
    it = iter(sys.argv[1:])
    for a in it:
        if a == "-f":
            args += [a, next(it)]
        elif a.startswith("-"):
            args.append(a)
        else:
            only.append(a)
    tmp = tempfile.mkdtemp()
    db0 = os.path.join(tmp, "all.db")
    code, out, err = run("build", "--db", db0, "--top", "nonexistent__", *args)
    con = sqlite3.connect(db0)
    tops = only or [r[0] for r in con.execute("SELECT name FROM def WHERE kind='entity' ORDER BY 1")]
    print(f"{len(tops)} entities")
    bad = 0
    for top in tops:
        db = os.path.join(tmp, "one.db")
        if os.path.exists(db):
            os.remove(db)
        code, out, err = run("build", "--db", db, "--top", top, *args)
        notes = []
        if code != 0 or not os.path.exists(db):
            notes.append("BUILD: " + (err.strip().splitlines() or ["?"])[-1][:300])
        else:
            c = sqlite3.connect(db)
            meta = dict(c.execute("SELECT key, value FROM meta"))
            if meta.get("instances") == "0":
                e = c.execute("SELECT message FROM diag WHERE severity='error' LIMIT 1").fetchone()
                notes.append("nothing elaborated: " + (e[0] if e else "?")[:200])
            if meta.get("index_warnings"):
                w = meta["index_warnings"].splitlines()
                notes.append(f"{len(w)} index warnings: " + " | ".join(w[:3])[:400])
            c.close()
            for name, problems in check_all(db).items():
                if problems:
                    notes.append(f"invariant {name}: {len(problems)}: {problems[0][:200]}")
            for cmd in ("tree", "regs", "check", "cdc", "fsm", "status"):
                code, out, err = run(cmd, "--db", db)
                if code not in (0, 1) or "Traceback" in err:
                    notes.append(f"{cmd}: " + err.strip().splitlines()[-1][:200])
        if notes:
            bad += 1
            print(f"{top}:")
            for n in notes:
                print("   ", n)
    print(f"{bad} of {len(tops)} with findings")


main()
