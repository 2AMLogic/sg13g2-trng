* sg13g2-trng :: design/starved-ring/candidates/l050-3s-ob.sp
*
* OUTPUT-STAGE CANDIDATE (issue #79), not the committed cell and not a ratified
* schematic.
* Three stages of the committed delay cell (the l050-3s ring, starves
* unchanged at W/L 0.15/0.50) with an unstarved minimum-size inverter between
* the ring and the out pin. The ring itself is l050-3s; only the out pin is
* now driven hard, so a sampler load on it is charged by a plain inverter
* instead of by a starved node.
*
* Same interface as design/starved-ring/sro_ring.sp, so both cell benches
* take it unchanged: sro_cell (in out vdd) and sro_ring (out vdd, with the
* jitter-energy bench's na and nt). One deck difference: out is not a loop
* node here, so the decks' ".ic v(out)=0" does not start the ring, and the
* harness adds ".ic v(xr.n1)=0" (sim/harness/ring_start.py). The unforced
* start-up decks set no initial condition, as for every ring. The harness owns
* models, .temp and the PVT parameters (vdd_val). PDK devices are subcircuits
* and are called with the X prefix.
*
* mm_ok (default 1, the PDK's own) reaches every device, the output inverter's
* included: under a *_mismatch model section 1 lets each device draw its
* local-mismatch values and 0 holds them at nominal.
*
* What is measured where. out is the output inverter's output, not a ring
* node: both benches read v(out), so the swing, the period and the jitter are
* the inverter's output's. The ring's nodes are n1, n2 and n3.
*
* Differences from l050-3s:
*   - the loop is n1 -> n2 -> n3 -> n1, and the out pin is the output
*     inverter XON/XOP, sized as the committed cell's switching devices
*     (nMOS 0.15/0.15, pMOS 0.30/0.15) with no starve devices;
*   - the ring's node n3 carries the output inverter's gate (about 0.8 fF) in
*     place of whatever load the out pin carried.
*
* Noise: the bench's calibrated sources sit on the three ring nodes only. The
* output inverter is not a ring stage, the bench calibrates sro_cell alone, and
* no source is injected on out: the output inverter's own device noise is not
* modelled. It is one plain inverter outside the loop, so its noise is not
* accumulated; the jitter measured at out is the ring's.

*---- delay cell: series-starved inverter --------------------------------
.subckt sro_cell in out vdd PARAMS: mm_ok=1
XMN  out in sn 0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u ng=1 m=1 mm_ok={mm_ok}
XMP  out in sp vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSP sp   0 vdd vdd sg13_lv_pmos w=0.15u l=0.50u ng=1 m=1 mm_ok={mm_ok}
.ends sro_cell

*---- ring: three cells in a loop, an output inverter on n3 --------------
* One shunt-current trnoise source per ring node, in series with a 0 V sense
* source, is the bench's calibrated noise equivalent. With na=0 (the default)
* the sources are off and this is the physical, noise-free netlist.
.subckt sro_ring out vdd PARAMS: na=0 nt=2p mm_ok=1
X1 n1   n3   vdd sro_cell mm_ok={mm_ok}
X2 n2   n1   vdd sro_cell mm_ok={mm_ok}
X3 n3   n2   vdd sro_cell mm_ok={mm_ok}
Vsen1 n1   sn1 0
Vsen2 n2   sn2 0
Vsen3 n3   sn3 0
In1 sn1 0 trnoise {na} {nt}
In2 sn2 0 trnoise {na} {nt}
In3 sn3 0 trnoise {na} {nt}
XON out n3 0   0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XOP out n3 vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
.ends sro_ring
