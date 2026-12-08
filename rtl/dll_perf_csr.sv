// dll_perf_csr.sv - APB3 performance-counter / configuration block for pcie_dll.
//
// Register map (32-bit, byte addresses; see docs/spec.md section 6):
//   0x00 ID        RO  32'h4C4C_0100 ("LL", v1.0)
//   0x04 CFG       RO  {RB_DEPTH[7:0], ACK_LATENCY[7:0], REPLAY_TIMEOUT[15:0]}
//   0x08 CTRL      RW  [0] COUNT_EN, [1] CLEAR (write 1: zero all counters; reads 0)
//   0x10 + 4*i     RO  counter i (i = 0..NCNT-1), 32 bits, wraps
// Counters advance by inc[i] (0..7) in every cycle where COUNT_EN = 1.
// Unmapped addresses read 0; writes to RO registers are ignored. PREADY is
// always 1 and PSLVERR always 0.
`timescale 1ns/1ps
module dll_perf_csr #(
  parameter int NCNT           = 13,
  parameter int RB_DEPTH       = 8,
  parameter int REPLAY_TIMEOUT = 128,
  parameter int ACK_LATENCY    = 6
) (
  input  logic                clk,
  input  logic                rst_n,
  // APB3 slave
  input  logic                psel,
  input  logic                penable,
  input  logic                pwrite,
  input  logic [7:0]          paddr,
  input  logic [31:0]         pwdata,
  output logic [31:0]         prdata,
  output logic                pready,
  output logic                pslverr,
  // events: inc[3*i +: 3] is added to counter i
  input  logic [3*NCNT-1:0]   inc
);
  localparam logic [31:0] ID_VAL  = 32'h4C4C_0100;
  localparam logic [31:0] CFG_VAL = {8'(RB_DEPTH), 8'(ACK_LATENCY), 16'(REPLAY_TIMEOUT)};

  logic        count_en;
  logic [31:0] cnt [NCNT];

  wire wr_en = psel && penable && pwrite;
  wire ctrl_wr  = wr_en && (paddr == 8'h08);
  wire do_clear = ctrl_wr && pwdata[1];

  assign pready  = 1'b1;
  assign pslverr = 1'b0;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      count_en <= 1'b0;
      for (int i = 0; i < NCNT; i++) cnt[i] <= '0;
    end else begin
      if (ctrl_wr) count_en <= pwdata[0];
      for (int i = 0; i < NCNT; i++) begin
        if (do_clear)      cnt[i] <= '0;
        else if (count_en) cnt[i] <= cnt[i] + {29'd0, inc[3*i +: 3]};
      end
    end
  end

  // read mux
  logic [5:0] cidx;
  always_comb begin
    prdata = '0;
    cidx   = paddr[7:2] - 6'd4;
    case (paddr)
      8'h00:   prdata = ID_VAL;
      8'h04:   prdata = CFG_VAL;
      8'h08:   prdata = {31'd0, count_en};
      default: if (paddr >= 8'h10 && paddr[1:0] == 2'b00 && int'(cidx) < NCNT) prdata = cnt[cidx];
    endcase
  end
endmodule
