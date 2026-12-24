* sim/jitter-energy :: cell stimulus -- one sro_cell at its slewing operating point
*
* The design netlist (design/starved-ring/sro_ring.sp) is injected ahead of
* this fragment by harness.jitter_energy; the harness owns models, .temp and
* vdd_val. The input is driven to a rail (vin_frac 1 = VDD: the pull-down
* transition; 0 = VSS: the pull-up) and an ideal inductor holds the output at
* mid-supply: the stage stands where its output crosses the threshold while
* the simulator evaluates its noise and its output impedance. An ideal
* inductor has no noise of its own and is an open circuit above its
* low-frequency resonance, so v(out) sees the cell's own impedance in the
* calibration band. Ical is the .noise input reference (1 A AC) and the
* impedance probe for the .ac deck.
Vvdd vdd 0 dc {vdd_val}
Vin in 0 dc {vdd_val*vin_frac}
Vhold hold 0 dc {vdd_val/2}
Lhold out hold 10
Ical out 0 dc 0 ac 1
Xc in out vdd sro_cell
