// SPDX-License-Identifier: Apache-2.0
//
// Bench for the two study cores (issue #82). Reads a message of `+blocks`
// 128-bit blocks from `+vectors` (one hex block per line, the key first),
// streams it bit-serially, MSB first, and prints each tag and the cycle it
// completed on. Compile with -DCORE=<module>, and -DGATE for a mapped netlist
// (whose BLOCKS parameter is already fixed). `+stall` withholds data_ready and
// sample_valid on pseudorandom cycles.

`timescale 1ns/1ps

module tb_aes_cbcmac;
`ifndef BLOCKS
  `define BLOCKS 4
`endif
    reg clk = 1'b0;
    reg rst_n = 1'b1;
    reg flush = 1'b0;
    reg sample_bit = 1'b0;
    reg sample_valid = 1'b0;
    reg data_ready = 1'b0;
    reg [127:0] key;
    reg [127:0] mem [0:4096];
    wire sample_ready, data_valid;
    wire [31:0] data;

`ifdef GATE
    `CORE dut (
`else
    `CORE #(.BLOCKS(`BLOCKS)) dut (
`endif
        .clk(clk), .rst_n(rst_n), .key(key), .sample_bit(sample_bit),
        .sample_valid(sample_valid), .sample_ready(sample_ready),
        .data(data), .data_valid(data_valid), .data_ready(data_ready),
        .flush(flush));

    always #62.5 clk = ~clk;

    reg [8*512-1:0] path;
    integer blocks, sent, total, words, cycle, stall, seed, flush_at, flushed;
    reg [127:0] tag;

    initial begin
        if (!$value$plusargs("vectors=%s", path) || !$value$plusargs("blocks=%d", blocks))
            $fatal(1, "need +vectors and +blocks");
        stall = $test$plusargs("stall");
        if (!$value$plusargs("flush_at=%d", flush_at))
            flush_at = -1;
        seed = 82;
        $readmemh(path, mem, 0, blocks);
        key = mem[0];
        sent = 0; words = 0; cycle = 0; flushed = 0;
        total = 128 * blocks;
        #1 rst_n = 1'b0;
        #200 rst_n = 1'b1;
        while (words < 4 * (blocks / `BLOCKS)) begin
            @(negedge clk);
            // One flush part way through, then the message restarts from bit 0.
            flush = (flush_at >= 0 && !flushed && cycle == flush_at);
            data_ready = !stall || ($urandom(seed) % 4 == 0);
            sample_valid = sent < total && (!stall || ($urandom(seed) % 8 != 0));
            sample_bit = sent < total ? mem[1 + sent / 128][127 - (sent % 128)] : 1'b0;
            @(posedge clk);
            cycle = cycle + 1;
            if (flush) begin
                flushed = 1; sent = 0; words = 0;
            end else begin
                if (sample_valid && sample_ready)
                    sent = sent + 1;
                if (data_valid && data_ready) begin
                    tag = {tag[95:0], data};
                    words = words + 1;
                    if (words % 4 == 0)
                        $display("TAG %032h %0d", tag, cycle);
                end
            end
            if (cycle > 2000000)
                $fatal(1, "timeout");
        end
        $finish;
    end
endmodule
