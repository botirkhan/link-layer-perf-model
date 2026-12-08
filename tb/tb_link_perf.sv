// tb_link_perf.sv - performance testbench: two pcie_dll instances back to back.
//
//   source -> A (transmit) -> fwd channel (LAT cycles, TLP corruption) -> B (receive)
//   B ACK/NAK + UpdateFC   -> rev channel (LAT cycles, ACK/NAK loss)   -> A
//
// B's receive side feeds a finite RX buffer (CH header / CD data credits) that
// drains one TLP every DRAIN cycles; freed credits go back to A as UpdateFC.
// A dll_perf_csr block counts link events; the TB turns counting on for cycles
// [WARM, WARM+CYC) with APB writes, then reads every register over APB and
// prints one "PERF_RESULT" line. model/linkmodel.py simulates the same system;
// scripts/run_regression.py compares the two.
//
// All TB logic is synchronous (posedge, non-blocking), so xsim and Verilator
// (--timing) give the same result.
//
// Plusargs: +LAT +CH +CD +DRAIN +LEN (0 = 1,2,3,4 cycling) +BER +DBER (20-bit
// thresholds) +SEED +WARM +CYC
`timescale 1ns/1ps
module tb_link_perf #(
  parameter int RB_DEPTH       = 8,
  parameter int REPLAY_TIMEOUT = 128,
  parameter int ACK_LATENCY    = 6
);
  localparam int NCNT = 13;
  localparam int RING = 64;

  // ---------------- run configuration
  // `if (!$value$plusargs(...)) default` keeps the call's result in use, so no
  // simulator can optimise the plusarg read away (Verilator dropped the
  // `x = $value$plusargs(...)` form when x was never read).
  int unsigned lat, ch, cd, drain, tlen, ber, dber, seed, warm, ncyc;
  initial begin
    if (!$value$plusargs("LAT=%d", lat))     lat   = 4;
    if (!$value$plusargs("CH=%d", ch))       ch    = 127;
    if (!$value$plusargs("CD=%d", cd))       cd    = 2047;
    if (!$value$plusargs("DRAIN=%d", drain)) drain = 1;
    if (!$value$plusargs("LEN=%d", tlen))    tlen  = 4;
    if (!$value$plusargs("BER=%d", ber))     ber   = 0;
    if (!$value$plusargs("DBER=%d", dber))   dber  = 0;
    if (!$value$plusargs("SEED=%d", seed))   seed  = 1;
    if (!$value$plusargs("WARM=%d", warm))   warm  = 2000;
    if (!$value$plusargs("CYC=%d", ncyc))    ncyc  = 20000;
    $display("TB_CONFIG LAT=%0d CH=%0d CD=%0d DRAIN=%0d LEN=%0d BER=%0d DBER=%0d SEED=%0d WARM=%0d CYC=%0d",
             lat, ch, cd, drain, tlen, ber, dber, seed, warm, ncyc);
  end

  function automatic logic [31:0] mix32(input logic [31:0] x);
    logic [31:0] y;
    y = x * 32'h9E37_79B1;
    y = y ^ (y >> 16);
    y = y * 32'h85EB_CA6B;
    y = y ^ (y >> 13);
    y = y * 32'hC2B2_AE35;
    y = y ^ (y >> 16);
    return y;
  endfunction

  // ---------------- clock / reset
  logic clk = 1'b0;
  logic rst_n = 1'b1;
  always #5 clk = ~clk;
  initial begin
    #1  rst_n = 1'b0;          // explicit negedge so async resets fire in every simulator
    #21 rst_n = 1'b1;          // released between edges (t=22)
  end

  logic [31:0] cyc;            // cycle index since reset release (cycle 0 = first edge)

  // ---------------- A: transmitter side
  logic         a_tx_ready, a_lt_valid;
  logic [11:0]  a_lt_seq;
  logic [31:0]  a_lt_hdr, a_lt_lcrc;
  logic [127:0] a_lt_data;
  logic         a_di_valid;
  logic [1:0]   a_di_type;
  logic [11:0]  a_di_seq;
  logic [7:0]   a_di_hfc;
  logic [11:0]  a_di_dfc;
  logic         a_fc_init, a_st_start, a_st_tmo, a_st_roll, a_st_derr, a_st_bad;
  logic         a_do_valid, a_rx_valid;
  logic [1:0]   a_do_type;
  logic [11:0]  a_do_seq;
  logic [31:0]  a_rx_hdr;
  logic [127:0] a_rx_data;

  logic [29:0]  src_idx;
  wire  [2:0]   src_len = (tlen == 0) ? (3'(src_idx[1:0]) + 3'd1) : 3'(tlen);
  wire  [31:0]  src_hdr = {src_idx, 2'(src_len - 3'd1)};
  wire  [127:0] src_data = {4{2'b00, src_idx}};

  pcie_dll #(.RB_DEPTH(RB_DEPTH), .REPLAY_TIMEOUT(REPLAY_TIMEOUT), .ACK_LATENCY(ACK_LATENCY)) u_a (
    .clk, .rst_n,
    .tl_tx_valid(1'b1), .tl_tx_ready(a_tx_ready), .tl_tx_hdr(src_hdr), .tl_tx_data(src_data),
    .lt_valid(a_lt_valid), .lt_ready(1'b1), .lt_seq(a_lt_seq), .lt_hdr(a_lt_hdr),
    .lt_data(a_lt_data), .lt_lcrc(a_lt_lcrc),
    .di_valid(a_di_valid), .di_type(a_di_type), .di_seq(a_di_seq),
    .di_hdr_fc(a_di_hfc), .di_data_fc(a_di_dfc),
    .lr_valid(1'b0), .lr_seq('0), .lr_hdr('0), .lr_data('0), .lr_lcrc('0),
    .do_valid(a_do_valid), .do_type(a_do_type), .do_seq(a_do_seq),
    .tl_rx_valid(a_rx_valid), .tl_rx_hdr(a_rx_hdr), .tl_rx_data(a_rx_data),
    .fc_init_done(a_fc_init), .stat_replay_start(a_st_start), .stat_replay_timeout(a_st_tmo),
    .stat_replay_rollover(a_st_roll), .stat_dllp_err(a_st_derr), .stat_rx_bad_lcrc(a_st_bad)
  );

  // ---------------- B: receiver side
  logic         b_lr_valid;
  logic [11:0]  b_lr_seq;
  logic [31:0]  b_lr_hdr, b_lr_lcrc;
  logic [127:0] b_lr_data;
  logic         b_do_valid, b_rx_valid;
  logic [1:0]   b_do_type;
  logic [11:0]  b_do_seq;
  logic [31:0]  b_rx_hdr;
  logic [127:0] b_rx_data;
  logic         b_tx_ready, b_lt_valid, b_fc_init, b_st_start, b_st_tmo, b_st_roll, b_st_derr, b_st_bad;
  logic [11:0]  b_lt_seq;
  logic [31:0]  b_lt_hdr, b_lt_lcrc;
  logic [127:0] b_lt_data;

  pcie_dll #(.RB_DEPTH(RB_DEPTH), .REPLAY_TIMEOUT(REPLAY_TIMEOUT), .ACK_LATENCY(ACK_LATENCY)) u_b (
    .clk, .rst_n,
    .tl_tx_valid(1'b0), .tl_tx_ready(b_tx_ready), .tl_tx_hdr('0), .tl_tx_data('0),
    .lt_valid(b_lt_valid), .lt_ready(1'b1), .lt_seq(b_lt_seq), .lt_hdr(b_lt_hdr),
    .lt_data(b_lt_data), .lt_lcrc(b_lt_lcrc),
    .di_valid(1'b0), .di_type('0), .di_seq('0), .di_hdr_fc('0), .di_data_fc('0),
    .lr_valid(b_lr_valid), .lr_seq(b_lr_seq), .lr_hdr(b_lr_hdr), .lr_data(b_lr_data), .lr_lcrc(b_lr_lcrc),
    .do_valid(b_do_valid), .do_type(b_do_type), .do_seq(b_do_seq),
    .tl_rx_valid(b_rx_valid), .tl_rx_hdr(b_rx_hdr), .tl_rx_data(b_rx_data),
    .fc_init_done(b_fc_init), .stat_replay_start(b_st_start), .stat_replay_timeout(b_st_tmo),
    .stat_replay_rollover(b_st_roll), .stat_dllp_err(b_st_derr), .stat_rx_bad_lcrc(b_st_bad)
  );

  // ---------------- channels: delay lines written at slot cyc, read at slot cyc-LAT
  logic         f_v   [RING];
  logic [11:0]  f_seq [RING];
  logic [31:0]  f_hdr [RING];
  logic [127:0] f_data[RING];
  logic [31:0]  f_lcrc[RING];
  logic         r_v   [RING];
  logic [1:0]   r_type[RING];
  logic [11:0]  r_seq [RING];
  logic [7:0]   r_hfc [RING];
  logic [11:0]  r_dfc [RING];

  wire [5:0] wslot = cyc[5:0];
  wire [5:0] rslot = 6'(cyc - lat);

  assign b_lr_valid = f_v[rslot];
  assign b_lr_seq   = f_seq[rslot];
  assign b_lr_hdr   = f_hdr[rslot];
  assign b_lr_data  = f_data[rslot];
  assign b_lr_lcrc  = f_lcrc[rslot];
  assign a_di_valid = r_v[rslot];
  assign a_di_type  = r_type[rslot];
  assign a_di_seq   = r_seq[rslot];
  assign a_di_hfc   = r_hfc[rslot];
  assign a_di_dfc   = r_dfc[rslot];

  // ---------------- B-side RX buffer, credit return, DLLP mux
  logic [2:0]   q_len [256];
  logic [7:0]   q_rd, q_wr;
  logic [8:0]   q_cnt, q_max;
  logic [12:0]  q_dw;
  logic [7:0]   adv_h;
  logic [11:0]  adv_d;
  logic         fc_pend;
  logic [31:0]  drain_cnt;
  logic [31:0]  k_fwd, k_rev;
  logic [31:0]  acc_time [4096];
  logic [29:0]  exp_idx;
  logic [63:0]  lat_sum;
  logic [31:0]  lat_max, rx_overflow, order_err;

  wire        win      = (cyc >= warm) && (cyc < warm + ncyc);
  wire        pop      = (q_cnt != 0) && (drain_cnt == 0);
  wire [2:0]  pop_len  = q_len[q_rd];
  wire [2:0]  push_len = 3'(b_rx_hdr[1:0]) + 3'd1;
  wire        fc_send  = fc_pend && !b_do_valid;
  wire        f_corrupt = (mix32({k_fwd[30:0], 1'b0} ^ seed) & 32'hF_FFFF) < ber;
  wire        r_drop    = (mix32({k_rev[30:0], 1'b1} ^ seed) & 32'hF_FFFF) < dber;
  wire [29:0] rx_idx   = b_rx_hdr[31:2];
  wire [31:0] rx_lat   = cyc - acc_time[rx_idx[11:0]];
  wire [8:0]  q_cnt_n  = q_cnt - 9'(pop) + 9'(b_rx_valid);
  wire [12:0] q_dw_n   = q_dw - (pop ? 13'(pop_len) : 13'd0) + (b_rx_valid ? 13'(push_len) : 13'd0);

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      cyc         <= '0;
      src_idx     <= '0;
      q_rd        <= '0;
      q_wr        <= '0;
      q_cnt       <= '0;
      q_max       <= '0;
      q_dw        <= '0;
      adv_h       <= '0;   // loaded from plusargs below on the first edge
      adv_d       <= '0;
      fc_pend     <= 1'b1;
      drain_cnt   <= '0;
      k_fwd       <= '0;
      k_rev       <= '0;
      exp_idx     <= '0;
      lat_sum     <= '0;
      lat_max     <= '0;
      rx_overflow <= '0;
      order_err   <= '0;
      for (int i = 0; i < RING; i++) begin
        f_v[i] <= 1'b0; f_seq[i] <= '0; f_hdr[i] <= '0; f_data[i] <= '0; f_lcrc[i] <= '0;
        r_v[i] <= 1'b0; r_type[i] <= '0; r_seq[i] <= '0; r_hfc[i] <= '0; r_dfc[i] <= '0;
      end
    end else begin
      cyc <= cyc + 1;

      // source: new TLP index on every accept, remember the accept cycle
      if (a_tx_ready) begin
        acc_time[src_idx[11:0]] <= cyc;
        src_idx <= src_idx + 30'd1;
      end

      // delivery order + latency
      if (b_rx_valid) begin
        if (rx_idx != exp_idx) order_err <= order_err + 1;
        exp_idx <= exp_idx + 30'd1;
        if (win) begin
          lat_sum <= lat_sum + 64'(rx_lat);
          if (rx_lat > lat_max) lat_max <= rx_lat;
        end
      end

      // RX buffer: pop (drain), push (delivered TLP), overflow check
      if (pop) begin
        q_rd      <= q_rd + 8'd1;
        drain_cnt <= drain - 1;
      end else if (drain_cnt > 0) begin
        drain_cnt <= drain_cnt - 1;
      end
      if (b_rx_valid) begin
        q_len[q_wr] <= push_len;
        q_wr        <= q_wr + 8'd1;
      end
      q_cnt <= q_cnt_n;
      q_dw  <= q_dw_n;
      if (q_cnt_n > q_max) q_max <= q_cnt_n;
      if (b_rx_valid && (q_cnt_n > 9'(ch) || q_dw_n > 13'(cd))) rx_overflow <= rx_overflow + 1;

      // credit limits: initial value on cycle 0 (plusargs are read by then), then +freed
      if (cyc == 0) begin
        adv_h <= 8'(ch);
        adv_d <= 12'(cd);
      end else if (pop) begin
        adv_h <= adv_h + 8'd1;
        adv_d <= adv_d + 12'(pop_len);
      end
      fc_pend <= (fc_pend && !fc_send) || pop;

      // reverse channel: ACK/NAK has priority, else UpdateFC
      if (b_do_valid) begin
        k_rev <= k_rev + 1;
        r_v[wslot] <= !r_drop; r_type[wslot] <= b_do_type; r_seq[wslot] <= b_do_seq;
        r_hfc[wslot] <= '0;    r_dfc[wslot] <= '0;
      end else if (fc_send) begin
        r_v[wslot] <= 1'b1;    r_type[wslot] <= 2'd2;      r_seq[wslot] <= '0;
        r_hfc[wslot] <= (cyc == 0) ? 8'(ch) : adv_h;
        r_dfc[wslot] <= (cyc == 0) ? 12'(cd) : adv_d;
      end else begin
        r_v[wslot] <= 1'b0;
      end

      // forward channel: corrupt the LCRC of selected beats
      if (a_lt_valid) begin
        k_fwd <= k_fwd + 1;
        f_v[wslot] <= 1'b1; f_seq[wslot] <= a_lt_seq; f_hdr[wslot] <= a_lt_hdr;
        f_data[wslot] <= a_lt_data; f_lcrc[wslot] <= a_lt_lcrc ^ {31'd0, f_corrupt};
      end else begin
        f_v[wslot] <= 1'b0;
      end
    end
  end

  // ---------------- performance counters (order = model.linkmodel.COUNTERS)
  wire [3*NCNT-1:0] inc = {
    3'(1),                                   // 12 cycles
    3'(!a_tx_ready),                         // 11 tx_stall
    b_rx_valid ? push_len : 3'd0,            // 10 rx_dw
    3'(b_do_valid && b_do_type == 2'd0),     //  9 ack_sent
    3'(b_do_valid && b_do_type == 2'd1),     //  8 nak_sent
    3'(b_st_bad),                            //  7 rx_bad_lcrc
    3'(b_rx_valid),                          //  6 rx_good
    3'(a_st_derr),                           //  5 dllp_err
    3'(a_st_roll),                           //  4 rollover
    3'(a_st_start && a_st_tmo),              //  3 replay_tmo
    3'(a_st_start && !a_st_tmo),             //  2 replay_nak
    3'(a_lt_valid),                          //  1 tx_beats
    3'(a_tx_ready)                           //  0 tx_new (source is always valid)
  };

  logic        psel, penable, pwrite, pready, pslverr;
  logic [7:0]  paddr;
  logic [31:0] pwdata, prdata;

  dll_perf_csr #(.NCNT(NCNT), .RB_DEPTH(RB_DEPTH), .REPLAY_TIMEOUT(REPLAY_TIMEOUT),
                 .ACK_LATENCY(ACK_LATENCY)) u_csr (
    .clk, .rst_n, .psel, .penable, .pwrite, .paddr, .pwdata, .prdata, .pready, .pslverr, .inc
  );

  // APB master: CTRL=1 written in cycles warm-2/warm-1 (counting from cycle
  // warm), CTRL=0 in cycles end-2/end-1, then reads of every register.
  localparam int NRD = 3 + NCNT;
  wire [31:0] t_end = warm + ncyc;
  wire [31:0] rd_rel = cyc - (t_end + 1);
  wire        in_rd = (cyc > t_end) && (rd_rel < 2 * NRD);
  wire [4:0]  rd_i = 5'(rd_rel >> 1);
  always_comb begin
    psel = 1'b0; penable = 1'b0; pwrite = 1'b0; paddr = '0; pwdata = '0;
    if (cyc == warm - 2 || cyc == warm - 1 || cyc == t_end - 2 || cyc == t_end - 1) begin
      psel = 1'b1; pwrite = 1'b1; paddr = 8'h08;
      penable = (cyc == warm - 1 || cyc == t_end - 1);
      pwdata = (cyc < t_end - 2) ? 32'd1 : 32'd0;
    end else if (in_rd) begin
      psel = 1'b1; penable = rd_rel[0];
      paddr = (rd_i < 3) ? 8'(4 * rd_i) : 8'(8'h10 + 4 * (rd_i - 3));
    end
  end

  logic [31:0] rd_val [NRD];
  always_ff @(posedge clk) begin
    if (rst_n && in_rd && penable) rd_val[rd_i] <= prdata;
    if (rst_n && cyc == t_end + 2 + 2 * NRD) begin
      $display("PERF_RESULT id=%0h cfg=%0h ctrl=%0d tx_new=%0d tx_beats=%0d replay_nak=%0d replay_tmo=%0d rollover=%0d dllp_err=%0d rx_good=%0d rx_bad_lcrc=%0d nak_sent=%0d ack_sent=%0d rx_dw=%0d tx_stall=%0d cycles=%0d lat_sum=%0d lat_max=%0d rx_overflow=%0d order_err=%0d q_max=%0d cfg_lat=%0d cfg_ch=%0d cfg_cd=%0d cfg_drain=%0d cfg_len=%0d cfg_ber=%0d cfg_dber=%0d cfg_seed=%0d cfg_warm=%0d cfg_cyc=%0d",
               rd_val[0], rd_val[1], rd_val[2], rd_val[3], rd_val[4], rd_val[5], rd_val[6], rd_val[7],
               rd_val[8], rd_val[9], rd_val[10], rd_val[11], rd_val[12], rd_val[13], rd_val[14], rd_val[15],
               lat_sum, lat_max, rx_overflow, order_err, q_max,
               lat, ch, cd, drain, tlen, ber, dber, seed, warm, ncyc);
      $finish;
    end
  end
endmodule
