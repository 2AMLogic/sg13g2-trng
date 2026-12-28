* sim/supply-ripple :: ripple stimulus -- the starved ring on a supply that carries a tone
*
* The design netlist (design/starved-ring/sro_ring.sp, or the candidate the
* bench selected) is injected ahead of this fragment by
* harness.supply_ripple; the harness owns models, .temp and vdd_val, and
* defines na and nt (the ring's noise-equivalent parameters; na=0 is the
* noise-free deck) and the ripple's amp and freq ahead of the include.
*
* The spec's INJ test condition: a sinusoidal source in series with VDD and
* nothing else. Vvdd is the ideal supply at the block pin and Vrip the tone
* vdd - vddc = amp * sin(2 pi freq t), so the ring's supply pin vdd sits at
* vdd_val + amp sin(2 pi freq t): its phase at time t is 2 pi freq t, which
* is how the bench reads the tone back (no tone node is exported). With
* amp = 0 the deck is the same ring without ripple. The ripple is present
* from time zero, and the .ic breaks the symmetry so the deterministic deck
* starts.
Vvdd vddc 0 dc {vdd_val}
Vrip vdd vddc sin(0 {amp} {freq})
Xr out vdd sro_ring na={na} nt={nt}
.ic v(out)=0
