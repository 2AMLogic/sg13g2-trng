* sg13g2-trng :: design/starved-ring/candidates/l100w030-5s.sp
*
* RE-SIZING CANDIDATE (issue #67), not the committed cell and not a ratified
* schematic.
* Five stages with 1.0 um starves widened to 0.30 um (W/L 0.30/1.00): the 1.0
* um channel the README set aside for its slow period, with the width doubled
* so the starve current, and with it the period, come back toward the
* committed cell's. It separates the starve device's geometry from the starve
* ratio.
*
* Same interface as design/starved-ring/sro_ring.sp, so the jitter-energy bench
* (sim/jitter-energy) measures it with the same decks and calibration: sro_cell
* (in out vdd) and sro_ring (out vdd, with the bench's na and nt). The harness
* owns models, .temp and the PVT parameters (vdd_val). PDK devices are
* subcircuits and are called with the X prefix.
*
* mm_ok (default 1, the PDK's own) reaches every device through sro_cell, as in
* the committed cell: under a *_mismatch model section 1 lets each device draw
* its local-mismatch values and 0 holds them at nominal.
*
* Difference from the committed cell: both starves are W/L 0.30/1.00 instead
* of 0.15/0.50.

*---- delay cell: series-starved inverter --------------------------------
.subckt sro_cell in out vdd PARAMS: mm_ok=1
XMN  out in sn 0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSN sn   vdd 0 0 sg13_lv_nmos w=0.30u l=1.00u ng=1 m=1 mm_ok={mm_ok}
XMP  out in sp vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSP sp   0 vdd vdd sg13_lv_pmos w=0.30u l=1.00u ng=1 m=1 mm_ok={mm_ok}
.ends sro_cell

*---- ring: five cells in a loop ---------------------------------------
* One shunt-current trnoise source per node, in series with a 0 V sense
* source, is the bench's calibrated noise equivalent. With na=0 (the default)
* the sources are off and this is the physical, noise-free netlist.
.subckt sro_ring out vdd PARAMS: na=0 nt=2p mm_ok=1
X1 n1   out  vdd sro_cell mm_ok={mm_ok}
X2 n2   n1   vdd sro_cell mm_ok={mm_ok}
X3 n3   n2   vdd sro_cell mm_ok={mm_ok}
X4 n4   n3   vdd sro_cell mm_ok={mm_ok}
X5 out  n4   vdd sro_cell mm_ok={mm_ok}
Vsen1 n1   sn1 0
Vsen2 n2   sn2 0
Vsen3 n3   sn3 0
Vsen4 n4   sn4 0
Vsen5 out  sn5 0
In1 sn1 0 trnoise {na} {nt}
In2 sn2 0 trnoise {na} {nt}
In3 sn3 0 trnoise {na} {nt}
In4 sn4 0 trnoise {na} {nt}
In5 sn5 0 trnoise {na} {nt}
.ends sro_ring
