library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.zoo_pkg.all;

entity zoo_leaf is
  generic (
    MODE  : mode_t           := M_SLOW;
    INIT  : word_t           := x"00";
    NAME  : string           := "leaf";
    STAGE : natural range 0 to 3 := 1
  );
  port (
    clk  : in  std_logic;
    rst  : in  std_logic;
    d    : in  word_t;
    en   : in  std_logic := '1';
    q    : out word_t;
    flag : out std_logic
  );
end entity;

architecture rtl of zoo_leaf is
  signal r : word_t;
begin
  -- synchronous reset, the edge written with 'event
  p_reg : process (clk)
  begin
    if clk'event and clk = '1' then
      if rst = '1' then
        r <= INIT;
      elsif en = '1' then
        r <= d;
      end if;
    end if;
  end process;

  g_mode : case MODE generate
    when M_OFF =>
      q <= (others => '0');
    when M_SLOW =>
      q <= r;
    when others =>
      q <= d;
  end generate;

  flag <= parity(r);
end architecture;
