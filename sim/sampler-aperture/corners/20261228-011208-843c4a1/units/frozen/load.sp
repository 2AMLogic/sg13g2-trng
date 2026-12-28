* sim/sampler-aperture :: data-pin load stimulus -- the sampler cell alone,
* its data pin driven by the loaded ring node's edge rates
*
* The design netlist (design/sampler/sampler.sp) is injected ahead of this
* fragment by harness.sampler_aperture; the harness owns models, .temp and
* vdd_val. t_rise and t_fall are the full-swing rise and fall times of the
* loaded ring's output node as the reference deck measured them (10-90 %
* slews scaled to the whole swing), so the charge the data source delivers
* per transition is the charge the ring node delivers to the cell.
* Two up-down cycles; the clock is parked at 0 V (the master transparent, as
* it is for most of every sample period) and the slave starts holding 0.
Vvdd vdd 0 dc {vdd_val}
Vvq qvdd 0 dc {vdd_val}
Vclk clk 0 dc 0
Vd d 0 pwl(0 0 {t_a} 0 {t_a+t_rise} {vdd_val} {t_b} {vdd_val} {t_b+t_fall} 0 {t_a+t_per} 0 {t_a+t_per+t_rise} {vdd_val} {t_b+t_per} {vdd_val} {t_b+t_per+t_fall} 0 {t_stop} 0)
Xs d clk q qvdd sampler mm_ok={s_mm}
Cq q 0 50f
.ic v(xs.sa)=0 v(xs.sb)={vdd_val} v(xs.sc)=0
*
* ring_mm / s_mm: the cell's mm_ok, 1 (the PDK's default) unless a bench says otherwise.
