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
* Pins: d = the ring node sampled, clk = the sample clock (one sample per
* rising edge), q = the sampled bit, vdd = the cell supply (the bench gives the
* cell its own supply source so its energy can be read on its own).
* Captured-bit path: di = NOT d, ma = di, mb = NOT ma (= d), mc = NOT mb,
* sa = mb (= d), sb = NOT sa, sc = NOT sb (= d), q = NOT NOT sc = d.
.subckt sampler d clk q vdd

*---- data input buffer ---------------------------------------------------
* One minimum-size inverter. It is the whole load the cell presents to the
* ring node (one gate, the same as one ring stage sees), it isolates the ring
* from the latch's charge sharing, and its gain sharpens the ring's slow edge
* (0.3-0.7 ns) before the latch sees it.
XDN di d 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XDP di d vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1

*---- clock buffer: three inverters ---------------------------------------
* ca is the first stage (minimum size, so the CLK pin load is one gate);
* c0 is the buffered clock, the pin's polarity; c1 is its complement,
* re-timed from c0 so both phases leave a full-size stage with the same
* edge rate. c1 lags c0 by one inverter delay.
XCN1 ca clk 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XCP1 ca clk vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XCN2 c0 ca 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1
XCP2 c0 ca vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1
XCN3 c1 c0 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1
XCP3 c1 c0 vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1

*---- master latch: tracks di while c0 = 0, holds while c0 = 1 ------------
* Input gate (on while c0 = 0), two inverters, feedback gate (on while c0 = 1).
XT1N ma c1 di 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XT1P ma c0 di vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XIN1 mb ma 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XIP1 mb ma vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XIN2 mc mb 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XIP2 mc mb vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XT2N mc c0 ma 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XT2P mc c1 ma vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1

*---- slave latch: takes mb while c0 = 1, holds while c0 = 0 --------------
XT3N sa c0 mb 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XT3P sa c1 mb vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XIN3 sb sa 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XIP3 sb sa vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XIN4 sc sb 0 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XIP4 sc sb vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1
XT4N sc c1 sa 0 sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1
XT4P sc c0 sa vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1

*---- output buffer, sized for the 50 fF boundary load --------------------
* q = sc = the captured bit. The first stage is the only load the buffer
* puts on the slave latch.
XON1 q1 sc 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1
XOP1 q1 sc vdd vdd sg13_lv_pmos w=0.60u l=0.15u ng=1 m=1
XON2 q q1 0 0 sg13_lv_nmos w=0.60u l=0.15u ng=1 m=1
XOP2 q q1 vdd vdd sg13_lv_pmos w=1.20u l=0.15u ng=1 m=1
.ends sampler
