"""Registers, clock domains, findings and state machines."""


def test_registers_with_clock_and_asynchronous_reset(soc):
    out = soc("regs", "soc_top.gen_chan[0].u_channel")
    assert ("state_q  flop x2  @(edge clk_i or rst_ni)  clock: soc_top.gen_chan[0].u_channel.clk_i"
            "  async reset: soc_top.gen_chan[0].u_channel.rst_ni") in out
    assert "gen_dbg.seen_q  flop x1  @(edge clk_i)  clock:" in out


def test_event_attribute_is_a_clock_and_its_level_test_is_not_a_reset(zoo):
    out = zoo("regs", "zoo_top.g_leaf[0].g_fast.u_leaf")
    assert "u_leaf.r  flop x8  @(edge clk)  clock: zoo_top.g_leaf[0].g_fast.u_leaf.clk" in out
    assert "async reset" not in out


def test_wait_until_edge_makes_registers(zoo):
    out = zoo("regs", "zoo_top")
    assert "zoo_top.meta_b  flop x1  @(edge clk_b)  clock: zoo_top.clk_b" in out
    assert "zoo_top.cnt  flop x4  @(edge clk_a or rst)  clock: zoo_top.clk_a  async reset: zoo_top.rst" in out


def test_clock_domain_crossings(zoo):
    out = zoo("cdc")
    assert "zoo_top.meta_b  <- zoo_top.sync_a  [sync]  clock zoo_top.clk_a -> zoo_top.clk_b" in out
    assert "zoo_top.raw_b  <- zoo_top.g_leaf[0].g_fast.u_leaf.r via .stage[1]  [1-flop]" in out
    assert "(no clock domain crossing" in zoo("cdc", "zoo_top.g_leaf[0].g_fast.u_leaf")


def test_state_machine(soc):
    out = soc("fsm", "soc_top.gen_chan[0].u_channel")
    assert "state_q  fsm, 3 states (state_t), next state in state_d, reset to ST_IDLE" in out
    assert "ST_IDLE -> ST_RUN             if req_i.valid = '1'  (channel.vhd:60)" in out
    assert "ST_DONE (default) -> ST_IDLE  (channel.vhd:68)" in out


def test_findings(soc):
    out = soc("check")
    assert "unread: soc_top.gen_chan[0].u_channel.gen_dbg.seen_q: driven but never read" in out
    assert "noreset: soc_top.sum_q" in out
    assert "0 loop, 0 multidriven, 0 undriven, 0 floating" in out


def test_variable_updated_in_sequence_is_not_a_loop(zoo):
    assert "loop" not in zoo("check", "--only", "loop").split("found:")[0]


def test_multiple_drivers_and_undriven(design):
    d = design({"m.vhd": """
library ieee; use ieee.std_logic_1164.all;
entity m is port (a, b : in std_logic; y, z : out std_logic); end entity;
architecture rtl of m is
  signal s, t : std_logic;
begin
  p1 : process (all) begin s <= a; end process;
  p2 : process (all) begin s <= b; end process;
  y <= s;
  z <= t;
end architecture;
"""}, "--top", "m")
    out = d("check")
    assert "multidriven: m.s" in out
    assert "undriven: m.t" in out
