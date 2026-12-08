// pcie_dll.sv - simplified PCIe-style Data Link Layer (one lane, one TLP per beat).
//
// Transmit side
//   * every TLP from the transaction layer gets a 12-bit sequence number
//     (NEXT_TRANSMIT_SEQ) and a 32-bit LCRC over {seq, header, payload}
//   * a copy goes into an RB_DEPTH-entry replay buffer until it is ACKed
//   * ACK/NAK DLLPs purge every entry up to AckNak_Seq_Num; a NAK then replays
//     everything still in the buffer, oldest first
//   * the replay timer runs while the buffer is non-empty and no replay is in
//     progress; it resets on every ACK/NAK that acknowledges something, and a
//     replay starts when it reaches REPLAY_TIMEOUT
//   * REPLAY_NUM counts replays without forward progress; the 4th one in a
//     row raises stat_replay_rollover (where a real port would retrain)
//   * credit-based flow control: a TLP needs 1 header credit and LEN data
//     credits (1 per DW). Limits come from UpdateFC DLLPs (the first one is
//     InitFC); the PCIe gate (CL - (CC + need)) mod 2^N <= 2^(N-1) is used
//     with 8-bit header and 12-bit data counters
// Receive side
//   * checks LCRC and sequence number (NEXT_RCV_SEQ)
//   * good, in-order TLP -> delivered to the transaction layer, ACK scheduled
//   * duplicate (seq behind) -> dropped, ACK scheduled
//   * bad LCRC or seq ahead -> dropped, NAK sent unless one is already
//     outstanding (NAK_SCHEDULED)
//   * ACKs are coalesced: one ACK(NEXT_RCV_SEQ-1) is sent ACK_LATENCY cycles
//     after the first TLP that needed one. NAK has priority on the DLLP port.
//   * receive credits are advertised as infinite (TL RX has no back-pressure)
//
// Injected bugs for mutation testing (compile with +define+BUG_xxx):
//   BUG_LCRC_NO_SEQ       TX LCRC computed without the sequence number
//   BUG_REPLAY_SKIP       replay starts one entry after the oldest unACKed TLP
//   BUG_PURGE_OFF_BY_ONE  an ACK purges one entry fewer than it acknowledges
//   BUG_TIMER_NO_RESET    replay timer not reset by an ACK that makes progress
//   BUG_NAK_IGNORED       NAK purges the buffer but does not start a replay
//   BUG_CREDIT_OFF_BY_ONE data-credit gate allows a TLP one DW over the limit
//   BUG_RX_LCRC_IGNORED   receiver does not check the LCRC
//   BUG_RX_DUP_DELIVER    receiver delivers duplicate (already received) TLPs
`timescale 1ns/1ps
module pcie_dll #(
  parameter int RB_DEPTH       = 8,
  parameter int REPLAY_TIMEOUT = 128,
  parameter int ACK_LATENCY    = 6
) (
  input  logic         clk,
  input  logic         rst_n,
  // transaction layer -> DLL (transmit)
  input  logic         tl_tx_valid,
  output logic         tl_tx_ready,
  input  logic [31:0]  tl_tx_hdr,      // [1:0] = LEN-1 (1..4 DW)
  input  logic [127:0] tl_tx_data,
  // DLL -> link: TLPs
  output logic         lt_valid,
  input  logic         lt_ready,
  output logic [11:0]  lt_seq,
  output logic [31:0]  lt_hdr,
  output logic [127:0] lt_data,
  output logic [31:0]  lt_lcrc,
  // link -> DLL: DLLPs (always accepted)
  input  logic         di_valid,
  input  logic [1:0]   di_type,        // 0 ACK, 1 NAK, 2 UpdateFC
  input  logic [11:0]  di_seq,
  input  logic [7:0]   di_hdr_fc,
  input  logic [11:0]  di_data_fc,
  // link -> DLL: TLPs (always accepted)
  input  logic         lr_valid,
  input  logic [11:0]  lr_seq,
  input  logic [31:0]  lr_hdr,
  input  logic [127:0] lr_data,
  input  logic [31:0]  lr_lcrc,
  // DLL -> link: DLLPs
  output logic         do_valid,
  output logic [1:0]   do_type,
  output logic [11:0]  do_seq,
  // DLL -> transaction layer (receive)
  output logic         tl_rx_valid,
  output logic [31:0]  tl_rx_hdr,
  output logic [127:0] tl_rx_data,
  // status
  output logic         fc_init_done,
  output logic         stat_replay_start,    // pulse: a replay was started
  output logic         stat_replay_timeout,  // with stat_replay_start: 1 = timer, 0 = NAK
  output logic         stat_replay_rollover, // pulse: REPLAY_NUM rolled over
  output logic         stat_dllp_err,        // pulse: ACK/NAK seq outside the window, ignored
  output logic         stat_rx_bad_lcrc      // pulse: received TLP failed the LCRC check
);
  localparam int PW = $clog2(RB_DEPTH);
  localparam int TW = $clog2(REPLAY_TIMEOUT + 1);
  localparam logic [1:0] DLLP_ACK = 2'd0, DLLP_NAK = 2'd1, DLLP_UPDFC = 2'd2;

  // CRC-32 (poly 0x04C11DB7, init all-ones, MSB first, inverted) over
  // {4'b0, seq[11:0], hdr[31:0], data[127:0]} = 176 bits
  function automatic logic [31:0] lcrc32(input logic [11:0] seq, input logic [31:0] hdr,
                                         input logic [127:0] data);
    logic [175:0] v;
    logic [31:0]  c;
    v = {4'h0, seq, hdr, data};
    c = 32'hFFFF_FFFF;
    for (int i = 175; i >= 0; i--) begin
      if (c[31] ^ v[i]) c = {c[30:0], 1'b0} ^ 32'h04C1_1DB7;
      else              c = {c[30:0], 1'b0};
    end
    return ~c;
  endfunction

  // =====================================================================
  // Transmit side
  // =====================================================================
  logic [31:0]  rb_hdr  [RB_DEPTH];
  logic [127:0] rb_data [RB_DEPTH];
  logic [11:0]  rb_seq  [RB_DEPTH];
  logic [PW:0]  rd_ptr, wr_ptr, rp_ptr;   // oldest entry, next free, next to replay
  logic [11:0]  nts, ackd;                // NEXT_TRANSMIT_SEQ, ACKD_SEQ
  logic         replaying;
  logic [TW-1:0] timer;
  logic [1:0]   replay_num;
  logic [7:0]   cl_h, cc_h;               // header credit limit / consumed
  logic [11:0]  cl_d, cc_d;               // data credit limit / consumed

  wire [PW:0]  count    = wr_ptr - rd_ptr;
  wire         rb_full  = (count == (PW+1)'(RB_DEPTH));
  wire         out_free = !lt_valid || lt_ready;

  // ---- credit gate
  wire [11:0]  tx_len  = {10'd0, tl_tx_hdr[1:0]} + 12'd1;
  wire [7:0]   h_room  = cl_h - cc_h - 8'd1;
`ifdef BUG_CREDIT_OFF_BY_ONE
  wire [11:0]  d_room  = cl_d - cc_d - tx_len + 12'd1;
