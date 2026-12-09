library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.zoo_pkg.all;

entity zoo_top is
  generic (N : positive := 3);
  port (
    clk_a   : in  std_logic;
    clk_b   : in  std_logic;
    rst     : in  std_logic;
    sel     : in  std_logic_vector(1 downto 0);
    din     : in  word_t;
    bus_i   : in  bus_t;
    dout    : out word_t;
    wide    : out std_logic_vector(15 downto 0);
    flags   : out std_logic_vector(N - 1 downto 0);
    bus_o   : out bus_t;
    nc      : out std_logic
  );
end entity;

architecture rtl of zoo_top is
  -- bound by default binding
  component zoo_leaf is
    generic (MODE : mode_t; INIT : word_t; NAME : string; STAGE : natural);
    port (clk : in std_logic; rst : in std_logic; d : in word_t; en : in std_logic := '1';
          q : out word_t; flag : out std_logic);
  end component;

  -- no entity of this name: stays unbound
  component mystery is
    port (a : in std_logic; y : out std_logic);
  end component;

  signal stage   : word_arr_t(0 to N);
  signal sync_a  : std_logic;
  signal meta_b  : std_logic;
  signal sync_b  : std_logic;
  signal raw_b   : word_t;
  signal mux     : word_t;
  signal swapped : word_t;
  signal myst    : std_logic;
  signal cnt     : unsigned(3 downto 0);
  alias  low     : std_logic_vector(3 downto 0) is mux(3 downto 0);
  signal acc     : word_t;
begin
  stage(0) <= din;

  g_leaf : for i in 0 to N - 1 generate
    constant FAST : boolean := i = N - 1;
  begin
    g_fast : if FAST generate
      u_leaf : zoo_leaf
        generic map (MODE => M_FAST, INIT => MAGIC, NAME => "fast", STAGE => i)
        port map (clk => clk_a, rst => rst, d => stage(i), en => open,
                  q => stage(i + 1), flag => flags(i));
    else generate
      u_leaf : entity work.zoo_leaf
        generic map (INIT => x"11", STAGE => i)
        port map (clk => clk_a, rst => rst, d => stage(i), q => stage(i + 1), flag => flags(i));
    end generate;
  end generate;

  -- an unbound component: a black box
  u_myst : mystery port map (a => rst, y => myst);

  -- selected and conditional assignments
  with sel select mux <=
    stage(N)        when "00",
    bus_i.data      when "01",
    x"ff"           when others;

  dout <= mux when rst = '0' else (others => '0');

  wide(15 downto 8) <= mux;
  wide(7 downto 4)  <= low;
  wide(3 downto 0)  <= bus_i.addr;

  -- a concurrent procedure call writes its out parameter
  swap(mux, swapped);

  bus_o.addr <= bus_i.addr;
  bus_o.data <= swapped;
  bus_o.we   <= bus_i.we and myst;

  -- a block with its own signal
  b_cnt : block
    signal wrap : std_logic;
  begin
    wrap <= '1' when cnt = 15 else '0';
    p_cnt : process (clk_a, rst)
    begin
      if rst = '1' then
        cnt <= (others => '0');
      elsif rising_edge(clk_a) then
        if wrap = '0' then
          cnt <= cnt + 1;
        end if;
      end if;
    end process;
  end block;

  -- clock domain a: a flop
  p_a : process (clk_a)
  begin
    if rising_edge(clk_a) then
      sync_a <= bus_i.we;
    end if;
  end process;

  -- into clock domain b: two flops in a row, and a bus taken as it is
  p_b : process
  begin
    wait until rising_edge(clk_b);
    meta_b <= sync_a;
    sync_b <= meta_b;
    raw_b  <= stage(1);
  end process;

  -- a variable carried through a loop
  p_acc : process (all)
    variable v : word_t;
  begin
    v := (others => '0');
    for i in 0 to N loop
      v := v xor stage(i);
    end loop;
    acc <= v;
  end process;

  nc <= sync_b and acc(0) and raw_b(0);

  assert N < 8 report "too many stages" severity failure;
end architecture;
