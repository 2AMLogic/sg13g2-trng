* sg13g2-trng :: design/starved-ring/candidates/l050-3s.sp
*
* RE-SIZING CANDIDATE (issue #67), not the committed cell and not a ratified
* schematic.
* Three stages of the committed delay cell (W/L 0.15/0.50 starves, unchanged).
* E_cycle and T_0 both scale with the stage count, and the ring count goes as
* E_cycle * T_0 / a, so it should fall as the square of the stage count if a
* is a property of the cell and the three-stage loop starts and runs rail to
* rail.
*
* Same interface as design/starved-ring/sro_ring.sp, so the jitter-energy bench
* (sim/jitter-energy) measures it with the same decks and calibration: sro_cell
* (in out vdd) and sro_ring (out vdd, with the bench's na and nt). The harness
* owns models, .temp and the PVT parameters (vdd_val). PDK devices are
* subcircuits and are called with the X prefix.
*
* Difference from the committed cell: the ring has three cells in the loop
* instead of five; the cell is the committed one.

*---- delay cell: series-starved inverter --------------------------------
.subckt sro_cell in out vdd
XMN  out in sn 0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u ng=1 m=1
XMP  out in sp vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XMSP sp   0 vdd vdd sg13_lv_pmos w=0.15u l=0.50u ng=1 m=1
.ends sro_cell

*---- ring: three cells in a loop --------------------------------------
* One shunt-current trnoise source per node, in series with a 0 V sense
* source, is the bench's calibrated noise equivalent. With na=0 (the default)
* the sources are off and this is the physical, noise-free netlist.
.subckt sro_ring out vdd PARAMS: na=0 nt=2p
X1 n1   out  vdd sro_cell
X2 n2   n1   vdd sro_cell
X3 out  n2   vdd sro_cell
Vsen1 n1   sn1 0
Vsen2 n2   sn2 0
Vsen3 out  sn3 0
In1 sn1 0 trnoise {na} {nt}
In2 sn2 0 trnoise {na} {nt}
In3 sn3 0 trnoise {na} {nt}
.ends sro_ring
