library ieee;
use ieee.std_logic_1164.all;

package soc_pkg is
  constant DATA_W : positive := 8;

  type state_t is (ST_IDLE, ST_RUN, ST_DONE);

  type req_t is record
    valid : std_logic;
    data  : std_logic_vector(DATA_W - 1 downto 0);
  end record;

  function clog2(n : positive) return natural;
end package;

package body soc_pkg is
  function clog2(n : positive) return natural is
    variable r : natural := 0;
    variable v : natural := n - 1;
  begin
    while v > 0 loop
      r := r + 1;
      v := v / 2;
    end loop;
    return r;
  end function;
end package body;
