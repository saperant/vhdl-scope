library ieee;
use ieee.std_logic_1164.all;

package zoo_pkg is
  constant W : positive := 8;
  subtype word_t is std_logic_vector(W - 1 downto 0);
  type word_arr_t is array (natural range <>) of word_t;
  type mode_t is (M_OFF, M_SLOW, M_FAST);

  type bus_t is record
    addr : std_logic_vector(3 downto 0);
    data : word_t;
    we   : std_logic;
  end record;

  constant BUS_IDLE : bus_t := (addr => (others => '0'), data => (others => '0'), we => '0');
  constant MAGIC    : word_t := x"a5";

  function parity(v : std_logic_vector) return std_logic;
  procedure swap(signal a : in word_t; signal b : out word_t);
end package;

package body zoo_pkg is
  function parity(v : std_logic_vector) return std_logic is
    variable p : std_logic := '0';
  begin
    for i in v'range loop
      p := p xor v(i);
    end loop;
    return p;
  end function;

  procedure swap(signal a : in word_t; signal b : out word_t) is
  begin
    b <= a(3 downto 0) & a(7 downto 4);
  end procedure;
end package body;
