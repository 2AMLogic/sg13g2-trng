* sg13g2-trng :: ro-smoke -- sg13_lv five-stage inverter ring (SMOKE FIXTURE, issue #3)
*
* Hand-written netlist fragment for the harness smoke, not a design/ netlist:
* it exists to prove that the pinned PDK's sg13_lv corner and mismatch
* includes load and switch under the harness, and to hand the jitter
* estimator a real simulator waveform. It is noiseless on purpose -- the
* deterministic transient is the zero-noise negative control the smoke grades
* (a noiseless oscillation must NOT be credited with entropy).
*
* The harness owns models, .temp, the PVT parameters (vdd_val, vdd_nom,
* temp_c) and the .control block. PDK devices are subcircuits and are called
* with the X prefix, as every sibling SG13G2 netlist does.
.subckt ro_inv in out vdd
XMN out in 0 0 sg13_lv_nmos w=0.35u l=0.15u ng=1 m=1
XMP out in vdd vdd sg13_lv_pmos w=0.70u l=0.15u ng=1 m=1
.ends

Vvdd vdd 0 dc {vdd_val}

X1 out n2 vdd ro_inv
X2 n2 n3 vdd ro_inv
X3 n3 n4 vdd ro_inv
X4 n4 n5 vdd ro_inv
X5 n5 out vdd ro_inv

.ic v(out)=0 v(n2)={vdd_val}
