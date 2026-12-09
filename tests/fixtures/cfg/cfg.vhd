library ieee; use ieee.std_logic_1164.all;
package gp is
  generic (W : positive);
  subtype v_t is std_logic_vector(W - 1 downto 0);
  function rev(x : v_t) return v_t;
end package;
package body gp is
  function rev(x : v_t) return v_t is variable r : v_t; begin
    for i in x'range loop r(i) := x(W - 1 - i); end loop; return r; end function;
end package body;
package gp8 is new work.gp generic map (W => 8);

library ieee; use ieee.std_logic_1164.all;
entity cell is generic (INV : boolean := false); port (a : in std_logic; y : out std_logic); end entity;
architecture fast of cell is begin y <= a; end architecture;
architecture slow of cell is signal m : std_logic; begin m <= a; y <= not m when INV else m; end architecture;

library ieee; use ieee.std_logic_1164.all; use work.gp8.all;
entity cfg_top is port (clk : in std_logic; d : in v_t; q : out v_t; z : out std_logic_vector(2 downto 0)); end entity;
architecture rtl of cfg_top is
  component cell is generic (INV : boolean := false); port (a : in std_logic; y : out std_logic); end component;
  component other is port (i : in std_logic; o : out std_logic); end component;
  for u1 : cell use entity work.cell(slow) generic map (INV => true);
  for u2 : other use entity work.cell(fast) port map (a => i, y => o);
  type mat_t is array (0 to 1, 0 to 2) of std_logic;
  signal mat : mat_t;
  type int_arr is array (natural range <>) of integer range 0 to 15;
  signal ia : int_arr(0 to 3);
  signal cnt : integer range 0 to 9;
begin
  u1 : cell port map (a => d(0), y => z(0));
  u2 : other port map (i => d(1), o => z(1));
  u3 : cell port map (a => d(2), y => z(2));
  q <= rev(d);
  mat(1, 2) <= d(3);
  process (clk) begin
    if rising_edge(clk) then
      ia(cnt mod 4) <= cnt;
      if cnt = 9 then cnt <= 0; else cnt <= cnt + 1; end if;
    end if;
  end process;
  blk : block
    port (bi : in std_logic; bo : out std_logic);
    port map (bi => d(2), bo => open);
  begin
    bo <= bi;
  end block;
end architecture;

configuration cfg of cfg_top is
  for rtl
    for u3 : cell use entity work.cell(fast); end for;
  end for;
end configuration;
