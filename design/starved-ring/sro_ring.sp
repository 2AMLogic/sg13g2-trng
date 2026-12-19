* sg13g2-trng :: design/starved-ring -- candidate series-starved delay cell and ring
*
* CHARACTERIZATION CANDIDATE (issue #24), not a ratified schematic: a five-stage
* ring of series-starved sg13_lv inverters, committed so the jitter-energy bench
* (sim/jitter-energy) has a delay cell to measure. Device sizes and the reason
* for each are in design/starved-ring/README.md.
*
* The harness owns models, .temp and the PVT parameters (vdd_val). PDK devices
* are subcircuits and are called with the X prefix.
*
*---- delay cell: series-starved inverter ---------------------------------
* One sg13_lv inverter with a weak nMOS in series with its pull-down and a weak
* pMOS in series with its pull-up. The starve devices are always on (gates at
* the rails): the cell needs no bias pin and the starve ratio is set by geometry
* alone. Their long channel cuts the discharge current to roughly a fifth, so
* the edge is slow and the ring period is about 1 ns at nominal.
.subckt sro_cell in out vdd
XMN  out in sn 0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u ng=1 m=1
XMP  out in sp vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XMSP sp   0 vdd vdd sg13_lv_pmos w=0.15u l=0.50u ng=1 m=1
.ends sro_cell

*---- ring: five cells in a loop ------------------------------------------
* One shunt-current trnoise source per node, in series with a 0 V sense
* source, is the bench's calibrated noise equivalent. With na=0 (the default)
* the sources are off and this is the physical, noise-free netlist: a plain
* transient of the device models carries no device noise.
.subckt sro_ring out vdd PARAMS: na=0 nt=2p
X1 n1 out vdd sro_cell
X2 n2 n1  vdd sro_cell
X3 n3 n2  vdd sro_cell
X4 n4 n3  vdd sro_cell
X5 out n4 vdd sro_cell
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
