* sim/sampler-aperture :: bare-ring stimulus -- the five-stage starved ring
* with no sampler attached
*
* The reference for the loaded period: the same ring, start and deck settings
* as ring.sp without the cell, so the period the sampler's load adds is read
* on one pair of decks. The design netlist (design/starved-ring/sro_ring.sp)
* is injected ahead of this fragment by harness.sampler_aperture.
Vvdd vdd 0 dc {vdd_val}
Xr out vdd sro_ring mm_ok={ring_mm}
.ic v(out)=0
*
* ring_mm / s_mm: the cell's mm_ok, 1 (the PDK's default) unless a bench says otherwise.
