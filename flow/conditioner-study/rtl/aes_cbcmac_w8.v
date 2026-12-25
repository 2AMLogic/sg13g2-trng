// SPDX-License-Identifier: Apache-2.0
//
// aes_cbcmac_w8 -- minimum-area serialized AES-128 CBC-MAC: an 8-bit SubBytes
// and key-schedule path through ONE S-box, and one 32-bit MixColumns unit.
// Study RTL only (issue #82); not part of the shipped block.
//
// CBC-MAC with a zero initial value over BLOCKS blocks of 128 raw samples:
//     C_0 = 0, C_i = AES_key(C_{i-1} ^ M_i), tag = C_BLOCKS.
// The first sample of a block is bit 127 (byte 0, MSB). There is no input
// buffer: samples are XORed straight into the state register, so a sample
// offered while the core is encrypting or draining (sample_ready low) is NOT
// taken. The tag leaves as four 32-bit words, most significant first.
//
// One block is 128 sample cycles plus 236 encryption cycles:
//     10 x { SUB 16, SHIFT 1, KEY 4 (MixColumns alongside), KXOR 1 } + FINAL 16.
// `key` must be held stable.

`default_nettype none

module aes_cbcmac_w8 #(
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
    localparam [2:0] GATHER = 3'd0, SUB = 3'd1, SHIFT = 3'd2, KEY = 3'd3,
                     KXOR = 3'd4, FINAL = 3'd5, DRAIN = 3'd6;
    localparam integer BLOCK_W = (BLOCKS > 1) ? $clog2(BLOCKS) : 1;
    localparam integer LAST_BLOCK_I = BLOCKS - 1;
    localparam [BLOCK_W-1:0] LAST_BLOCK = LAST_BLOCK_I[BLOCK_W-1:0];

    reg [2:0]         phase;
    reg [6:0]         step;     // sample, byte, column or word index
    reg [3:0]         round;    // 1..10
    reg [7:0]         rcon;
    reg [BLOCK_W-1:0] block;
    reg [127:0]       state;
    reg [127:0]       rk;

    wire [7:0]   sbox_in = (phase == KEY) ? rk[23:16] : (state[127:120] ^ rk[127:120]);
    wire [7:0]   sbox_out;
    wire [127:0] shifted;
    wire [31:0]  mixed;

    aes_sbox       u_sbox  (.a(sbox_in), .y(sbox_out));
    aes_shift_rows u_shift (.a(state), .y(shifted));
    aes_mix_column u_mix   (.a(state[127:96]), .y(mixed));

    // Key schedule, KEY phase: w0 ^= SubWord(RotWord(w3)) ^ rcon, a byte per
    // cycle, while w0 and w3 each rotate by one byte. After four cycles both
    // are aligned again.
    wire [7:0] temp = sbox_out ^ (step == 7'd0 ? rcon : 8'h00);
    // KXOR phase: ripple the new w0 through w1..w3.
    wire [31:0] w1n = rk[95:64] ^ rk[127:96];
    wire [31:0] w2n = rk[63:32] ^ w1n;
    wire [31:0] w3n = rk[31:0] ^ w2n;

    assign sample_ready = (phase == GATHER) && !flush;
    assign data         = state[127:96];
    assign data_valid   = (phase == DRAIN) && !flush;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            phase <= GATHER;
            step  <= 7'd0;
            round <= 4'd1;
            rcon  <= 8'h01;
            block <= {BLOCK_W{1'b0}};
            state <= 128'b0;
            rk    <= 128'b0;
        end else if (flush) begin
            phase <= GATHER;
            step  <= 7'd0;
            block <= {BLOCK_W{1'b0}};
            state <= 128'b0;
        end else begin
            case (phase)
                GATHER: if (sample_valid) begin
                    state <= {state[126:0], state[127] ^ sample_bit};
                    step  <= step + 7'd1;
                    if (step == 7'd127) begin
                        phase <= SUB;
                        step  <= 7'd0;
                        round <= 4'd1;
                        rcon  <= 8'h01;
                        rk    <= key;
                    end
                end
                SUB: begin
                    state <= {state[119:0], sbox_out};
                    rk    <= {rk[119:0], rk[127:120]};
                    step  <= step + 7'd1;
                    if (step == 7'd15) begin
                        phase <= SHIFT;
                        step  <= 7'd0;
                    end
                end
                SHIFT: begin
                    state <= shifted;
                    phase <= KEY;
                end
                KEY: begin
                    if (round != 4'd10)
                        state <= {state[95:0], mixed};
                    rk[127:96] <= {rk[119:96], rk[127:120] ^ temp};
                    rk[31:0]   <= {rk[23:0], rk[31:24]};
                    step       <= step + 7'd1;
                    if (step == 7'd3) begin
                        phase <= KXOR;
                        step  <= 7'd0;
                    end
                end
                KXOR: begin
                    rk[95:0] <= {w1n, w2n, w3n};
                    rcon     <= {rcon[6:0], 1'b0} ^ (rcon[7] ? 8'h1b : 8'h00);
                    round    <= round + 4'd1;
                    phase    <= (round == 4'd10) ? FINAL : SUB;
                end
                FINAL: begin
                    state <= {state[119:0], state[127:120] ^ rk[127:120]};
                    rk    <= {rk[119:0], rk[127:120]};
                    step  <= step + 7'd1;
                    if (step == 7'd15) begin
                        step <= 7'd0;
                        if (block == LAST_BLOCK) begin
                            phase <= DRAIN;
                            block <= {BLOCK_W{1'b0}};
                        end else begin
                            phase <= GATHER;
                            block <= block + 1'b1;
                        end
                    end
                end
                DRAIN: if (data_ready) begin
                    // Zeros shift in, so the next message starts from C_0 = 0.
                    state <= {state[95:0], 32'b0};
                    step  <= step + 7'd1;
                    if (step == 7'd3) begin
                        phase <= GATHER;
                        step  <= 7'd0;
                    end
                end
                default: phase <= GATHER;
            endcase
        end
    end
endmodule

`default_nettype wire
