// SPDX-License-Identifier: Apache-2.0
//
// trng_throughput_bench -- the mapped netlist (flow/trng_digital_synth.v)
// behind a clock whose period is a parameter, a sample-vector memory, a
// consumer that holds data_ready high and a cycle-stamped transfer log:
// what the RATE row's sustained-throughput count needs
// (verification/throughput.py).
//
//   clk      generated here at 2 * CLK_HALF_NS: 125 ns for the row's 8.0 MHz
//            baseline, 25 ns for its 40 MHz stretch. The netlist carries no
//            timing here, so the period scales simulated time only.
//   feed     while low, the DUT takes enable, raw_in and ring_in from its
//            own pins. While high, the sample on each rising edge comes from
//            the ``samples`` memory instead: one word per sample (bit 0 the
//            raw bit, bits 1..N ring_bit[0..N-1]) from a vector file given
//            to the simulator as ``+samples=PATH`` with ``+count=N``. The
//            DUT's enable rises with feed and falls on the edge after the
//            last word, and stays low.
//   data_ready
//            the consumer's ready, passed to the DUT unless the stall below
//            withdraws it.
//   +stall_at=CYCLE +stall_len=EDGES
//            the negative control's consumer stall: on fed edges from cycle
//            ``stall_at`` for ``stall_len`` edges the DUT sees data_ready
//            low. Without them, or with stall_len 0, data_ready is high
//            throughout, which is the row's condition.
//   close_log
//            a rising edge closes the transfer log. The log, named by
//            ``+transfers=PATH``, opens when feed rises and holds one line
//            per word transferred while the stream is fed: the cycle and the
//            word, most-significant byte first. ``cycle`` counts rising
//            edges since rst_n was released, from zero; when feed rises on
//            the falling edge that releases rst_n, cycle 0 is the first fed
//            sample.
//   fed_cycles, ready_cycles, stall_cycles
//            the fed edges so far, and among them those on which the DUT
//            saw data_ready high and low. The bench reads them back so the
//            record states the condition it measured.
//   accepted_handshakes
//            the accepted words on fed edges, counted independently of
//            whether the transfer log is open.
//
// SAMPLE_WORDS sizes the vector memory; the runner sets it to the length of
// the vector file it writes, so that the file fills the memory exactly.
//
// The DUT is the netlist alone: it was synthesized at the RTL's in-file
// defaults, carries no parameters, and is bound by the runner to its
// synthesis record before this bench is compiled with it.

`timescale 1ns/1ps
`default_nettype none

module trng_throughput_bench #(
    parameter integer SAMPLE_WORDS = 1001269,
    parameter real    CLK_HALF_NS  = 62.5
) (
    input  wire        rst_n,
    input  wire        feed,
    input  wire        enable,
    input  wire        clear_fault,
    input  wire        test_req,
    input  wire        raw_in,
    input  wire [2:0]  ring_in,
    input  wire        data_ready,
    input  wire        close_log,
    output wire        raw_bit,
    output wire        raw_valid,
    output wire [31:0] data,
    output wire        data_valid,
    output wire        fault,
    output wire [2:0]  fault_src,
    output wire [15:0] trip_count,
    output wire [31:0] fed_cycles,
    output wire [31:0] ready_cycles,
    output wire [31:0] stall_cycles,
    output wire [31:0] accepted_handshakes
);

    reg clk;
    initial clk = 1'b0;
    always #(CLK_HALF_NS) clk = ~clk;

    reg [31:0] samples [0:SAMPLE_WORDS-1];
    reg [1023:0] path;
    reg [1023:0] log_path;

    integer count = 0;
    integer stall_at = 0;
    integer stall_len = 0;
    integer log_fd = 0;
    reg     log_requested = 1'b0;

    initial begin
        if ($value$plusargs("samples=%s", path)) begin
            $readmemh(path, samples);
            if (!$value$plusargs("count=%d", count)) count = SAMPLE_WORDS;
        end
        if (!$value$plusargs("stall_len=%d", stall_len)) stall_len = 0;
        if (stall_len > 0 && !$value$plusargs("stall_at=%d", stall_at)) stall_at = 0;
        log_requested = $value$plusargs("transfers=%s", log_path);
        $display("trng_throughput_bench: half_period_ns %0.1f sample_words %0d stall_at %0d stall_len %0d",
                 CLK_HALF_NS, count, stall_at, stall_len);
    end

    always @(posedge feed) begin
        if (log_requested) log_fd = $fopen(log_path, "w");
    end

    reg [31:0] index;
    reg [31:0] cur;
    reg        running;
    reg [31:0] cycle;

    wire fed = feed && running && (count != 0);

    always @(posedge clk or negedge rst_n) begin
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

    wire stall     = (stall_len > 0) && (cycle >= stall_at) && (cycle < stall_at + stall_len);
    wire ready_eff = data_ready && !stall;

    reg [31:0] fed_count      = 32'd0;
    reg [31:0] ready_count    = 32'd0;
    reg [31:0] stall_count    = 32'd0;
    reg [31:0] accepted_count = 32'd0;

    always @(posedge clk) begin
        if (feed && fed) begin
            if (data_valid && ready_eff) begin
                accepted_count <= accepted_count + 1'b1;
                if (log_fd != 0) $fdisplay(log_fd, "%0d %08x", cycle, data);
            end
            fed_count <= fed_count + 1'b1;
            if (ready_eff) ready_count <= ready_count + 1'b1;
            else stall_count <= stall_count + 1'b1;
        end
    end

    assign fed_cycles   = fed_count;
    assign ready_cycles = ready_count;
    assign stall_cycles = stall_count;
    assign accepted_handshakes = accepted_count;

    always @(posedge close_log) begin
        if (log_fd != 0) begin
            $fclose(log_fd);
            log_fd = 0;
        end
    end

    trng_digital dut (
        .clk        (clk),
        .rst_n      (rst_n),
        .enable     (feed ? fed : enable),
        .clear_fault(clear_fault),
        .test_req   (test_req),
        .raw_in     (feed ? cur[0] : raw_in),
        .ring_in    (feed ? cur[3:1] : ring_in),
        .raw_bit    (raw_bit),
        .raw_valid  (raw_valid),
        .data       (data),
        .data_valid (data_valid),
        .data_ready (ready_eff),
        .fault      (fault),
        .fault_src  (fault_src),
        .trip_count (trip_count)
    );

endmodule

`default_nettype wire
