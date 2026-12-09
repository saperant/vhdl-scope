"""The build: errors of the design, libraries, rebuilding, the Python API."""

import os
import time

BAD = """
entity bad is port (a : in bit; y : out bit); end entity;
architecture rtl of bad is begin y <= nothere; end architecture;
"""

LIB_PKG = """
package cfg is constant WIDTH : positive := 12; end package;
"""
LIB_TOP = """
library ieee; use ieee.std_logic_1164.all;
library common; use common.cfg.all;
entity top is port (d : in std_logic_vector(WIDTH - 1 downto 0);
                    q : out std_logic_vector(WIDTH - 1 downto 0)); end entity;
architecture rtl of top is begin q <= d; end architecture;
"""


def test_error_in_the_design_is_recorded(design):
    d = design({"bad.vhd": BAD}, "--top", "bad")
    assert "indexed 0 instances" in d.build_output and "1 errors" in d.build_output
    assert "nothing was elaborated" in d.build_output
    assert 'bad.vhd:3: error [ghdl] no declaration for "nothere"' in d("diags")


def test_missing_top_and_missing_files(design, tmp_path):
    d = design({"m.vhd": "entity m is end entity; architecture a of m is begin end architecture;"},
               "--top", "m")
    assert "--top ENTITY" in d.fails("build", "m.vhd")
    assert "no source files" in d.fails("build", "--top", "m")
    code, out, err = d.run("build", "--top", "m", "m.vhd", "gone.vhd")
    assert code == 0 and "1 inputs could not be loaded" in out
    assert "no such file: gone.vhd" in d("status")


def test_libraries_and_file_list(design):
    d = design({"common/cfg.vhd": LIB_PKG, "top.vhd": LIB_TOP,
                "files.f": "# the library first\n--work=common common/cfg.vhd\n--work=work top.vhd\n"},
               "--top", "top", "-f", "files.f")
    assert "indexed 1 instances" in d.build_output
    assert "std_logic_vector(11 downto 0)" in d("show", "top.q")
    assert d("def", "WIDTH").strip().endswith("localparam cfg.WIDTH  positive = 12")


def test_rebuild_if_stale(design):
    d = design({"top.vhd": LIB_TOP.replace("library common; use common.cfg.all;",
                                          "use work.cfg.all;"), "cfg.vhd": LIB_PKG},
               "--top", "top", "cfg.vhd")
    assert "11 downto 0" in d("show", "top.q")
    path = d.cwd / "cfg.vhd"
    path.write_text(LIB_PKG.replace("12", "20"))
    os.utime(path, (time.time() + 5, time.time() + 5))
    code, out, err = d.run("show", "top.q")
    assert "index is stale" in err
    assert "19 downto 0" in d("show", "--rebuild-if-stale", "top.q")


def test_python_api(soc):
    from vhdl_scope import Design

    d = Design.open(str(soc.db))
    fifo = d.instance("soc_top.gen_chan[1].u_channel.u_fifo")
    assert fifo.module == "fifo" and fifo.params["DEPTH"] == "4"
    assert fifo.parent.path == "soc_top.gen_chan[1].u_channel"
    sig = d.signal("soc_top.sum_q")
    assert sig.width == 8 and sig.is_register
    assert [s.kind for s in sig.drivers()] == ["process"]
    assert d.path("soc_top.seed_i", "soc_top.sum_o")
    assert {r.signal.path for r in d.registers("soc_top") if "state_q" in r.signal.path}
    assert d.state_machines()[0].reset == "ST_IDLE"


def test_entity_missing_from_the_build_is_named(design):
    d = design({"t.vhd": """
library ieee; use ieee.std_logic_1164.all;
entity t is port (a : in std_logic; y : out std_logic); end entity;
architecture rtl of t is begin
  u_gone : entity work.gone port map (a => a, y => y);
end architecture;
"""}, "--top", "t")
    assert "warning: not in the build: work.gone." in d.build_output
