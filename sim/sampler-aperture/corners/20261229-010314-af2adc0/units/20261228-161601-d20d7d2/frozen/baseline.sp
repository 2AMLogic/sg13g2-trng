* Settled-data clock-to-Q control for one PVT tuple and toggle direction.
* The master sees its final data rail at the DC operating point. The slave
* starts at the opposite rail and samples with the sweep's clock and Q load.
Vvq qvdd 0 dc {vdd_val}
Vd d 0 dc {(1-old)*vdd_val}
Vclk clk 0 pwl(0 0 {t_clk-t_half} 0 {t_clk+t_half} {vdd_val} {t_clk+t_half+t_high} {vdd_val} {t_clk+3*t_half+t_high} 0 {t_stop} 0)
Xs d clk q qvdd sampler mm_ok={s_mm}
Cq q 0 50f
.ic v(xs.sa)={old*vdd_val} v(xs.sb)={(1-old)*vdd_val} v(xs.sc)={old*vdd_val}
