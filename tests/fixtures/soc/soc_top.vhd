library ieee;
use ieee.std_logic_1164.all;
use work.soc_pkg.all;

entity soc_top is
  generic (
    N_CHAN   : positive := 4;
    BIG_FIFO : boolean  := false
  );
  port (
    clk_i  : in  std_logic;
    rst_ni : in  std_logic;
    seed_i : in  std_logic_vector(DATA_W - 1 downto 0);
    go_i   : in  std_logic;
    sum_o  : out std_logic_vector(DATA_W - 1 downto 0);
    done_o : out std_logic_vector(N_CHAN - 1 downto 0)
  );
end entity;

architecture rtl of soc_top is
  type data_arr_t is array (0 to N_CHAN - 1) of std_logic_vector(DATA_W - 1 downto 0);
  signal req    : req_t;
  signal data   : data_arr_t;
  signal sum_q  : std_logic_vector(DATA_W - 1 downto 0);
  signal extra  : std_logic_vector(DATA_W - 1 downto 0);
begin
  req.valid <= go_i;
  req.data  <= seed_i;

  gen_chan : for i in 0 to N_CHAN - 1 generate
    u_channel : entity work.channel
      generic map (DEPTH => 2 ** (i mod 2 + 1), WITH_DBG => i = 0)
      port map (
        clk_i  => clk_i,
        rst_ni => rst_ni,
        req_i  => req,
        data_o => data(i),
        done_o => done_o(i)
      );
  end generate;

  gen_big : if BIG_FIFO generate
    u_big : entity work.fifo
      generic map (WIDTH => DATA_W, DEPTH => 64)
      port map (
        clk_i   => clk_i,
        rst_ni  => rst_ni,
        push_i  => go_i,
        pop_i   => go_i,
        data_i  => seed_i,
        data_o  => extra,
        empty_o => open
      );
  else generate
    extra <= (others => '0');
  end generate;

  p_sum : process (clk_i)
  begin
    if rising_edge(clk_i) then
      sum_q <= data(0) xor data(N_CHAN - 1) xor extra;
    end if;
  end process;

  sum_o <= sum_q;
end architecture;
