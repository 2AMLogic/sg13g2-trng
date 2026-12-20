// SPDX-License-Identifier: Apache-2.0
//
// trng_digital -- the digital partition of the TRNG: rows IF and HT of
// spec/target-spec.md, from the clk-synchronized raw bit register onward.
//
// The partition boundary is crossed by N + 1 bits per sample clock: the
// XOR-combined raw bit and each ring's own sampled bit, every one through its
// own two-flop synchronizer on clk, and enable with them. raw_bit / raw_valid
// are the last stage of that synchronizer and are never gated: raw_valid is
// high in every enabled state -- start-up, re-run, backpressure and fault --
// and low only while enable is low.
//
//   enable         1 = operating. A disable flushes the conditioned path and
//                  preserves trip_count and the sticky flags.
//   clear_fault    sampled on a rising edge. With raw_valid low it is the
//                  diagnostic initialization: trip_count, fault and fault_src
//                  are zeroed. With raw_valid high it clears the flags,
//                  flushes the conditioned path and starts qualification on
//                  the next valid sample; it preserves the count.
//   test_req       pulse: re-runs the start-up test while enabled, not
//                  latched and not inside a trip-triggered re-run.
//   data_ready     consumer ready for the oldest queued word.
//   fault          sticky: a health test tripped again during its re-run.
//   fault_src[2:0] sticky source bits: RCT, APT, ring liveness.
//   trip_count[15:0] saturating count of first trips since initialization.
//
// Health tests, all on the synchronized samples and all active while
// qualified (NIST SP 800-90B section 4.4):
//
//   RCT   the raw stream trips when C_RCT consecutive samples are equal.
//   APT   non-overlapping windows of W samples; the first sample of a window
//         is its reference and counts as the first match. Trips on the
//         C_APT-th match.
//   LIVE  one RCT per ring on its own ring bit, cutoff C_LIVE[i] (bit 0 of
//         the packed parameter is ring 0).
//
// Start-up and failure policy (section 4.3 items 2 and 6):
//
//   * Qualification needs L = max(W, C_RCT, max_i C_LIVE[i]) consecutive
//     trip-free valid samples. The test histories are cleared at its start
//     and the tests keep running once it passes. It runs after enable, after
//     an accepted clear_fault, on an accepted test_req and after every trip.
//   * A first trip -- one that lands while the block is not inside a
//     trip-triggered re-run -- gates the conditioned output on its own edge,
//     flushes it, counts once and re-runs start-up from the next valid
//     sample with fresh counters. The consumer reads data_valid = 0 on that
//     edge even with a word queued and data_ready high.
//   * A trip on any of the L re-run samples, the last included, is a retrip:
//     it latches fault and the fault_src bits of the tests that tripped.
//   * The latched path reopens only after a clear_fault and a passing
//     start-up test. A trip takes priority over a coincident clear_fault or
//     test_req.
//
// N, W, C_RCT, C_APT, C_LIVE and K (the conditioner's ratio) are parameters.
// The in-file defaults are bench values, not ratified numbers: the spec's
// design points at H = 0.5 and H_ring = 0.04 with alpha_test = 2^-43, which
// make L = 1076. N and C_LIVE are fixed by analog characterization.
//
// The cocotb bench in verification/digital/ drives this module and the
// normative cycle-level model (verification/digital_model.py) with the same
// stimulus and requires identical pins on every cycle.

