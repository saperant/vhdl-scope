"""Hierarchy, generics, generate branches, definitions."""


def test_build_reports_what_it_indexed(soc):
    assert "indexed 9 instances (6 elaborations) of top soc_top" in soc.build_output
    assert "GHDL reported 0 errors, 0 warnings" in soc.build_output


def test_tree_folds_instances_that_elaborate_alike(soc):
    out = soc("tree")
    assert out.splitlines()[0] == "soc_top  soc_top"
    assert "  gen_chan[0].u_channel  channel  [DEPTH=2 WITH_DBG=true]" in out
    assert "  gen_chan[1,3].u_channel  channel  x2  [DEPTH=4 WITH_DBG=false]" in out
    assert "    u_fifo  fifo  [WIDTH=8 DEPTH=4]" in out


def test_generic_values_come_from_elaboration(soc):
    """DEPTH => 2 ** (i mod 2 + 1) and a constant computed by a function of a package."""
    out = soc("insts", "fifo")
    assert "4 instances, 2 distinct elaborations" in out
    assert "soc_top.gen_chan[1].u_channel.u_fifo  fifo  [WIDTH=8 DEPTH=4]" in out
    assert soc.sql("SELECT DISTINCT value FROM sym WHERE name='PTR_W' ORDER BY value") == [["1"], ["2"]]


def test_widths_follow_the_generics(soc):
    rows = soc.sql("SELECT DISTINCT s.width FROM sym s WHERE s.name='mem' ORDER BY s.width")
    assert rows == [["16"], ["32"]]  # DEPTH 2 and 4, 8 bits each
    assert "unsigned(2 downto 0)" in soc("show", "soc_top.gen_chan[1].u_channel.u_fifo.wr_ptr_q")


def test_component_instance_is_bound_to_its_entity(soc):
    out = soc("show", "soc_top.gen_chan[0].u_channel.u_fifo")
    assert "entity fifo  defined at fifo.vhd:6" in out
    assert "param DEPTH = 2  (set by instantiation)" in out
    assert "in    data_i  std_logic_vector(7 downto 0)  <= req_i.data" in out


def test_generic_override_on_the_command_line(design, soc):
    files = {n: (soc.cwd / n).read_text() for n in
             ("soc_pkg.vhd", "fifo.vhd", "channel.vhd", "soc_top.vhd")}
    d = design(files, "--top", "soc_top", "-gN_CHAN=2", "-gBIG_FIFO=true")
    out = d("tree")
    assert "gen_big.u_big  fifo  [WIDTH=8 DEPTH=64]" in out
    assert "gen_chan[2]" not in out
    assert "param BIG_FIFO = true" in d("show", "soc_top")


def test_whynot_names_the_generate_branch_and_the_generic(soc):
    out = soc("whynot", "u_big")
    assert "generate block gen_big in soc_top is off: it needs (BIG_FIFO), with BIG_FIFO = false" in out
    assert "it would instantiate: u_big (fifo)" in out
    out = soc("whynot", "gen_dbg")
    assert "it needs (WITH_DBG), with WITH_DBG = false (set by the instantiation)" in out


def test_case_generate_and_unbound_component(zoo):
    out = zoo("tree")
    assert 'g_leaf[2].g_fast.u_leaf  zoo_leaf  [MODE=M_FAST INIT=x"a5" NAME="fast" STAGE=2]' in out
    assert "u_myst  mystery  (black box)" in out
    assert "is not bound" in zoo("diags")
    assert "it needs (MODE) = M_OFF, with MODE = M_SLOW" in zoo("whynot", "zoo_leaf.g_mode")


def test_open_input_takes_its_default(zoo):
    assert "in    en  std_logic  <= '1' (default)" in zoo("show", "zoo_top.g_leaf[0].g_fast.u_leaf")
    assert zoo("check", "--only", "floating").strip() == "(nothing found: floating)"


def test_def_and_refs(soc):
    assert soc("def", "state_t").strip() == "soc_pkg.vhd:7: typedef soc_pkg.state_t"
    out = soc("refs", "DATA_W")
    assert "soc_top.vhd:13: use   seed_i : in std_logic_vector(DATA_W - 1 downto 0);" in out
    assert "channel.vhd:42: use" in out
    out = soc("refs", "channel.state_q")
    assert "channel.vhd:57: ctrl  case state_q is" in out
    assert "channel.vhd:77: write state_q <= state_d;" in out


def test_names_are_not_case_sensitive(soc):
    assert soc("show", "SOC_TOP.SUM_Q").splitlines()[0].startswith("soc_top.sum_q")
    assert soc("def", "data_w").strip().startswith("soc_pkg.vhd:5:")


def test_outline_of_a_package(zoo):
    out = zoo("outline", "zoo_pkg")
    assert "enum M_FAST = 2  mode_t" in out
    assert 'localparam MAGIC = x"a5"' in out
    assert "function parity" in out


def build_cfg(design, soc, top):
    text = (soc.cwd.parent / "cfg" / "cfg.vhd").read_text()
    return design({"cfg.vhd": text}, "--top", top)


def test_binding_picks_architecture_generics_and_port_names(design, soc):
    """`for u1 : cell use entity work.cell(slow) generic map (INV => true)` and a
    component whose ports have other names than the entity's."""
    d = build_cfg(design, soc, "cfg_top")
    assert "u1  cell  [INV=true]" in d("tree")
    assert d.sql("SELECT count(*) FROM inst i JOIN sym s ON s.body_id=i.body_id "
                 "WHERE s.name='m' GROUP BY i.path") == [["1"]]  # only u1 is `slow`
    out = d("fanin", "cfg_top.z[1]")
    assert "<- cfg_top.u2.y" in out and "<- cfg_top.d[1]  [primary input]" in out
    assert "in    a  std_logic  <= d(1)" in d("show", "cfg_top.u2")


def test_configuration_as_the_top(design, soc):
    d = build_cfg(design, soc, "cfg")
    assert "indexed 4 instances (3 elaborations) of top cfg_top" in d.build_output


def test_architecture_by_name(design, soc):
    text = (soc.cwd.parent / "cfg" / "cfg.vhd").read_text()
    d = design({"cfg.vhd": text}, "--top", "cell", "--arch", "slow")
    assert d.sql("SELECT count(*) FROM sym WHERE name='m'") == [["1"]]


def test_instantiated_generic_package(design, soc):
    d = build_cfg(design, soc, "cfg_top")
    assert "in d  v_t" in d("outline", "cfg_top")
    assert d.sql("SELECT width FROM sym WHERE rel='d'") == [["8"]]
    assert "data: .d" in d("drivers", "cfg_top.q")
