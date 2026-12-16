# flow

Synthesis and place-and-route recipes (Yosys, OpenROAD), driven through klt.

## Structural power delivery (T1 item 11)

**Every `klt place-and-route` request in this directory carries a `power`
block, and every digital claim built on one is gated on three reads, not
one.** Without `request.power`, `klt place-and-route` still reaches
`target_stage: "route"` and reports `status: "ok"` having run no `tapcell`,
no `global_connect`, no `pdngen` and no filler placement — the routed DEF
has no `SPECIALNETS` section at all, and gate-level LVS still reports
`match`, because a signal-only compare has nothing to say about power. That
is the exact shape `sky130-fpga#41` and `sky130-usb2-phy#59` shipped with.

**`power.row_rail.emitted: true` in a response is not evidence of a PDN
either.** It is a `sky130_fd_sc_hd`-only routing-obstruction fallback
(klayout-tools issue #1442): a real, drawn row-rail shape that keeps the
router from treating a standard cell's own `VPWR`/`VGND` rail as open space
even when `request.power` was omitted entirely. It draws no strap grid, runs
no `tapcell`, and inserts no filler — `emitted: true` only means the
fallback fired, never that a PDN exists.

Record all three checks for the same routed digital revision:

1. **`power.pdn: true`** in the routed P&R response. On the pinned
   `sg13g2_stdcell` library, require `power.tapless: true` and
   `power.tapcell_master: null`. The
   [SG13G2 PDN preset](https://github.com/2AMLogic/klayout-tools/blob/7e828bd942921e45841a7eec6bd02011212700d8/docs/cli/place-and-route.md#sg13g2_stdcell-a-supported-pdn-with-no-tapcell-step-issues-1784-2441)
   (`"power": {"preset": "sg13g2"}`) provides the Metal1 rails and
   TopMetal1/TopMetal2 straps for this library.
2. **`power_connectivity.status: "match"`** in a `klt lvs` response — which
   requires `reference.form: "gate-level-verilog"`, the only reference form
   for which `klt lvs` runs the power/ground half of the compare at all.
   Gate on **both** `status` and `power_connectivity.status`; the exit code
   reflects the signal verdict only.
3. **A `klt erc` supply and tie read** on the routed GDS. Declare
   `power_net` and `ground_net` as supplies over all strap layers.
   Include the well/substrate checks with the actual tie geometry and its
   intended supply nets. Require one electrical island per supply,
   zero supply shorts, and zero `missing_tie`. Keep the tie declarations
   with the report so the checked coverage can be inspected.

The pinned standard-cell library has no separate tap or endcap masters.
Inspect the actual cell GDS for body ties before routing. If they do not
cover the design, include verified tie structures and check them on the
routed layout before closing the PDN row.
