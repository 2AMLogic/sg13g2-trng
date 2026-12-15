// SPDX-License-Identifier: Apache-2.0
//
// trng_health_test -- continuous health tests for the TRNG's raw tap.
//
// NIST SP 800-90B section 4.4: the Repetition Count Test (4.4.1) and the
// Adaptive Proportion Test (4.4.2), run on the raw sample stream, with a
// sticky fault flag that only a reset clears.
//
// This module is the verification fixture the harness bootstrap (issue #3)
// checks against the independent reference models in
// verification/health_model.py: cocotb drives it and the model with the same
// stream and requires identical fault timing
// (verification/health_test/test_health_test.py).
//
// C_RCT, C_APT and W are `define-overridable parameters. The defaults below
// are the FIXTURE values of verification/health_test_fixture.json, not
// ratified numbers: issue #1 owns the entropy assumption, alpha and window
// they are derived from (health_model.py: c_rct, c_apt). A bench that wants
// other values defines TRNG_HEALTH_C_RCT / TRNG_HEALTH_C_APT / TRNG_HEALTH_W
// on the simulator command line; nothing in the RTL depends on them.
//
//   RCT  a counter of consecutive identical samples trips fault_rct exactly
//        when the run reaches C_RCT samples. The counter then saturates, so a
//        tap stuck for far longer produces one trip, not one every C_RCT.
//   APT  non-overlapping windows of W samples. The first sample of a window
//        is its reference and counts as one match; fault_apt trips on the
//        window's Wth sample when the reference recurred at least C_APT
//        times, and a fresh window starts on the very next sample.
//   fault = fault_rct | fault_apt, latched until rst_n.
//   raw_valid low holds all state: no sample is absorbed that cycle.

`default_nettype none

`ifndef TRNG_HEALTH_C_RCT
`define TRNG_HEALTH_C_RCT 41
`endif
`ifndef TRNG_HEALTH_C_APT
`define TRNG_HEALTH_C_APT 793
`endif
`ifndef TRNG_HEALTH_W
`define TRNG_HEALTH_W 1024
`endif

module trng_health_test #(
    parameter integer C_RCT = `TRNG_HEALTH_C_RCT,
    parameter integer C_APT = `TRNG_HEALTH_C_APT,
    parameter integer W     = `TRNG_HEALTH_W
) (
    input  wire clk,
    input  wire rst_n,
    input  wire raw_bit,
    input  wire raw_valid,
    output reg  fault_rct,
    output reg  fault_apt,
    output wire fault
);

    localparam integer RCT_W = (C_RCT <= 1) ? 1 : $clog2(C_RCT + 1);
    localparam integer APT_W = (W <= 1) ? 1 : $clog2(W + 1);

    localparam [RCT_W-1:0] C_RCT_W = C_RCT[RCT_W-1:0];
    localparam [APT_W-1:0] C_APT_W = C_APT[APT_W-1:0];
    localparam [APT_W-1:0] W_W     = W[APT_W-1:0];

    reg [RCT_W-1:0] rct_run;
    reg             rct_ref;
    reg [APT_W-1:0] apt_index;
    reg [APT_W-1:0] apt_matches;
    reg             apt_ref;

    wire             rct_same   = (rct_run != {RCT_W{1'b0}}) && (raw_bit == rct_ref);
    wire [RCT_W-1:0] rct_next   = rct_same ? ((rct_run == C_RCT_W) ? rct_run : rct_run + 1'b1)
                                           : {{(RCT_W-1){1'b0}}, 1'b1};
    wire             rct_trip   = (rct_next == C_RCT_W) && (rct_run != C_RCT_W);

    wire             apt_start        = (apt_index == {APT_W{1'b0}});
    wire [APT_W-1:0] apt_matches_next = apt_start ? {{(APT_W-1){1'b0}}, 1'b1}
                                                  : apt_matches + {{(APT_W-1){1'b0}}, (raw_bit == apt_ref)};
    wire [APT_W-1:0] apt_index_next   = apt_index + 1'b1;
    wire             apt_window_done  = (apt_index_next == W_W);
    wire             apt_trip         = apt_window_done && (apt_matches_next >= C_APT_W);

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            rct_run     <= {RCT_W{1'b0}};
            rct_ref     <= 1'b0;
            apt_index   <= {APT_W{1'b0}};
            apt_matches <= {APT_W{1'b0}};
            apt_ref     <= 1'b0;
            fault_rct   <= 1'b0;
            fault_apt   <= 1'b0;
        end else if (raw_valid) begin
            rct_run  <= rct_next;
            rct_ref  <= raw_bit;
            fault_rct <= fault_rct | rct_trip;

            apt_ref     <= apt_start ? raw_bit : apt_ref;
            apt_matches <= apt_window_done ? {APT_W{1'b0}} : apt_matches_next;
            apt_index   <= apt_window_done ? {APT_W{1'b0}} : apt_index_next;
            fault_apt   <= fault_apt | apt_trip;
        end
    end

    assign fault = fault_rct | fault_apt;

endmodule

`default_nettype wire
