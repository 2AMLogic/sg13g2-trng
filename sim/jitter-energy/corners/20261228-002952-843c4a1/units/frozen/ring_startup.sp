* sim/jitter-energy :: start-up stimulus -- the ring with no forced initial
* condition
*
* The design netlist is injected ahead of this fragment by
* harness.jitter_energy; the harness owns models, .temp, vdd_val and the
* ring's na and nt, and names t_ramp and t_stop (bench.json
* transient.startup_ramp_s and startup_tstop_s). The supply ramps up from
* 0 V the way a supply comes up, and no .ic line sets a node: whether the
* ring starts is the deck's result, not the stimulus's. With na = 0 this is
* the deterministic, noise-free deck; with the calibrated amplitude it
* carries the bench's noise equivalent, the physical case.
Vvdd vdd 0 pwl(0 0 {t_ramp} {vdd_val} {t_stop} {vdd_val})
Xr out vdd sro_ring na={na} nt={nt}
