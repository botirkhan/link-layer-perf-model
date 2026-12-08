// tb_csr.sv - directed APB3 checks for dll_perf_csr (CSR-1, CSR-2, CSR-4).
// All stimulus is driven from a posedge-clocked sequencer so xsim and
// the Verilator --timing build behave the same. Prints "CSR_RESULT checks=N fails=M".
`timescale 1ns/1ps
module tb_csr;
  localparam int NCNT = 4;
  logic clk = 1'b0, rst_n = 1'b1;
  always #5 clk = ~clk;
  initial begin
    #1  rst_n = 1'b0;
    #21 rst_n = 1'b1;
  end

  logic        psel, penable, pwrite, pready, pslverr;
  logic [7:0]  paddr;
  logic [31:0] pwdata, prdata;
  logic [3*NCNT-1:0] inc;

  dll_perf_csr #(.NCNT(NCNT), .RB_DEPTH(16), .REPLAY_TIMEOUT(300), .ACK_LATENCY(9)) dut (
    .clk, .rst_n, .psel, .penable, .pwrite, .paddr, .pwdata, .prdata, .pready, .pslverr, .inc);

  // operation table: {kind, addr, data/expect}; kind 0 = write, 1 = read+check, 2 = idle N cycles
  typedef struct packed { logic [1:0] kind; logic [7:0] addr; logic [31:0] val; } op_t;
  localparam int NOPS = 22;
  op_t ops [NOPS];
  initial begin
    ops[0]  = '{1, 8'h00, 32'h4C4C_0100};   // CSR-1 ID
    ops[1]  = '{1, 8'h04, {8'd16, 8'd9, 16'd300}}; // CSR-1 CFG
    ops[2]  = '{1, 8'h08, 32'd0};           // CTRL reset value
    ops[3]  = '{1, 8'h10, 32'd0};           // counters reset to 0
    ops[4]  = '{2, 8'h00, 32'd10};          // 10 idle cycles, COUNT_EN=0: no counting
    ops[5]  = '{1, 8'h10, 32'd0};
    ops[6]  = '{0, 8'h08, 32'd1};           // COUNT_EN=1
    ops[7]  = '{1, 8'h08, 32'd1};
    ops[8]  = '{2, 8'h00, 32'd10};
    ops[9]  = '{0, 8'h08, 32'd0};           // COUNT_EN=0, counters freeze
    ops[10] = '{1, 8'h10, 32'd0};           // counter value checked against the reference model
    ops[11] = '{1, 8'h1C, 32'd0};
    ops[12] = '{0, 8'h00, 32'hDEAD_BEEF};   // CSR-4 write to RO ID ignored
    ops[13] = '{1, 8'h00, 32'h4C4C_0100};
    ops[14] = '{0, 8'h10, 32'h1234_5678};   // write to RO counter ignored
    ops[15] = '{1, 8'h80, 32'd0};           // CSR-4 unmapped (past the counters) reads 0
    ops[16] = '{1, 8'h0C, 32'd0};           // unmapped hole reads 0
    ops[17] = '{1, 8'h11, 32'd0};           // unaligned address reads 0
    ops[18] = '{0, 8'h08, 32'd2};           // CSR-2 CLEAR
    ops[19] = '{1, 8'h10, 32'd0};
    ops[20] = '{1, 8'h08, 32'd0};           // CLEAR reads back 0, COUNT_EN stays 0
    ops[21] = '{1, 8'h14, 32'd0};
  end

  // reference counters, advanced with the same rule as the DUT
  logic [31:0] ref_cnt [NCNT];
  logic        ref_en;
  logic [31:0] cyc;
  always_comb begin
    for (int i = 0; i < NCNT; i++) inc[3*i +: 3] = 3'((cyc * (i + 3)) % 8);
  end

  int unsigned op_i, phase, idle_left, checks, fails, nz_reads;
  op_t cur;
  always_comb begin
    cur = ops[op_i];
    psel = 1'b0; penable = 1'b0; pwrite = 1'b0; paddr = cur.addr; pwdata = cur.val;
    if (op_i < NOPS && cur.kind != 2 && cyc > 2) begin
      psel = 1'b1; penable = (phase == 1); pwrite = (cur.kind == 0);
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      cyc <= '0; op_i <= 0; phase <= 0; idle_left <= 0; checks <= 0; fails <= 0; nz_reads <= 0; ref_en <= 1'b0;
      for (int i = 0; i < NCNT; i++) ref_cnt[i] <= '0;
    end else begin
      cyc <= cyc + 1;
      // reference model
      for (int i = 0; i < NCNT; i++) if (ref_en) ref_cnt[i] <= ref_cnt[i] + 32'(inc[3*i +: 3]);
      if (psel && penable && pwrite && paddr == 8'h08) begin
        ref_en <= pwdata[0];
        if (pwdata[1]) for (int i = 0; i < NCNT; i++) ref_cnt[i] <= '0;
      end
      // sequencer
      if (op_i < NOPS && cyc > 2) begin
        if (cur.kind == 2) begin
          if (idle_left == 0) idle_left <= cur.val;
          else if (idle_left == 1) begin idle_left <= 0; op_i <= op_i + 1; end
          else idle_left <= idle_left - 1;
        end else if (phase == 0) begin
          phase <= 1;
        end else begin
          phase <= 0;
          op_i  <= op_i + 1;
          if (cur.kind == 1) begin
            logic [31:0] exp;
            exp = cur.val;
            if (paddr >= 8'h10 && paddr < 8'h10 + 4 * NCNT && paddr[1:0] == 0) exp = ref_cnt[(paddr - 8'h10) >> 2];
            checks <= checks + 1;
            if (exp != 0 && paddr >= 8'h10) nz_reads <= nz_reads + 1;
            if (prdata !== exp || pready !== 1'b1 || pslverr !== 1'b0) begin
              fails <= fails + 1;
              $display("CSR_FAIL addr=%h got=%h exp=%h", paddr, prdata, exp);
            end
          end
        end
      end
      if (op_i == NOPS) begin
        $display("CSR_RESULT checks=%0d fails=%0d nonzero_counter_reads=%0d", checks, fails, nz_reads);
        $finish;
      end
    end
  end
endmodule
