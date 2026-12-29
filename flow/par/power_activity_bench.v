// SPDX-License-Identifier: Apache-2.0
//
// trng_digital_power_bench -- self-checking Verilog bench that captures the
// switching activity of the routed trng_digital for power analysis
// (flow/par/power_activity.py).
//
// It wraps verification/digital/trng_digital_bench.v unchanged as instance
// ``bench``, whose own ``dut`` is the routed netlist, SDF-annotated at
// ``bench.dut`` by the runner, and drives it from the clock alone, so the
// stimulus is a function of the vector file and nothing else:
//
//   reset    rst_n falls at the first falling edge of clk and rises at the
//            fourth. With +quiescent absent, feed rises on the same edge,
//            so the next rising edge (edge 0) is the first enabled sample.
//   nominal  feed stays high: the DUT takes the vector file's samples
//            (+samples, +count) with data_ready high and stall low.
//   quiescent (+quiescent=1) feed stays low, so enable, raw_in and ring_in
//            stay low: only the clock tree and the idle synchronizers move.
//
// The activity window spans WINDOW_CYCLES rising edges of clk, the edges
// T .. T + WINDOW_CYCLES - 1, where T is the edge that accepts the first
// conditioned word (data_valid and data_ready high on it) or, with
// +window_start=N, edge N since reset: the quiescent run is read at the
// nominal run's T. ``window`` rises at edge T before the clock tree has
// carried T to any flop, and falls at edge T + WINDOW_CYCLES before that
// edge reaches one, so it covers exactly the DUT's response to those
// WINDOW_CYCLES edges.
//
// A generated module, trng_digital_activity_monitor (written by the runner
// from the routed netlist), counts every change of every net of ``bench.dut``
// while ``window`` is high and samples each one at the falling edges of the
// window. When ``done`` rises it writes +activity=PATH: one line per net,
// ``<index> <toggles> <high samples>``, in the monitor's net order, then
// raises ``written`` and reports how many unknown (X or Z) reads it made at
// the window's opening, on any change and at any sample; none is forgotten.
//
// This bench writes +summary=PATH when the window closes:
//
//   window_start_edge   T
//   window_cycles       WINDOW_CYCLES
//   accepted_words      words transferred on edges T .. T + WINDOW_CYCLES - 1
//   valid_edges         edges of the window with data_valid high
//   ready_low_edges     edges of the window with the consumer not ready
//   fault_edges         edges of the window with fault high
//   trip_edges          edges of the window with a nonzero trip_count
//
// The run passes when a window opened and closed, no net read unknown, the
// consumer was ready on every edge of the window and the block neither
// flagged nor tripped; nominally at least one word must transfer, quiescent
// none may. The bench prints POWER_ACTIVITY_PASS or POWER_ACTIVITY_FAIL.

`timescale 1ns/1ps
`default_nettype none

