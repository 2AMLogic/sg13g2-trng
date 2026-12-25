// SPDX-License-Identifier: Apache-2.0
//
// AES-128 (FIPS 197) linear layers shared by the two study cores. Study RTL
// only (issue #82); not part of the shipped block.
//
// Byte order: byte 0 of a block is bits [127:120]; column c is the 32-bit
// word c, column 0 at the top.

`default_nettype none

module aes_shift_rows (
    input  wire [127:0] a,
    output wire [127:0] y
);
    genvar c, r;
    generate
        for (c = 0; c < 4; c = c + 1) begin : col
            for (r = 0; r < 4; r = r + 1) begin : row
                assign y[127 - 8 * (4 * c + r) -: 8] = a[127 - 8 * (4 * ((c + r) % 4) + r) -: 8];
            end
        end
    endgenerate
endmodule

module aes_mix_column (
    input  wire [31:0] a,
    output wire [31:0] y
);
    function [7:0] xtime;
        input [7:0] x;
        xtime = {x[6:0], 1'b0} ^ (x[7] ? 8'h1b : 8'h00);
    endfunction

    wire [7:0] a0 = a[31:24];
    wire [7:0] a1 = a[23:16];
    wire [7:0] a2 = a[15:8];
    wire [7:0] a3 = a[7:0];
    wire [7:0] all = a0 ^ a1 ^ a2 ^ a3;

    assign y = {a0 ^ all ^ xtime(a0 ^ a1),
                a1 ^ all ^ xtime(a1 ^ a2),
                a2 ^ all ^ xtime(a2 ^ a3),
                a3 ^ all ^ xtime(a3 ^ a0)};
endmodule

`default_nettype wire
