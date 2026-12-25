// SPDX-License-Identifier: Apache-2.0
//
// aes_cbcmac_w32 -- column-serial AES-128 CBC-MAC: a 32-bit round path with
// FOUR S-boxes shared between SubBytes and the key schedule, and a 128-bit
// input buffer so that no sample is lost while a block is being encrypted.
// Study RTL only (issue #82); not part of the shipped block.
//
// CBC-MAC with a zero initial value over BLOCKS blocks of 128 raw samples:
//     C_0 = 0, C_i = AES_key(C_{i-1} ^ M_i), tag = C_BLOCKS.
// The first sample of a block is bit 127 (byte 0, MSB). The tag leaves as
// four 32-bit words, most significant first. A block is one load cycle plus
// 10 x { KEY 1 (ShiftRows alongside), COL 4 } = 51 cycles, under the 128
// cycles the next block takes to arrive. `key` must be held stable.

`default_nettype none

module aes_cbcmac_w32 #(
    parameter integer BLOCKS = 4
) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire [127:0] key,
    input  wire         sample_bit,
    input  wire         sample_valid,
    output wire         sample_ready,
    output wire [31:0]  data,
    output wire         data_valid,
    input  wire         data_ready,
    input  wire         flush
);
    localparam [1:0] IDLE = 2'd0, KEY = 2'd1, COL = 2'd2, DRAIN = 2'd3;
    localparam integer BLOCK_W = (BLOCKS > 1) ? $clog2(BLOCKS) : 1;
    localparam integer LAST_BLOCK_I = BLOCKS - 1;
    localparam [BLOCK_W-1:0] LAST_BLOCK = LAST_BLOCK_I[BLOCK_W-1:0];

    reg [1:0]         phase;
    reg [1:0]         step;     // column or word index
    reg [3:0]         round;    // 1..10
    reg [7:0]         rcon;
    reg [BLOCK_W-1:0] block;    // message blocks already loaded
    reg               final_block;
    reg [127:0]       state;
    reg [127:0]       rk;
    reg [127:0]       buffer;
    reg [7:0]         fill;     // samples held in buffer, 0..128

    wire        full = fill[7];
    wire        load = (phase == IDLE) && full;
    wire        take = sample_valid && sample_ready;

    wire [31:0]  sbox_in = (phase == KEY) ? {rk[23:0], rk[31:24]} : state[127:96];
    wire [31:0]  sbox_out;
    wire [127:0] shifted;
    wire [31:0]  mixed;

    genvar i;
    generate
        for (i = 0; i < 4; i = i + 1) begin : sb
            aes_sbox u_sbox (.a(sbox_in[8 * i +: 8]), .y(sbox_out[8 * i +: 8]));
        end
    endgenerate
    aes_shift_rows u_shift (.a(state), .y(shifted));
    aes_mix_column u_mix   (.a(sbox_out), .y(mixed));

    wire [31:0] w0n = rk[127:96] ^ sbox_out ^ {rcon, 24'b0};
    wire [31:0] w1n = rk[95:64] ^ w0n;
    wire [31:0] w2n = rk[63:32] ^ w1n;
    wire [31:0] w3n = rk[31:0] ^ w2n;

    assign sample_ready = (!full || load) && !flush;
    assign data         = state[127:96];
    assign data_valid   = (phase == DRAIN) && !flush;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            phase       <= IDLE;
            step        <= 2'd0;
            round       <= 4'd1;
            rcon        <= 8'h01;
            block       <= {BLOCK_W{1'b0}};
            final_block <= 1'b0;
            state       <= 128'b0;
            rk          <= 128'b0;
            buffer      <= 128'b0;
            fill        <= 8'd0;
        end else if (flush) begin
            phase <= IDLE;
            step  <= 2'd0;
            block <= {BLOCK_W{1'b0}};
            fill  <= 8'd0;
        end else begin
            if (take)
                buffer <= {buffer[126:0], sample_bit};
            if (load)
                fill <= {7'b0, take};
            else if (take)
                fill <= fill + 8'd1;

            case (phase)
                IDLE: if (full) begin
                    // Initial AddRoundKey, with the chaining value for every
                    // block after the first.
                    state       <= (block == {BLOCK_W{1'b0}} ? 128'b0 : state) ^ buffer ^ key;
                    rk          <= key;
                    round       <= 4'd1;
                    rcon        <= 8'h01;
                    phase       <= KEY;
                    final_block <= (block == LAST_BLOCK);
                    block       <= (block == LAST_BLOCK) ? {BLOCK_W{1'b0}} : block + 1'b1;
                end
                KEY: begin
                    state <= shifted;
                    rk    <= {w0n, w1n, w2n, w3n};
                    rcon  <= {rcon[6:0], 1'b0} ^ (rcon[7] ? 8'h1b : 8'h00);
                    step  <= 2'd0;
                    phase <= COL;
                end
                COL: begin
                    state <= {state[95:0], (round == 4'd10 ? sbox_out : mixed) ^ rk[127:96]};
                    rk    <= {rk[95:0], rk[127:96]};
                    step  <= step + 2'd1;
                    if (step == 2'd3) begin
                        round <= round + 4'd1;
                        if (round != 4'd10)
                            phase <= KEY;
                        else
                            phase <= final_block ? DRAIN : IDLE;
                    end
                end
                DRAIN: if (data_ready) begin
                    state <= {state[95:0], state[127:96]};
                    step  <= step + 2'd1;
                    if (step == 2'd3)
                        phase <= IDLE;
                end
            endcase
        end
    end
endmodule

`default_nettype wire
