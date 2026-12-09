"""Whole-index properties and an every-command sweep, on each fixture design."""

import json

import pytest
from invariants import all_nodes, check_all

from vhdl_scope.core import Index

FIXTURE_NAMES = ["soc", "zoo"]


@pytest.fixture(params=FIXTURE_NAMES)
def any_design(request):
    return request.getfixturevalue(request.param)


def test_index_invariants(any_design):
    result = check_all(str(any_design.db))
    for name, problems in result.items():
        assert not problems, f"{name}: " + "; ".join(problems[:5])


def test_no_index_warnings(any_design):
    assert any_design.sql("SELECT value FROM meta WHERE key='index_warnings'") == [[""]]
    assert any_design.sql("SELECT count(*) FROM diag WHERE severity='error'") == [["0"]]


def test_every_signal_through_every_trace_command(any_design):
    """No crash and no empty answer for any signal of the design."""
    ix = Index(str(any_design.db))
    for node in all_nodes(ix):
        path = ix.label(node)
        for cmd in ("drivers", "loads", "fanin", "fanout", "show"):
            code, out, err = any_design.run(cmd, path)
            assert code == 0, f"{cmd} {path}: {err}"
            assert out.startswith(path), f"{cmd} {path}: {out[:200]}"
        code, out, err = any_design.run("fanin", "--json", "--through-regs", "--clocks", path)
        assert code == 0, err
        json.loads(out)


def test_every_name_through_the_lookup_commands(any_design):
    names = {r[0] for r in any_design.sql("SELECT DISTINCT name FROM sym WHERE name != ''")}
    for name in sorted(names):
        code, out, err = any_design.run("def", name)
        assert code == 0 and out.strip(), f"def {name}: {err}"
        code, out, err = any_design.run("refs", name)
        assert code in (0, 1), f"refs {name}: {err}"
        assert "Traceback" not in err
    for (mod,) in any_design.sql("SELECT name FROM def"):
        for cmd in ("def", "outline", "show", "refs", "insts"):
            code, out, err = any_design.run(cmd, mod)
            assert code in (0, 1) and "Traceback" not in err, f"{cmd} {mod}: {err}"
    for (path,) in any_design.sql("SELECT path FROM inst"):
        for cmd in ("show", "tree", "insts"):
            code, out, err = any_design.run(cmd, path)
            assert code == 0, f"{cmd} {path}: {err}"


def test_paths_between_ports_of_the_top(any_design):
    """Every top input / top output pair: a path or a clean 'no path', never a crash."""
    ins = [r[0] for r in any_design.sql(
        "SELECT i.path || '.' || s.rel FROM inst i JOIN sym s ON s.body_id=i.body_id "
        "WHERE i.parent IS NULL AND s.dir='in'")]
    outs = [r[0] for r in any_design.sql(
        "SELECT i.path || '.' || s.rel FROM inst i JOIN sym s ON s.body_id=i.body_id "
        "WHERE i.parent IS NULL AND s.dir='out'")]
    found = 0
    for a in ins:
        for b in outs:
            code, out, err = any_design.run("path", a, b)
            assert code in (0, 1) and "Traceback" not in err, f"path {a} {b}: {err}"
            if code == 0 and "reverse direction" not in out:
                found += 1
                assert out.splitlines()[0] == a
                assert b in out
    assert found > 0
