library ieee;
use ieee.std_logic_1164.all;
use work.soc_pkg.all;

entity channel is
  generic (
    DEPTH    : positive := 2;
    WITH_DBG : boolean  := false
  );
  port (
    clk_i  : in  std_logic;
    rst_ni : in  std_logic;
    req_i  : in  req_t;
    data_o : out std_logic_vector(DATA_W - 1 downto 0);
    done_o : out std_logic
  );
end entity;

architecture rtl of channel is
  -- bound by default binding: the component has the name of the entity
  component fifo is
    generic (
      WIDTH : positive;
      DEPTH : positive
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
  end component;

  signal state_q, state_d : state_t;
  signal empty            : std_logic;
  signal pop              : std_logic;
begin
  u_fifo : fifo
    generic map (WIDTH => DATA_W, DEPTH => DEPTH)
    port map (
      clk_i   => clk_i,
      rst_ni  => rst_ni,
      push_i  => req_i.valid,
      pop_i   => pop,
      data_i  => req_i.data,
      data_o  => data_o,
      empty_o => empty
    );

  p_next : process (all)
  begin
    state_d <= state_q;
    pop     <= '0';
    case state_q is
      when ST_IDLE =>
        if req_i.valid = '1' then
          state_d <= ST_RUN;
        end if;
      when ST_RUN =>
        pop <= '1';
        if empty = '1' then
          state_d <= ST_DONE;
        end if;
      when others =>
        state_d <= ST_IDLE;
    end case;
  end process;

  p_state : process (clk_i, rst_ni)
  begin
    if rst_ni = '0' then
      state_q <= ST_IDLE;
    elsif rising_edge(clk_i) then
      state_q <= state_d;
    end if;
  end process;

  done_o <= '1' when state_q = ST_DONE else '0';

  gen_dbg : if WITH_DBG generate
    signal seen_q : std_logic;
  begin
    p_dbg : process (clk_i)
    begin
      if rising_edge(clk_i) then
        seen_q <= req_i.valid;
      end if;
    end process;
  end generate;
end architecture;
