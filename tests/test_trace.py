"""Drivers, loads, cones and paths, across ports, records and slices."""


def test_fanin_crosses_ports_and_stops_at_registers(soc):
    out = soc("fanin", "soc_top.sum_o")
    assert "<- soc_top.sum_q  [reg]  (soc_top.vhd:65 assign)" in out


def test_path_through_a_record_port_and_a_generate_loop(soc):
    lines = soc("path", "soc_top.seed_i", "soc_top.sum_o").splitlines()
    assert lines[0] == "soc_top.seed_i"
    assert "-> soc_top.req.data  (soc_top.vhd:28 assign)" in lines[1]
    assert any("u_fifo.mem [reg]" in line for line in lines)
    assert any("-> soc_top.data[0]" in line for line in lines)
    assert lines[-2].strip().startswith("-> soc_top.sum_o")


def test_record_field_is_traced_alone(soc):
    out = soc("loads", "soc_top.req.valid")
    assert "u_channel.req_i.valid" in out
    assert "req_i.data" not in out
    out = soc("drivers", "soc_top.req.data")
    assert "soc_top.vhd:28" in out and "soc_top.vhd:27" not in out


def test_generate_index_selects_one_element(soc):
    out = soc("drivers", "soc_top.data[1]")
    assert "soc_top.gen_chan[1].u_channel.data_o" in out
    assert "gen_chan[0]" not in out


def test_slices_and_alias(zoo):
    out = zoo("drivers", "zoo_top.wide[5]")
    assert "zoo_top.vhd:77" in out and "data: .mux[1]" in out  # through the alias `low`
    assert "zoo_top.vhd:76" not in out
    out = zoo("drivers", "zoo_top.wide")
    assert ".bus_i.addr" in out


def test_selected_assignment_has_data_and_control(zoo):
    out = zoo("fanin", "zoo_top.dout", "--depth", "2")
    assert "<- zoo_top.stage[3]" in out
    assert "<- zoo_top.bus_i.data  [primary input]" in out
    assert "<? zoo_top.sel  [primary input]" in out
    assert "<? zoo_top.rst  [primary input]" in out


def test_procedure_call_writes_its_out_parameter(zoo):
    out = zoo("drivers", "zoo_top.swapped")
    assert "swap(mux, swapped);" in out and "data: .mux" in out


def test_black_box_stops_the_trace(zoo):
    assert "of zoo_top.u_myst" in zoo("drivers", "zoo_top.myst")


def test_variable_carries_the_flow(zoo):
    out = zoo("fanin", "zoo_top.acc")
    assert "<- zoo_top.p_acc.v" in out and "<- zoo_top.stage" in out


def test_json_output(soc):
    import json

    data = json.loads(soc("drivers", "--json", "soc_top.sum_q"))
    assert "process" in json.dumps(data) and "soc_top.vhd" in json.dumps(data)


INDIVIDUAL = """
library ieee; use ieee.std_logic_1164.all;
package p is
  type pair_t is record hi : std_logic_vector(3 downto 0); lo : std_logic_vector(3 downto 0); end record;
end package;
library ieee; use ieee.std_logic_1164.all; use work.p.all;
entity leaf is port (v : in std_logic_vector(7 downto 0); r : in pair_t;
                     y : out std_logic_vector(7 downto 0); z : out pair_t); end entity;
architecture rtl of leaf is begin
  y <= v;
  z <= r;
end architecture;
library ieee; use ieee.std_logic_1164.all; use work.p.all;
entity top is port (a, b, c, d : in std_logic_vector(3 downto 0);
                    y : out std_logic_vector(7 downto 0); zh, zl : out std_logic_vector(3 downto 0));
end entity;
architecture rtl of top is begin
  u : entity work.leaf port map (
    v(7 downto 4) => a, v(3 downto 0) => b, r.hi => c, r.lo => d,
    y => y, z.hi => zh, z.lo => zl);
end architecture;
"""


def test_individual_association_of_a_port(design):
    d = design({"t.vhd": INDIVIDUAL}, "--top", "top")
    out = d("drivers", "top.u.v[1]")
    assert "data: top.b[1]" in out and "(a)" not in out
    assert "data: top.a[2]" in d("drivers", "top.u.v[6]")
    out = d("drivers", "top.u.r.lo")
    assert "data: top.d" in out and "top.c" not in out
    assert "drives: top.u.r.hi" in d("loads", "top.c")
    out = d("loads", "top.u.z.hi")
    assert "drives: top.zh" in out and "top.zl" not in out
    assert "in    v  std_logic_vector(7 downto 0)  <= v(7 downto 4) => a, v(3 downto 0) => b" \
        in d("show", "top.u")


TWO_PROCESS = """
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity tp is
  generic (W : positive := 4);
  port (clk, rst, go : in std_logic; d : in std_logic_vector(W - 1 downto 0);
        q : out std_logic_vector(W - 1 downto 0); busy : out std_logic);
end entity;
architecture rtl of tp is
  type state_t is (IDLE, RUN, DONE);
  type reg_t is record
    state : state_t;
    data  : std_logic_vector(W - 1 downto 0);
    cnt   : unsigned(W - 1 downto 0);
  end record;
  signal r, r_next : reg_t;
begin
  p_comb : process (all)
    variable v : reg_t;
    variable n : integer range 0 to 2 ** W - 1;
  begin
    v := r;
    n := to_integer(r.cnt);
    case r.state is
      when IDLE => if go = '1' then v.state := RUN; v.data := d; end if;
      when RUN  => v.cnt := to_unsigned(n + 1, W); if n = 3 then v.state := DONE; end if;
      when DONE => v.state := IDLE;
    end case;
    r_next <= v;
  end process;
  p_seq : process (clk)
  begin
    if rising_edge(clk) then
      r <= r_next;
      if rst = '1' then r.state <= IDLE; end if;
    end if;
  end process;
  q    <= r.data;
  busy <= '1' when r.state /= IDLE else '0';
end architecture;
"""


def test_two_process_record_is_traced_field_by_field(design):
    d = design({"tp.vhd": TWO_PROCESS}, "--top", "tp")
    assert "var reg_t" in d("show", "tp.p_comb.v")
    assert d.sql("SELECT width FROM sym WHERE rel='p_comb.n'") == [["4"]]
    out = d("fanin", "tp.q", "--through-regs")
    assert "<- tp.r_next.data" in out and "<- tp.p_comb.v.data" in out
    assert "<- tp.d  [primary input]" in out
    out = d("fanout", "tp.d", "--through-regs", "--data-only")
    assert "tp.r.data" in out and "tp.q" in out and "busy" not in out
