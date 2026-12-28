* sg13g2-trng :: design/starved-ring/candidates/l050-3s-puw090.sp
*
* OUTPUT-STAGE CANDIDATE (issue #79), not the committed cell and not a ratified
* schematic.
* Three stages of the committed delay cell with the pull-up starve widened from
* 0.15 um to 0.90 um (W/L 0.90/0.50); the pull-down starve is unchanged
* (W/L 0.15/0.50). Loaded by the candidate sampler, l050-3s reaches only 80 to
* 87 % of VDD on the high side: its 0.15 um pull-up starve cannot charge the
* sampler's input (about 1 fF) in the half-period. This is the second size of
* the wider-pull-up form, chosen after single-deck debug probes (not evidence, no
* record) suggested that the first, 0.30 um (l050-3s-puw030.sp), falls short of
* the sampler bench's 90 %. Both sizes are still to be measured by both benches.
* Six times the width passes about six times the pull-up current, and shortens
* the ring's period: the rise gets faster, so the half-period in which the node
* has to charge gets shorter too.
*
* Same interface as design/starved-ring/sro_ring.sp, so both cell benches
* measure it with the same decks: sro_cell (in out vdd) and sro_ring (out vdd,
* with the jitter-energy bench's na and nt). The harness owns models, .temp
* and the PVT parameters (vdd_val). PDK devices are subcircuits and are called
* with the X prefix.
*
* mm_ok (default 1, the PDK's own) reaches every device through sro_cell, as in
* the committed cell: under a *_mismatch model section 1 lets each device draw
* its local-mismatch values and 0 holds them at nominal.
*
* Difference from l050-3s: the pull-up starve XMSP is W/L 0.90/0.50 instead of
* 0.15/0.50. Nothing else changes.

*---- delay cell: series-starved inverter --------------------------------
.subckt sro_cell in out vdd PARAMS: mm_ok=1
XMN  out in sn 0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u ng=1 m=1 mm_ok={mm_ok}
XMP  out in sp vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}
XMSP sp   0 vdd vdd sg13_lv_pmos w=0.90u l=0.50u ng=1 m=1 mm_ok={mm_ok}
.ends sro_cell

*---- ring: three cells in a loop --------------------------------------
* One shunt-current trnoise source per node, in series with a 0 V sense
* source, is the bench's calibrated noise equivalent. With na=0 (the default)
* the sources are off and this is the physical, noise-free netlist.
.subckt sro_ring out vdd PARAMS: na=0 nt=2p mm_ok=1
X1 n1   out  vdd sro_cell mm_ok={mm_ok}
X2 n2   n1   vdd sro_cell mm_ok={mm_ok}
X3 out  n2   vdd sro_cell mm_ok={mm_ok}
Vsen1 n1   sn1 0
Vsen2 n2   sn2 0
Vsen3 out  sn3 0
In1 sn1 0 trnoise {na} {nt}
In2 sn2 0 trnoise {na} {nt}
In3 sn3 0 trnoise {na} {nt}
.ends sro_ring