module trng_digital_power_bench;
    localparam integer N             = 3;
    localparam integer K             = 4;
    localparam integer WINDOW_CYCLES = 2048;
    // Qualification, a block and the window, within the vector file.
    localparam integer MAX_EDGES     = 4096;

    reg  rst_n = 1'b1;
    reg  feed  = 1'b0;
    wire clk, raw_bit, raw_valid, data_valid, fault, sync_raw;
    wire [31:0] data;
    wire [2:0]  fault_src;
    wire [15:0] trip_count;
    wire [2:0]  sync_ring;

    reg [1023:0] summary_path;
    integer window_start = -1;
    reg quiescent = 1'b0;
    reg have_window_start = 1'b0;

    initial begin
        if (!$value$plusargs("summary=%s", summary_path)) begin
            $display("POWER_ACTIVITY_FAIL no +summary");
            $finish;
        end
        have_window_start = $value$plusargs("window_start=%d", window_start);
        quiescent = $test$plusargs("quiescent");
    end

    trng_digital_bench #(
        .N    (N),
        .W    (1024),
        .C_RCT(87),
        .C_APT(828),
        .C_LIVE({N{16'd1076}}),
        .K    (K)
    ) bench (
        .rst_n      (rst_n),
        .feed       (feed),
        .stall      (1'b0),
        .enable     (1'b0),
        .clear_fault(1'b0),
        .test_req   (1'b0),
        .raw_in     (1'b0),
        .ring_in    ({N{1'b0}}),
        .data_ready (1'b1),
        .close_log  (1'b0),
        .clk        (clk),
        .raw_bit    (raw_bit),
        .raw_valid  (raw_valid),
        .data       (data),
        .data_valid (data_valid),
        .fault      (fault),
        .fault_src  (fault_src),
        .trip_count (trip_count),
        .sync_raw   (sync_raw),
        .sync_ring  (sync_ring)
    );

    wire ready_eff = bench.ready_eff;

    // Reset from the first falling edge to the fourth.
    integer negedges = 0;
    always @(negedge clk) begin
        negedges = negedges + 1;
        case (negedges)
            1: rst_n <= 1'b0;
            4: begin
                rst_n <= 1'b1;
                if (!quiescent) feed <= 1'b1;
            end
            default: ;
        endcase
    end

    // Edge index since the reset was released: 0 at the first rising edge.
    integer edges = 0;
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) edges <= 0;
        else        edges <= edges + 1;
    end

    reg     started   = 1'b0;
    reg     window    = 1'b0;
    reg     done      = 1'b0;
    integer cycles    = 0;
    integer accepted  = 0;
    integer valid     = 0;
    integer not_ready = 0;
    integer flagged   = 0;
    integer tripped   = 0;
    integer window_at = -1;

    wire opening = !started && !done
        && (have_window_start ? (edges == window_start)
                              : (data_valid === 1'b1 && ready_eff === 1'b1));

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            started   <= 1'b0;
            window    <= 1'b0;
            done      <= 1'b0;
            cycles    <= 0;
            accepted  <= 0;
            valid     <= 0;
            not_ready <= 0;
            flagged   <= 0;
            tripped   <= 0;
            window_at <= -1;
        end else if (!started) begin
            if (edges >= MAX_EDGES) begin
                done <= 1'b1;
            end else if (opening) begin
                started   <= 1'b1;
                window    <= 1'b1;
                cycles    <= 1;
                window_at <= edges;
                if (data_valid === 1'b1) begin
                    accepted <= accepted + 1;
                    valid    <= valid + 1;
                end
            end
        end else if (!done) begin
            if (cycles == WINDOW_CYCLES) begin
                // The response to this edge belongs to the next window.
                window <= 1'b0;
                done   <= 1'b1;
            end else begin
                cycles <= cycles + 1;
                if (data_valid === 1'b1) begin
                    valid <= valid + 1;
                    if (ready_eff === 1'b1) accepted <= accepted + 1;
                end
                if (ready_eff !== 1'b1) not_ready <= not_ready + 1;
                if (fault === 1'b1)      flagged  <= flagged + 1;
                if (trip_count !== 16'd0) tripped <= tripped + 1;
            end
        end
    end

    integer summary_fd = 0;
    always @(posedge done) begin
        #1;
        summary_fd = $fopen(summary_path, "w");
        if (summary_fd == 0) begin
            $display("POWER_ACTIVITY_FAIL cannot open %0s", summary_path);
            $finish;
        end
        $fdisplay(summary_fd, "window_start_edge %0d", window_at);
        $fdisplay(summary_fd, "window_cycles %0d", WINDOW_CYCLES);
        $fdisplay(summary_fd, "accepted_words %0d", accepted);
        $fdisplay(summary_fd, "valid_edges %0d", valid);
        $fdisplay(summary_fd, "ready_low_edges %0d", not_ready);
        $fdisplay(summary_fd, "fault_edges %0d", flagged);
        $fdisplay(summary_fd, "trip_edges %0d", tripped);
        $fclose(summary_fd);
        summary_fd = 0;
    end

    wire monitor_written;
    wire [31:0] x_samples;
    trng_digital_activity_monitor monitor (
        .window   (window),
        .done     (done),
        .written  (monitor_written),
        .x_samples(x_samples)
    );

    always @(posedge monitor_written) begin
        if (window_at < 0) begin
            $display("POWER_ACTIVITY_FAIL no window: quiescent=%0d window_start=%0d", quiescent, window_start);
            $finish;
        end
        if (x_samples != 0) begin
            $display("POWER_ACTIVITY_FAIL %0d unknown reads in the window", x_samples);
            $finish;
        end
        if (not_ready != 0) begin
            $display("POWER_ACTIVITY_FAIL consumer not ready on %0d edges", not_ready);
            $finish;
        end
        if (flagged != 0 || tripped != 0) begin
            $display("POWER_ACTIVITY_FAIL fault on %0d edges, trip_count on %0d", flagged, tripped);
            $finish;
        end
        if (quiescent ? (accepted != 0 || valid != 0) : (accepted == 0)) begin
            $display("POWER_ACTIVITY_FAIL accepted %0d words on %0d valid edges, quiescent=%0d", accepted, valid, quiescent);
            $finish;
        end
        if (window_at + WINDOW_CYCLES > MAX_EDGES) begin
            $display("POWER_ACTIVITY_FAIL window runs past the vector file");
            $finish;
        end
        $display("POWER_ACTIVITY_PASS window %0d +%0d accepted %0d valid %0d", window_at, WINDOW_CYCLES, accepted, valid);
        $finish;
    end

endmodule

`default_nettype wire
