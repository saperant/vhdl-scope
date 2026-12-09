library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.soc_pkg.all;

entity fifo is
  generic (
    WIDTH : positive := 8;
    DEPTH : positive := 4
  );
  port (
    clk_i   : in  std_logic;
    rst_ni  : in  std_logic;
    push_i  : in  std_logic;
    pop_i   : in  std_logic;
    data_i  : in  std_logic_vector(WIDTH - 1 downto 0);
    data_o  : out std_logic_vector(WIDTH - 1 downto 0);
    empty_o : out std_logic
  );
end entity;

architecture rtl of fifo is
  constant PTR_W : natural := clog2(DEPTH);
  type mem_t is array (0 to DEPTH - 1) of std_logic_vector(WIDTH - 1 downto 0);
  signal mem      : mem_t;
  signal wr_ptr_q : unsigned(PTR_W downto 0);
  signal rd_ptr_q : unsigned(PTR_W downto 0);
begin
  empty_o <= '1' when wr_ptr_q = rd_ptr_q else '0';
  data_o  <= mem(to_integer(rd_ptr_q(PTR_W - 1 downto 0)));

  p_ptr : process (clk_i, rst_ni)
  begin
    if rst_ni = '0' then
      wr_ptr_q <= (others => '0');
      rd_ptr_q <= (others => '0');
    elsif rising_edge(clk_i) then
      if push_i = '1' then
        mem(to_integer(wr_ptr_q(PTR_W - 1 downto 0))) <= data_i;
        wr_ptr_q <= wr_ptr_q + 1;
      end if;
      if pop_i = '1' then
        rd_ptr_q <= rd_ptr_q + 1;
      end if;
    end if;
  end process;
end architecture;
