* sim/jitter-energy :: ring stimulus -- the five-stage series-starved ring
*
* The design netlist (design/starved-ring/sro_ring.sp) is injected ahead of
* this fragment by harness.jitter_energy; the harness owns models, .temp and
* vdd_val and defines na and nt ahead of the include (both are the ring
* subcircuit's noise-equivalent parameters; na=0 is the noise-off control).
* The .ic breaks the symmetry so the deterministic deck starts.
Vvdd vdd 0 dc {vdd_val}
Xr out vdd sro_ring na={na} nt={nt}
.ic v(out)=0
