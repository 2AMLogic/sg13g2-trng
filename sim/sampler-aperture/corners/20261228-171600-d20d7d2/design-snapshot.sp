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

* sg13g2-trng :: design/sampler -- candidate per-ring sampler cell
*
* CHARACTERIZATION CANDIDATE (issue #31), not a ratified schematic: a
* transmission-gate master-slave D flip-flop in sg13_lv devices with its own
* data input buffer, clock input buffer and output buffer, committed so the
* paired setup/hold aperture bench (sim/sampler-aperture) has a cell to
* measure. Device sizes, the stage list and the reason for each are in
* design/sampler/README.md.
*
* The harness owns models, .temp and the PVT parameters. PDK devices are
* subcircuits and are called with the X prefix, in the order d g s b.
*
* mm_ok (default 1, the PDK's own) reaches every device: under a *_mismatch
* model section 1 lets each device draw its local-mismatch values and 0 holds
* them at nominal. The sampler-aperture bench's mismatch mode (issue #68)
* leaves it at 1 here and passes 0 to the ring, so the spread it measures is
* the sampler's alone.
*
* Pins: d = the ring node sampled, clk = the sample clock (one sample per
* rising edge), q = the sampled bit, vdd = the cell supply (the bench gives the
* cell its own supply source so its energy can be read on its own).
* Captured-bit path: di = NOT d, ma = di, mb = NOT ma (= d), mc = NOT mb,
* sa = mb (= d), sb = NOT sa, sc = NOT sb (= d), q = NOT NOT sc = d.
.subckt sampler d clk q vdd PARAMS: mm_ok=1

*---- data input buffer ---------------------------------------------------
* One minimum-size inverter. It is the whole load the cell presents to the
* ring node (one gate, the same as one ring stage sees), it isolates the ring
* from the latch's charge sharing, and its gain sharpens the ring's slow edge
* (0.3-0.7 ns) before the latch sees it.
XDN di d 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XDP di d vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}

*---- clock buffer: three inverters ---------------------------------------
* ca is the first stage (minimum size, so the CLK pin load is one gate);
* c0 is the buffered clock, the pin's polarity; c1 is its complement,
* re-timed from c0 so both phases leave a full-size stage with the same
* edge rate. c1 lags c0 by one inverter delay.
XCN1 ca clk 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XCP1 ca clk vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XCN2 c0 ca 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XCP2 c0 ca vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XCN3 c1 c0 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XCP3 c1 c0 vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1 mm_ok={mm_ok}

*---- master latch: tracks di while c0 = 0, holds while c0 = 1 ------------
* Input gate (on while c0 = 0), two inverters, feedback gate (on while c0 = 1).
XT1N ma c1 di 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT1P ma c0 di vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIN1 mb ma 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIP1 mb ma vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIN2 mc mb 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIP2 mc mb vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT2N mc c0 ma 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT2P mc c1 ma vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}

*---- slave latch: takes mb while c0 = 1, holds while c0 = 0 --------------
XT3N sa c0 mb 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT3P sa c1 mb vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIN3 sb sa 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIP3 sb sa vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIN4 sc sb 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XIP4 sc sb vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT4N sc c1 sa 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XT4P sc c0 sa vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}

*---- output buffer, sized for the 50 fF boundary load --------------------
* q = sc = the captured bit. The first stage is the only load the buffer
* puts on the slave latch.
XON1 q1 sc 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XOP1 q1 sc vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XON2 q q1 0 0 sg13_lv_nmos w=0.60u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XOP2 q q1 vdd vdd sg13_lv_pmos w=1.20u l=0.15u ng=1 m=1 mm_ok={mm_ok}
.ends sampler
