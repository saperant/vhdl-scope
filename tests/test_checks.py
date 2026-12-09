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


def test_state_machine_in_a_record_register(design):
    from test_trace import TWO_PROCESS

    d = design({"tp.vhd": TWO_PROCESS}, "--top", "tp")
    out = d("fsm")
    assert "tp.r.state  fsm, 3 states (state_t), next state in r_next.state, reset to IDLE" in out
    assert "IDLE -> RUN" in out and "if go = '1'" in out
    assert "RUN -> DONE" in out and "DONE -> IDLE" in out
    assert "never entered" not in out


def test_state_machine_in_one_clocked_process(design):
    d = design({"one.vhd": """
library ieee; use ieee.std_logic_1164.all;
entity one is port (clk, rst, a : in std_logic; y : out std_logic); end entity;
architecture rtl of one is
  type st_t is (S0, S1, S2);
  signal st : st_t;
begin
  process (clk)
  begin
    if rising_edge(clk) then
      if rst = '1' then
        st <= S0;
      elsif st = S0 then
        if a = '1' then st <= S1; end if;
      elsif st = S1 then
        st <= S2;
      else
        st <= S0;
      end if;
    end if;
  end process;
  y <= '1' when st = S2 else '0';
end architecture;
"""}, "--top", "one")
    out = d("fsm")
    assert "one.st  fsm, 3 states (st_t)" in out
    assert "S0 -> S1" in out and "S1 -> S2" in out


LATCH = """
library ieee; use ieee.std_logic_1164.all;
entity l is port (en, a, b : in std_logic; s : in std_logic_vector(1 downto 0);
                  q, ok1, ok2, ok3, half : out std_logic; v : out std_logic_vector(1 downto 0));
end entity;
architecture rtl of l is begin
  p : process (all)
    variable t : std_logic;
  begin
    if en = '1' then q <= a; end if;                   -- a latch
    ok1 <= '0';
    if en = '1' then ok1 <= a; end if;                 -- a default before
    if en = '1' then ok2 <= a; elsif b = '1' then ok2 <= b; else ok2 <= '0'; end if;
    case s is
      when "00" => ok3 <= a; half <= a;
      when "01" => ok3 <= b;
      when others => ok3 <= '0';
    end case;                                          -- half: one alternative only
    if en = '1' then t := a; end if;                   -- a variable: not reported
    v(0) <= a;
    if en = '1' then v(1) <= b; end if;                -- one bit of v
  end process;
end architecture;
"""


def test_latches(design):
    d = design({"l.vhd": LATCH}, "--top", "l")
    out = d("check", "--only", "latch")
    assert "latch: l.q:" in out and "latch: l.half:" in out and "latch: l.v[1]:" in out
    assert "ok" not in out and "l.p.t" not in out
    assert "found: 3 latch" in out or out.count("latch: ") == 3
