// SPDX-License-Identifier: Apache-2.0
//
// trng_conditioner_bench -- what the cocotb bench needs around
// rtl/trng_conditioner.v that the RTL itself must not carry: a clock and a
// vector memory. Everything else passes straight through to the DUT.
//
//   clk    a 10 ns clock generated here. The bench's 10**4-block case edges
//          the DUT 1.28 million times; a Python-side clock toggle on every
//          edge makes that case take over a minute under cocotb 1.9.
//   feed   while high together with sample_valid, the sample on each rising
//          edge comes from the ``samples`` memory instead of sample_bit:
//          the 32-bit words of a vector file given to the simulator as
//          ``+samples=PATH``, least-significant bit first, one sample per
//          bit. The DUT is reset to the first word along with rst_n.
//
// The cocotb bench (verification/conditioner/test_conditioner.py) generates
// the vectors and the expected words from verification/conditioner_model.py
// and compares every word the DUT presents with the model's.

`timescale 1ns/1ps
`default_nettype none

module trng_conditioner_bench #(
    parameter integer K = 4,
    parameter integer SAMPLE_WORDS = 40000
) (
    input  wire        rst_n,
    input  wire        sample_bit,
    input  wire        sample_valid,
    input  wire        feed,
    input  wire        data_ready,
    input  wire        flush,
    output wire [31:0] data,
    output wire        data_valid
);

    reg clk;
    initial clk = 1'b0;
    always #5 clk = ~clk;

    reg [31:0] samples [0:SAMPLE_WORDS-1];
    reg [1023:0] path;

    reg [31:0] fed_bits;
    reg [31:0] fed_index;
    reg [4:0]  fed_bit;

    wire fed_sample = fed_bits[fed_bit];

    initial begin
        if ($value$plusargs("samples=%s", path)) begin
            $readmemh(path, samples);
        end
    end

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            fed_bits  <= samples[0];
            fed_index <= 32'd1;
            fed_bit   <= 5'd0;
        end else if (feed && sample_valid) begin
            if (fed_bit == 5'd31) begin
                fed_bits  <= samples[fed_index];
                fed_index <= fed_index + 1'b1;
                fed_bit   <= 5'd0;
            end else begin
                fed_bit <= fed_bit + 1'b1;
            end
        end
    end

    trng_conditioner #(.K(K)) dut (
        .clk         (clk),
        .rst_n       (rst_n),
        .sample_bit  (feed ? fed_sample : sample_bit),
        .sample_valid(sample_valid),
        .data_ready  (data_ready),
        .flush       (flush),
        .data        (data),
        .data_valid  (data_valid)
    );

endmodule

`default_nettype wire
