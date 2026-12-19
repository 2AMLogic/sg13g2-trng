// SPDX-License-Identifier: Apache-2.0
//
// trng_conditioner -- the CRC-32 128:32 conditioner of the TRNG (row COND).
//
// DR-0001 section 5 and the "Conditioned-stream handshake" of
// spec/target-spec.md. One 32-bit word per K * 32 qualified raw samples: each
// block starts from a zero state and shifts its samples, oldest first,
// through the reflected (Galois) CRC-32 LFSR of polynomial 0xEDB88320. There
// is no final XOR and no bit reversal.
//
//   sample_bit, sample_valid
//        a qualified raw sample to condition, one per rising clk edge while
//        sample_valid is high. The block being gathered takes every sample;
//        a new block takes one only when a FIFO slot is free at the start of
//        the edge. With both slots queued or reserved and no block being
//        gathered, no sample is taken.
//   data, data_valid, data_ready
//        the two-word FIFO's handshake. A rising clk edge with
//        data_valid && data_ready transfers the oldest word. The head word
//        and data_valid hold while data_ready is low.
//   flush
//        a conditioned-path restart (health trip, accepted test_req or
//        clear_fault, disable), sampled on the rising edge. data_valid reads
//        low on that edge, so no word transfers and no sample is admitted;
//        both FIFO slots are invalidated, the reservation is released and
//        the CRC state is cleared. The next sample taken starts a fresh
//        block.
//
// K is the compression ratio (32 * K raw bits in, one 32-bit word out,
// K >= 1). The ratified scope of row COND is K = 4; K = 8 is its stretch.
//
// The cocotb bench in verification/conditioner/ drives this module and the
// normative behavioural model (verification/conditioner_model.py) with the
// same stimulus and requires identical words and handshake timing.

`default_nettype none

module trng_conditioner #(
    parameter integer K = 4
) (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        sample_bit,
    input  wire        sample_valid,
    output wire [31:0] data,
    output wire        data_valid,
    input  wire        data_ready,
    input  wire        flush
);

    localparam integer BLOCK_BITS = 32 * K;
    localparam [31:0]  POLY       = 32'hEDB88320;
    localparam integer COUNT_W    = $clog2(BLOCK_BITS);
    localparam integer LAST       = BLOCK_BITS - 1;

    // The two FIFO slots: the head word is the oldest queued one.
    reg [31:0]        head_word;
    reg [31:0]        tail_word;
    reg               head_valid;
    reg               tail_valid;
    // A block being gathered holds a reservation on a free slot.
    reg               busy;
    reg [31:0]        crc_state;
    reg [COUNT_W-1:0] sample_count;

    wire [1:0] occupied = {1'b0, head_valid} + {1'b0, tail_valid} + {1'b0, busy};
    wire       accept   = sample_valid && !flush && (busy || occupied < 2'd2);
    wire       last     = accept && busy && (sample_count == LAST[COUNT_W-1:0]);
    wire       dequeue  = head_valid && data_ready && !flush;

    // DR-0001 section 5: feedback = (s & 1) ^ b; s = (s >> 1) ^ (POLY if feedback).
    wire        feedback = crc_state[0] ^ sample_bit;
    wire [31:0] crc_next = {1'b0, crc_state[31:1]} ^ (feedback ? POLY : 32'b0);

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            head_word    <= 32'b0;
            tail_word    <= 32'b0;
            head_valid   <= 1'b0;
            tail_valid   <= 1'b0;
            busy         <= 1'b0;
            crc_state    <= 32'b0;
            sample_count <= {COUNT_W{1'b0}};
        end else if (flush) begin
            head_valid   <= 1'b0;
            tail_valid   <= 1'b0;
            busy         <= 1'b0;
            crc_state    <= 32'b0;
            sample_count <= {COUNT_W{1'b0}};
        end else begin
            if (dequeue) begin
                head_word  <= tail_word;
                head_valid <= tail_valid;
                tail_valid <= 1'b0;
            end
            // The gathered block owns a slot, so there is always room to enqueue it.
            if (last) begin
                if (dequeue || !head_valid) begin
                    head_word  <= crc_next;
                    head_valid <= 1'b1;
                end else begin
                    tail_word  <= crc_next;
                    tail_valid <= 1'b1;
                end
            end
            if (accept) begin
                // State cleared to zero at every block boundary.
                crc_state    <= last ? 32'b0 : crc_next;
                sample_count <= last ? {COUNT_W{1'b0}} : sample_count + 1'b1;
                busy         <= !last;
            end
        end
    end

    assign data       = head_word;
    assign data_valid = head_valid && !flush;

endmodule

`default_nettype wire
