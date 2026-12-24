* sim/sampler-aperture :: static stimulus -- the sampler cell alone with its
* data pin and clock held, for the cell's leakage
*
* The design netlist (design/sampler/sampler.sp) is injected ahead of this
* fragment by harness.sampler_aperture; the harness owns models, .temp and
* vdd_val. d_lev is the data level (0 or vdd_val); the slave starts holding
* the same bit, the settled state the cell rests in between samples.
Vvdd vdd 0 dc {vdd_val}
Vvq qvdd 0 dc {vdd_val}
Vclk clk 0 dc 0
Vd d 0 dc {d_lev}
Xs d clk q qvdd sampler mm_ok={s_mm}
Cq q 0 50f
.ic v(xs.sa)={d_lev} v(xs.sb)={vdd_val-d_lev} v(xs.sc)={d_lev}
*
* ring_mm / s_mm: the cell's mm_ok, 1 (the PDK's default) unless a bench says otherwise.