`else
  wire [11:0]  d_room  = cl_d - cc_d - tx_len;
`endif
  wire         credit_ok = fc_init_done && (h_room <= 8'd128) && (d_room <= 12'd2048);

  // ---- ACK/NAK decode
  wire         is_acknak   = di_valid && (di_type == DLLP_ACK || di_type == DLLP_NAK);
  wire         is_nak      = di_valid && (di_type == DLLP_NAK);
  wire [11:0]  dist_s      = di_seq - ackd;              // TLPs this DLLP acknowledges
  wire [11:0]  outstanding = nts - 12'd1 - ackd;         // TLPs not yet acknowledged
  wire         seq_ok      = is_acknak && (dist_s <= outstanding);
  wire         progress    = seq_ok && (dist_s != 12'd0);
`ifdef BUG_PURGE_OFF_BY_ONE
  wire [PW:0]  purge_n     = progress ? dist_s[PW:0] - (PW+1)'(1) : '0;
`else
  wire [PW:0]  purge_n     = progress ? dist_s[PW:0] : '0;
`endif
  wire [PW:0]  rd_ptr_n    = rd_ptr + purge_n;
  wire [PW:0]  remain      = wr_ptr - rd_ptr_n;
`ifdef BUG_NAK_IGNORED
  wire         nak_replay  = 1'b0;
`else
  wire         nak_replay  = seq_ok && is_nak && (remain != '0);
`endif
  wire         timer_expire = !replaying && (count != '0) && (timer == TW'(REPLAY_TIMEOUT)) && !progress;
  wire         replay_start = nak_replay || timer_expire;

  // replay pointer after this cycle's purge (entries purged mid-replay are skipped)
  wire [PW:0]  rp_off      = rp_ptr - rd_ptr_n;
  wire [PW:0]  rp_eff      = (rp_off > remain) ? rd_ptr_n : rp_ptr;
`ifdef BUG_REPLAY_SKIP
  wire [PW:0]  rp_start    = rd_ptr_n + (PW+1)'(1);
`else
  wire [PW:0]  rp_start    = rd_ptr_n;
`endif

  wire         tx_accept   = tl_tx_valid && tl_tx_ready;
  wire         replay_load = replaying && !replay_start && out_free && (rp_eff != wr_ptr);
  wire [PW-1:0] rp_idx     = rp_eff[PW-1:0];

  assign tl_tx_ready = out_free && !replaying && !rb_full && credit_ok;

  // LCRC of the beat being loaded into the output register
  logic [11:0]  ld_seq;
  logic [31:0]  ld_hdr;
  logic [127:0] ld_data;
  always_comb begin
    if (tx_accept) begin
      ld_seq = nts;              ld_hdr = tl_tx_hdr;      ld_data = tl_tx_data;
    end else begin
      ld_seq = rb_seq[rp_idx];   ld_hdr = rb_hdr[rp_idx]; ld_data = rb_data[rp_idx];
    end
  end
`ifdef BUG_LCRC_NO_SEQ
  wire [31:0] ld_lcrc = lcrc32(12'd0, ld_hdr, ld_data);
`else
  wire [31:0] ld_lcrc = lcrc32(ld_seq, ld_hdr, ld_data);
`endif

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      lt_valid  <= 1'b0;
      lt_seq    <= '0;
      lt_hdr    <= '0;
      lt_data   <= '0;
      lt_lcrc   <= '0;
      rd_ptr    <= '0;
      wr_ptr    <= '0;
      rp_ptr    <= '0;
      nts       <= 12'd0;
      ackd      <= 12'hFFF;
      replaying <= 1'b0;
      cc_h      <= '0;
      cc_d      <= '0;
    end else begin
      // output register
      if (lt_valid && lt_ready) lt_valid <= 1'b0;
      if (tx_accept || replay_load) begin
        lt_valid <= 1'b1;
        lt_seq   <= ld_seq;
        lt_hdr   <= ld_hdr;
        lt_data  <= ld_data;
        lt_lcrc  <= ld_lcrc;
      end

      // new TLP: store in replay buffer, consume credits
      if (tx_accept) begin
        rb_hdr [wr_ptr[PW-1:0]] <= tl_tx_hdr;
        rb_data[wr_ptr[PW-1:0]] <= tl_tx_data;
        rb_seq [wr_ptr[PW-1:0]] <= nts;
        wr_ptr <= wr_ptr + (PW+1)'(1);
        nts    <= nts + 12'd1;
        cc_h   <= cc_h + 8'd1;
        cc_d   <= cc_d + tx_len;
      end

      // ACK/NAK purge
      if (seq_ok) begin
        rd_ptr <= rd_ptr_n;
        ackd   <= di_seq;
      end

      // replay control
      if (replay_start) begin
        replaying <= 1'b1;
        rp_ptr    <= rp_start;
      end else if (replaying) begin
        if (replay_load)            rp_ptr <= rp_eff + (PW+1)'(1);
        else                        rp_ptr <= rp_eff;
        if (rp_eff == wr_ptr)       replaying <= 1'b0;
      end
    end
  end

  // replay timer and REPLAY_NUM
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      timer                <= '0;
      replay_num           <= 2'd0;
      stat_replay_start    <= 1'b0;
      stat_replay_timeout  <= 1'b0;
      stat_replay_rollover <= 1'b0;
      stat_dllp_err        <= 1'b0;
    end else begin
      stat_replay_start    <= replay_start;
      stat_replay_timeout  <= replay_start && !nak_replay;
      stat_replay_rollover <= 1'b0;
      stat_dllp_err        <= is_acknak && !seq_ok;

`ifdef BUG_TIMER_NO_RESET
      if (count == '0 || replay_start || replaying)
`else
      if (count == '0 || replay_start || replaying || progress)
`endif
        timer <= '0;
      else if (timer != TW'(REPLAY_TIMEOUT))
        timer <= timer + TW'(1);

      begin
        logic [1:0] rn;
        rn = progress ? 2'd0 : replay_num;
        if (replay_start) begin
          if (rn == 2'd3) stat_replay_rollover <= 1'b1;
          rn = rn + 2'd1;
        end
        replay_num <= rn;
      end
    end
  end

  // flow-control limits from UpdateFC
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      cl_h         <= '0;
      cl_d         <= '0;
      fc_init_done <= 1'b0;
    end else if (di_valid && di_type == DLLP_UPDFC) begin
      cl_h         <= di_hdr_fc;
      cl_d         <= di_data_fc;
      fc_init_done <= 1'b1;
    end
  end

  // =====================================================================
  // Receive side
  // =====================================================================
  logic [11:0] nrs;          // NEXT_RCV_SEQ
  logic        nak_sched;
  logic        ack_pend;
  logic [7:0]  ack_tmr;

  wire [31:0] rx_crc    = lcrc32(lr_seq, lr_hdr, lr_data);
`ifdef BUG_RX_LCRC_IGNORED
  wire        rx_crc_ok = 1'b1;
`else
  wire        rx_crc_ok = (rx_crc == lr_lcrc);
`endif
  wire [11:0] rx_dist   = lr_seq - nrs;               // 0 = expected, 2048..4095 = behind
`ifdef BUG_RX_DUP_DELIVER
  wire        rx_good   = lr_valid && rx_crc_ok && (rx_dist == 12'd0 || rx_dist[11]);
  wire        rx_dup    = 1'b0;
`else
  wire        rx_good   = lr_valid && rx_crc_ok && (rx_dist == 12'd0);
  wire        rx_dup    = lr_valid && rx_crc_ok && rx_dist[11];
`endif
  wire        rx_bad    = lr_valid && (!rx_crc_ok || (rx_dist != 12'd0 && !rx_dist[11]));
  wire        send_nak  = rx_bad && !nak_sched;
  wire        send_ack  = !send_nak && ack_pend && (ack_tmr >= 8'(ACK_LATENCY));

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      nrs              <= 12'd0;
      nak_sched        <= 1'b0;
      ack_pend         <= 1'b0;
      ack_tmr          <= '0;
      do_valid         <= 1'b0;
      do_type          <= DLLP_ACK;
      do_seq           <= '0;
      tl_rx_valid      <= 1'b0;
      tl_rx_hdr        <= '0;
      tl_rx_data       <= '0;
      stat_rx_bad_lcrc <= 1'b0;
    end else begin
      tl_rx_valid      <= rx_good;
      stat_rx_bad_lcrc <= lr_valid && !rx_crc_ok;
      if (rx_good) begin
        tl_rx_hdr  <= lr_hdr;
        tl_rx_data <= lr_data;
        nrs        <= nrs + 12'd1;
        nak_sched  <= 1'b0;
      end

      do_valid <= send_nak || send_ack;
      do_type  <= send_nak ? DLLP_NAK : DLLP_ACK;
      do_seq   <= nrs - 12'd1;
      if (send_nak) nak_sched <= 1'b1;

      // a NAK also acknowledges everything up to NEXT_RCV_SEQ-1
      if (send_nak || send_ack) begin
        ack_pend <= 1'b0;
        ack_tmr  <= '0;
      end else if (ack_pend && ack_tmr != 8'hFF) begin
        ack_tmr  <= ack_tmr + 8'd1;
      end
      if (rx_good || rx_dup) ack_pend <= 1'b1;
    end
  end
endmodule