`default_nettype none

module trng_digital #(
    parameter integer     N      = 3,
    parameter integer     W      = 1024,
    parameter integer     C_RCT  = 87,
    parameter integer     C_APT  = 828,
    parameter [16*N-1:0]  C_LIVE = {N{16'd1076}},
    parameter integer     K      = 4
) (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        enable,
    input  wire        clear_fault,
    input  wire        test_req,
    input  wire        raw_in,
    input  wire [N-1:0] ring_in,
    output wire        raw_bit,
    output wire        raw_valid,
    output wire [31:0] data,
    output wire        data_valid,
    input  wire        data_ready,
    output reg         fault,
    output reg  [2:0]  fault_src,
    output reg  [15:0] trip_count
);

    function integer live_max;
        input integer rings;
        input [16*N-1:0] cutoffs;
        integer r;
        begin
            live_max = 0;
            for (r = 0; r < rings; r = r + 1)
                if (cutoffs[16*r +: 16] > live_max) live_max = cutoffs[16*r +: 16];
        end
    endfunction

    localparam integer LIVE_MAX = live_max(N, C_LIVE);
    localparam integer L        = ((W > C_RCT) ? W : C_RCT) > LIVE_MAX ? ((W > C_RCT) ? W : C_RCT) : LIVE_MAX;

    localparam integer RCT_W  = (C_RCT <= 1) ? 1 : $clog2(C_RCT + 1);
    localparam integer APT_W  = (W <= 1) ? 1 : $clog2(W + 1);
    localparam integer LIVE_W = (LIVE_MAX <= 1) ? 1 : $clog2(LIVE_MAX + 1);
    localparam integer QW     = (L <= 1) ? 1 : $clog2(L);
    localparam [QW-1:0] L_LAST = L - 1;

    // The N + 1 partition crossings and enable, two flops each. The last
    // stage is the raw tap and what the tests and the controller consume.
    reg         en_m, en_s;
    reg         raw_m, raw_s;
    reg [N-1:0] ring_m, ring_s;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            en_m   <= 1'b0;
            en_s   <= 1'b0;
            raw_m  <= 1'b0;
            raw_s  <= 1'b0;
            ring_m <= {N{1'b0}};
            ring_s <= {N{1'b0}};
        end else begin
            en_m   <= enable;
            en_s   <= en_m;
            raw_m  <= raw_in;
            raw_s  <= raw_m;
            ring_m <= ring_in;
            ring_s <= ring_m;
        end
    end

    wire en = en_s;

    assign raw_valid = en_s;
    assign raw_bit   = raw_s;

    // Repetition count test on the raw stream.
    reg [RCT_W-1:0] rct_run;
    reg             rct_ref;

    wire             rct_same = (rct_run != {RCT_W{1'b0}}) && (raw_s == rct_ref);
    wire [RCT_W-1:0] rct_next = rct_same ? ((rct_run == C_RCT) ? rct_run : rct_run + 1'b1) : 1;
    wire             trip_rct = (rct_next == C_RCT) && (rct_run != C_RCT);

    // Adaptive proportion test on the raw stream: non-overlapping windows of
    // W samples, the first sample the reference and the first match.
    reg [APT_W-1:0] apt_index;
    reg [APT_W-1:0] apt_matches;
    reg             apt_ref;

    wire             apt_start        = (apt_index == {APT_W{1'b0}});
    wire [APT_W-1:0] apt_matches_next = apt_start ? 1 : apt_matches + (raw_s == apt_ref);
    wire [APT_W-1:0] apt_index_next   = apt_index + 1'b1;
    wire             apt_window_done  = (apt_index_next == W);
    wire             trip_apt         = (apt_matches_next == C_APT);

    // One repetition count test per ring, on that ring's own sampled bit.
    reg [LIVE_W-1:0] live_run [0:N-1];
    reg              live_ref [0:N-1];
    wire [LIVE_W-1:0] live_next [0:N-1];
    wire [N-1:0]      trip_live;

    genvar g;
    generate
        for (g = 0; g < N; g = g + 1) begin : g_live
            wire same = (live_run[g] != {LIVE_W{1'b0}}) && (ring_s[g] == live_ref[g]);
            assign live_next[g] = same ? ((live_run[g] == C_LIVE[16*g +: 16]) ? live_run[g] : live_run[g] + 1'b1) : 1;
            assign trip_live[g] = (live_next[g] == C_LIVE[16*g +: 16]) && (live_run[g] != C_LIVE[16*g +: 16]);
        end
    endgenerate

    wire [2:0] trip_bits = {|trip_live, trip_apt, trip_rct};
    wire       trip_any  = |trip_bits;

    // The conditioned path: open only while qualified and not latched, and
    // restarted by a trip, an accepted test_req, an accepted clear_fault or
    // a disable. A restart reads data_valid low on its own edge.
    reg          qualified;
    reg          rerun;
    reg [QW-1:0] qual_count;

    wire test_acc   = test_req && !fault && !rerun;
    wire restart    = trip_any || clear_fault || test_acc;
    wire cond_flush = !en || fault || restart;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            qualified   <= 1'b0;
            rerun       <= 1'b0;
            qual_count  <= {QW{1'b0}};
            fault       <= 1'b0;
            fault_src   <= 3'b000;
            trip_count  <= 16'h0000;
        end else if (!en) begin
            // Disabled: the conditioned path stays flushed and must requalify.
            // The count and the sticky flags persist under the disabled clear's
            // one exception, the diagnostic initialization.
            qualified  <= 1'b0;
            rerun      <= 1'b0;
            qual_count <= {QW{1'b0}};
            if (clear_fault) begin
                trip_count <= 16'h0000;
                fault       <= 1'b0;
                fault_src   <= 3'b000;
            end
        end else if (trip_any) begin
            // A retrip latches; a first trip counts once and saturates.
            if (rerun) begin fault <= 1'b1; fault_src <= fault_src | trip_bits; end
            else if (trip_count != 16'hFFFF) trip_count <= trip_count + 1'b1;
            rerun      <= 1'b1;
            qualified  <= 1'b0;
            qual_count <= {QW{1'b0}};
        end else if (clear_fault) begin
            fault      <= 1'b0;
            fault_src  <= 3'b000;
            rerun      <= 1'b0;
            qualified  <= 1'b0;
            qual_count <= {QW{1'b0}};
        end else if (test_acc) begin
            rerun      <= 1'b0;
            qualified  <= 1'b0;
            qual_count <= {QW{1'b0}};
        end else if (!qualified) begin
            // The L-th consecutive trip-free valid sample passes the start-up test.
            if (qual_count == L_LAST) qualified <= 1'b1;
            // The re-run ends on its last trip-free sample, so a trip on that
            // sample is still a retrip.
            if (rerun && qual_count == L_LAST) begin
                rerun <= 1'b0;
            end
            if (qual_count != L_LAST) qual_count <= qual_count + 1'b1;
        end
    end

    // The test histories: cleared while disabled and at the start of every
    // qualification, and absorbing every other valid sample.
    wire hist_clear = !en || restart;

    integer i;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            rct_run     <= {RCT_W{1'b0}};
            rct_ref     <= 1'b0;
            apt_index   <= {APT_W{1'b0}};
            apt_matches <= {APT_W{1'b0}};
            apt_ref     <= 1'b0;
            for (i = 0; i < N; i = i + 1) begin
                live_run[i] <= {LIVE_W{1'b0}};
                live_ref[i] <= 1'b0;
            end
        end else if (hist_clear) begin
            rct_run     <= {RCT_W{1'b0}};
            rct_ref     <= 1'b0;
            apt_index   <= {APT_W{1'b0}};
            apt_matches <= {APT_W{1'b0}};
            apt_ref     <= 1'b0;
            for (i = 0; i < N; i = i + 1) begin
                live_run[i] <= {LIVE_W{1'b0}};
                live_ref[i] <= 1'b0;
            end
        end else begin
            rct_run     <= rct_next;
            rct_ref     <= raw_s;
            apt_ref     <= apt_start ? raw_s : apt_ref;
            apt_matches <= apt_window_done ? {APT_W{1'b0}} : apt_matches_next;
            apt_index   <= apt_window_done ? {APT_W{1'b0}} : apt_index_next;
            for (i = 0; i < N; i = i + 1) begin
                live_run[i] <= live_next[i];
                live_ref[i] <= ring_s[i];
            end
        end
    end

    trng_conditioner #(.K(K)) u_conditioner (
        .clk         (clk),
        .rst_n       (rst_n),
        .sample_bit  (raw_s),
        .sample_valid(en && qualified && !fault),
        .data        (data),
        .data_valid  (data_valid),
        .data_ready  (data_ready),
        .flush       (cond_flush)
    );

endmodule

`default_nettype wire
