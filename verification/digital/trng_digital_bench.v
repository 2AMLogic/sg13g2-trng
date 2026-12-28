// SPDX-License-Identifier: Apache-2.0
//
// trng_digital_bench -- what the cocotb bench needs around
// rtl/trng_digital.v that the RTL itself must not carry: a clock, a
// sample-vector memory, a periodic consumer stall and a transfer log.
// Everything else passes straight through to the DUT, whose parameters this
// top repeats so that a bench can read them back and build its model from
// them.
//
//   clk      the clock, generated here at a period of CLK_NS (125 ns by
//            default, the RATE row's baseline sample clock) and brought
//            out as a port, so the cocotb bench edges the DUT on the same
//            clock the simulator generates. The vector-fed case edges the
//            DUT hundreds of thousands of times without a Python-side
//            toggle per edge.
//   feed     while low, the DUT takes enable, raw_in and ring_in from its
//            own pins. While high, the sample on each rising edge comes
//            from the ``samples`` memory instead: one word per sample (bit 0
//            the raw bit, bits 1..N ring_bit[0..N-1]) from a vector file
//            given to the simulator as ``+samples=PATH`` with ``+count=N``.
//            The DUT's enable rises with feed and falls on the falling edge
//            after the edge that takes the last word, and stays low.
//   stall    while high, the consumer's data_ready is withdrawn on every
//            eighth clock (cycle count 4, 12, ...), where ``cycle`` counts
//            falling edges since rst_n was released, from zero. With rst_n
//            released while clk is low (the cocotb bench releases it at a
//            falling edge, which is not counted), the count the DUT sees at
//            a rising edge is the number of rising edges before it since the
//            release. Released while clk is high, it would be one higher.
//   close_log
//            a rising edge closes the transfer log. The log, named by
//            ``+transfers=PATH``, opens when feed rises and holds one line
//            per word transferred while feed is high, most-significant byte
//            first.
//   sync_raw, sync_ring
//            the DUT's synchronized crossings (``raw_s`` and ``ring_s``
//            inside it), brought out so the bench can check the two-flop
//            synchronizers without addressing the DUT's hierarchy, which the
//            SDF-annotated run of the routed netlist nests under a wrapper.
//
// The fed sample and the cycle count advance on the falling edge, so the
// DUT sees each sample and each cycle count at the rising edge that
// consumes it, and sees neither change until half a clock later. With no
// delay annotation that is the same as advancing them on the rising edge
// itself; with the routed netlist's delays annotated it is what keeps the
// fed pins ahead of the DUT's own clock tree instead of racing it.
// Fed on the rising edge, the routed netlist at the fast corner takes the
// next sample wherever the new data reaches a flop before the clock does
// (the clock tree is slower than a pin-to-flop path there), and the
// transferred words differ from the model's.
//
// SAMPLE_WORDS sizes the vector memory; the runner sets it to the length of
// the vector file it writes, so that the file fills the memory exactly.
//
// The cocotb bench (verification/digital/test_digital.py) generates the
// vectors and the expected pins from verification/digital_model.py and
// compares every pin of the DUT with the model's.

`timescale 1ns/1ps
`default_nettype none

module trng_digital_bench #(
    parameter integer         N            = 3,
    parameter integer         W            = 1024,
    parameter integer         C_RCT        = 87,
    parameter integer         C_APT        = 828,
    parameter [16*N-1:0]      C_LIVE       = {N{16'd1076}},
    parameter integer         K            = 4,
    parameter integer         SAMPLE_WORDS = 101163,
    parameter integer         CLK_NS       = 125
) (
    input  wire        rst_n,
    input  wire        feed,
    input  wire        stall,
    input  wire        enable,
    input  wire        clear_fault,
    input  wire        test_req,
    input  wire        raw_in,
    input  wire [N-1:0] ring_in,
    input  wire        data_ready,
    input  wire        close_log,
    output wire        clk,
    output wire        raw_bit,
    output wire        raw_valid,
    output wire [31:0] data,
    output wire        data_valid,
    output wire        fault,
    output wire [2:0]  fault_src,
    output wire [15:0] trip_count,
    output wire        sync_raw,
    output wire [N-1:0] sync_ring
);

    reg clk_r;
    initial clk_r = 1'b0;
    always #(CLK_NS / 2.0) clk_r = ~clk_r;
    assign clk = clk_r;

    reg [31:0] samples [0:SAMPLE_WORDS-1];
    reg [1023:0] path;
    reg [1023:0] log_path;

    integer count = 0;
    integer log_fd = 0;
    reg     log_requested = 1'b0;

    initial begin
        if ($value$plusargs("samples=%s", path)) begin
            $readmemh(path, samples);
            if (!$value$plusargs("count=%d", count)) count = SAMPLE_WORDS;
        end
        log_requested = $value$plusargs("transfers=%s", log_path);
    end

    always @(posedge feed) begin
        if (log_requested) log_fd = $fopen(log_path, "w");
    end

    reg [31:0] index;
    reg [31:0] cur;
    reg        running;
    reg [31:0] cycle;

    wire fed = feed && running && (count != 0);

    always @(negedge clk or negedge rst_n) begin
        if (!rst_n) begin
            cur     <= (count == 0) ? 32'd0 : samples[0];
            index   <= 32'd0;
            running <= 1'b1;
            cycle   <= 32'd0;
        end else begin
            cycle <= cycle + 1'b1;
            if (fed) begin
                if (index == count - 1) begin
                    running <= 1'b0;
                end else begin
                    cur   <= samples[index + 1];
                    index <= index + 1'b1;
                end
            end
        end
    end

    wire ready_eff = data_ready && !(stall && (cycle[2:0] == 3'd4));

    // A word transfers on a rising edge whose consumer view shows it valid
    // and ready: both are the values the edge leaves behind, read here
    // before the DUT's own registers move.
    always @(posedge clk) begin
        if (data_valid && ready_eff && feed && log_fd != 0) $fdisplay(log_fd, "%08x", data);
    end

    always @(posedge close_log) begin
        if (log_fd != 0) begin
            $fclose(log_fd);
            log_fd = 0;
        end
    end

    // The gate-level build (``-DTRNG_DUT_NETLIST``, verification/gate_level.py)
    // compiles this bench with the mapped netlist in place of the RTL.  The
    // netlist was synthesized at the in-file defaults and carries no
    // parameters: an override on a module without it fails elaboration.
`ifdef TRNG_DUT_NETLIST
    trng_digital dut (
`else
    trng_digital #(
        .N     (N),
        .W     (W),
        .C_RCT (C_RCT),
        .C_APT (C_APT),
        .C_LIVE(C_LIVE),
        .K     (K)
    ) dut (
`endif
        .clk        (clk),
        .rst_n      (rst_n),
        .enable     (feed ? fed : enable),
        .clear_fault(clear_fault),
        .test_req   (test_req),
        .raw_in     (feed ? cur[0] : raw_in),
        .ring_in    (feed ? cur[N:1] : ring_in),
        .raw_bit    (raw_bit),
        .raw_valid  (raw_valid),
        .data       (data),
        .data_valid (data_valid),
        .data_ready (ready_eff),
        .fault      (fault),
        .fault_src  (fault_src),
        .trip_count (trip_count)
    );

    assign sync_raw  = dut.raw_s;
    assign sync_ring = dut.ring_s;

endmodule

`default_nettype wire
