# Cost of a vetted conditioner (spec open item 7, issue #82)

A study, not part of the block: what a serialized AES-128 CBC-MAC conditioner
costs in `sg13g2_stdcell`, set against the CRC-32 conditioner and the `AREA`
target. Nothing here changes `trng_digital`, a spec row or the stretch goal.

**All measured areas are post-synthesis standard-cell area**: the sum of cell
areas, before utilization, clock tree and routing. The `AREA` row bounds the
block's *bounding box*, which is larger than the cell area it holds. The shares
below are therefore also restated as **placed area** (cell area / utilization)
at **0.70**, the named floor for digital standard-cell rows in
[`design-evidence-tiers.md`](https://github.com/2AMLogic/klayout-tools/blob/main/docs/design-evidence-tiers.md),
with 0.85 (its typical value) beside it. The `AREA-EFF` row's 0.40 is not used:
it is a floor for the whole mixed-signal block, and these are digital cells
only, with the analog and integration area budgeted separately. This is
arithmetic, not place and route, and neither utilization has been demonstrated
here: the routed `trng_digital` in [`flow/README.md`](../README.md) was run at
a 40 % utilization target, a setting and not a density limit.

## Answer

- The smallest core built here takes **34,581 µm² of cells (4,765 GE), placed
  at 0.70 49,401 µm²: 124 % of the 0.04 mm² `AREA` target** (102 % at 0.85). It
  reaches 0.70 Mbit/s at 8 MHz, below the 2.0 Mbit/s `RATE` floor.
- The core that meets the `RATE` floor **at the assumed 4 : 1 ratio** takes
  **59,161 µm² of cells (8,152 GE), placed 84,516 µm²: 211 % of the target**
  (174 % at 0.85). Whether 4 : 1 can carry full-entropy credit is not shown
  (see [Rate and full-entropy credit](#rate-and-full-entropy-credit)).
- For comparison, `trng_conditioner` (CRC-32) takes 8,232 µm² of cells (1,134
  GE), placed 11,760 µm²: 29 % of the target (24 % at 0.85).

So neither of these AES cores fits inside 0.04 mm², even alone. This is a
result about these two cores, not about AES: see the comparison with published
sizes below.

The spec's sizing guide (not a row) is tighter still: it holds the digital
section to 0.020 mm² placed, and the small core alone is 2.5 times that at 0.70.
The present digital partition is 17,387 µm² of cells with the CRC-32
conditioner in it. Swapping the conditioner areas, as arithmetic and not as a
synthesis of the combination, gives:

| Digital partition | Cell area (µm²) | Placed at 0.70 (µm²) | Share of 0.04 mm² block target | Multiple of 0.020 mm² digital guide |
|---|---|---|---|---|
| present, with CRC-32 | 17,387 | 24,839 | 62 % | 1.2 |
| with the small AES core | 43,736 | 62,480 | 156 % | 3.1 |
| with the fast AES core | 68,316 | 97,595 | 244 % | 4.9 |

These exclude the analog sources. At 0.85 the multiples of the digital guide
are 1.0, 2.6 and 4.0.

The 62 % in the first row is not headroom. The routed record for this partition
([`flow/par/par.json`](../par/par.json)) is a **46,868 µm² die, 117 % of the
0.04 mm² target as built**, with a 42,424 µm² core at 44.8 % utilization and no
analog source in it. That floorplan was set to a 40 % utilization target, so it
is not the smallest die this partition could have, but no smaller one has been
routed here.

## Compared with published sizes

Open item 7 names gf180-trng's figure (DR-0008), a literature value of
2,400–3,400 GE for a serialized AES-128, with no synthesis run. The lower end
matches Moradi et al. (EUROCRYPT 2011: 2,400 GE, 226 cycles per block). The
small core here is 4,765 GE, **1.4 to 2 times** that.

| AES-128 size | Cell area here (µm²) | Placed at 0.60 | Placed at 0.70 | Placed at 0.85 |
|---|---|---|---|---|
| 2,400 GE (published) | 17,418 | 73 % | 62 % | 51 % |
| 3,400 GE (published) | 24,676 | 103 % | 88 % | 73 % |
| 4,765 GE (`aes_cbcmac_w8`, measured) | 34,581 | 144 % | 124 % | 102 % |

Shares are of 0.04 mm² and count **digital cells only**: no analog source,
guard ring or integration area. At a digital utilization they are therefore a
low estimate of what the block would need. A share over 100 % says the core does
not fit; a share under 100 % does **not** say it does. `AREA` bounds the whole
block's box, and over the 0.40–0.65 utilization range the spec gives for that
level, 2,400–3,400 GE is 67–154 % of the target. So this study does not settle
whether a core of published size would fit `AREA`. It would not fit the digital
sizing guide: swapped into the present partition as above it gives 1.9
(2,400 GE) to 2.4 (3,400 GE) times 0.020 mm² at 0.70. It would also miss `RATE` as measured here, since a
block that takes 226 cycles cannot keep up with one that arrives every 128.

What is in the extra gates was only partly measured. The 284 flip-flops are
1,917 GE; the other 2,848 GE is logic. The published figures are for
hand-optimized AES, while this core adds a CBC-MAC wrapper (sample gathering,
block counter, handshakes, `flush`), reloads its round key from a 128-bit `key`
port, and leaves register sharing to synthesis: ordinary flip-flops with
multiplexers in front, six data sources on `state` and five on `rk`. How much
each of these contributes was not measured.

## Which core, and why

**AES-128 CBC-MAC, not SHA-3.** Keccak-f[1600] has a 1600-bit state. Held in
flip-flops (`sg13g2_dfrbpq_1`, 48.99 µm²) that is 78,382 µm², 196 % of the
target, before any logic. The AES result is large enough that a second study
could be asked for, but SHA-3 cannot come out below it, so it was not built.

**HMAC-SHA-256** (the other vetted function gf180-trng DR-0008 names) is not
in open item 7's wording and was not built either. Over a multi-block message
SHA-256 holds 1024 bits: eight working variables, the eight-word chaining value
and a 16-word message schedule, all 32-bit (FIPS 180-4). In the same
flip-flops that is 50,165 µm², 125 % of the target, before any logic or the
HMAC key handling. So it cannot come out below the small AES core. This floor
does not show it is larger than the fast one (59,161 µm²), and it assumes
flip-flop storage. DR-0008's other name, AES-CMAC, is CBC-MAC plus subkey
handling.

Two datapath widths were built, because the smallest one cannot keep up with
one sample per clock:

| Core | Datapath | S-boxes | Input buffer |
|---|---|---|---|
| [`aes_cbcmac_w8`](rtl/aes_cbcmac_w8.v) | 8-bit SubBytes and key schedule, one 32-bit MixColumns | 1 | none; samples are not taken while it encrypts |
| [`aes_cbcmac_w32`](rtl/aes_cbcmac_w32.v) | 32-bit round column | 4, shared with the key schedule | 128 bits; no sample is lost with `data_ready` high |

Each was built with two S-boxes: the 256-entry table and a GF((2⁴)²) form
(both generated by [`gen_sbox.py`](gen_sbox.py)). The headline figures use the
smaller, composite one. It saves only 2 % (w8) and 5 % (w32), so the S-box
form does not decide the answer.

## Figures

| Configuration | Cell area (µm²) | mm² | Share of 0.04 mm² | Cells | Registers | Flip-flop area (µm²) |
|---|---|---|---|---|---|---|
| `trng_conditioner` (CRC-32, K = 4) | 8,232 | 0.0082 | 20.6 % | 416 | 106 | 5,193 |
| `aes_cbcmac_w8`, composite | 34,581 | 0.0346 | 86.5 % | 2327 | 284 | 13,913 |
| `aes_cbcmac_w8`, table | 35,265 | 0.0353 | 88.2 % | 2443 | 284 | 13,913 |
| `aes_cbcmac_w32`, composite | 59,161 | 0.0592 | 147.9 % | 3984 | 413 | 20,232 |
| `aes_cbcmac_w32`, table | 62,053 | 0.0621 | 155.1 % | 4502 | 413 | 20,232 |

The same configurations in gate equivalents (`sg13g2_nand2_1`, 7.2576 µm²)
and as placed area, as shares of 0.04 mm². The 0.60 column is there only for
comparison with gf180-trng DR-0008 (AES-128 placed at 60 %, 88–124 % of a
0.05 mm² budget): it is gf180's basis, not this partition's.

| Configuration | GE | Placed at 0.70 | Placed at 0.85 | Placed at 0.60 (gf180 basis) |
|---|---|---|---|---|
| `trng_conditioner` (CRC-32, K = 4) | 1,134 | 29 % | 24 % | 34 % |
| `aes_cbcmac_w8`, composite | 4,765 | 124 % | 102 % | 144 % |
| `aes_cbcmac_w8`, table | 4,859 | 126 % | 104 % | 147 % |
| `aes_cbcmac_w32`, composite | 8,152 | 211 % | 174 % | 247 % |
| `aes_cbcmac_w32`, table | 8,550 | 222 % | 183 % | 259 % |

What each area includes:

- `trng_conditioner`: the CRC-32 LFSR, the block counter and handshake, and a
  **two-word output FIFO** (64 of its registers).
- AES cores: the cipher, key schedule, block counter and handshake, and (w32
  only) the input buffer. They have **no output FIFO**: the 128-bit tag stays
  in the state register and leaves as four 32-bit words, and the core does not
  start the next message until they are taken. Adding the FIFO behaviour of
  the CRC block would cost more.
- The AES key is an input port. A hard-wired key would let synthesis trim
  some logic; this was not measured.

| Core | Raw bits in / bits out per message | Cycles per conditioned block | Rate at 8 MHz |
|---|---|---|---|
| `trng_conditioner` | 128 / 32 | 128 | 2.0 Mbit/s |
| `aes_cbcmac_w8` | 512 / 128 | 1460 (4 × (128 gather + 236 encrypt) + 4 out) | 0.70 Mbit/s |
| `aes_cbcmac_w32` | 512 / 128 | 512 (input-limited; each AES block takes 51) | 2.0 Mbit/s |

A "conditioned block" is one CBC-MAC message: 4 AES blocks in, one 128-bit tag
out. For the AES cores the cycle counts are the spacing of successive tags:
`run_bench.py` prints it over three back-to-back messages (samples offered every
cycle, `data_ready` high) and fails unless it is 1460 and 512, on the RTL and,
with `--gate`, on the netlists. Both follow from the state machines: w8 takes no
sample while encrypting, so 4 × (128 + 236) + 4; w32 encrypts a block in 51
cycles, inside the 128 the next takes to arrive, so 4 × 128. The CRC-32 figure
is not measured by this study.

**The 512-in / 128-out ratio is an assumption**, chosen to match the CRC-32's
4 : 1. It is not an entropy claim; how many raw bits a vetted conditioner
needs for full-entropy credit depends on a min-entropy bound that is not yet
derived (open item 8). The number of AES blocks is the `BLOCKS` parameter and
barely affects area, but it does affect rate: the w32 core delivers 8 / BLOCKS
Mbit/s at 8 MHz, so **any message longer than 4 blocks misses the `RATE`
floor** unless the clock rises.

### Rate and full-entropy credit

A vetted conditioner is only needed for the `H-COND` stretch, full-entropy
credit. [SP 800-90C](https://doi.org/10.6028/NIST.SP.800-90C) §3.2.2.2 asks
for `output_len` + 64 bits of min-entropy into each conditioner output that is
to have full entropy: 192 bits for a 128-bit tag. At 512 samples per tag that
needs a joint bound over the block averaging at least **0.375 bit/sample**.
The `H-RAW` floor (0.50, a target) would satisfy it, but no such bound has been
derived or measured (open items 8 and 10). A weaker bound needs more than 512
samples per tag, and then the w32 core, which is input-limited, falls below
2.0 Mbit/s at 8 MHz. So this study does not show that any configuration built
meets both `RATE` and the stretch.

### Timing at 8 MHz (125 ns)

`klt sta`, pre-layout: wire-load model, ideal clock. Setup and hold are the
worst slack in ns; `fmax` is OpenROAD's estimate in MHz. No configuration has a
setup, hold, transition or capacitance violation.

| Configuration | typ 1.20 V 25 °C: setup / hold / fmax | slow 1.08 V 125 °C | fast 1.32 V −40 °C |
|---|---|---|---|
| `trng_conditioner` | 122.87 / 0.30 / 469.9 | 121.61 / 0.48 / 295.3 | 123.61 / 0.20 / 717.7 |
| `aes_cbcmac_w8`, composite | 114.41 / 0.34 / 94.4 | 108.32 / 0.55 / 59.9 | 118.24 / 0.22 / 148.0 |
| `aes_cbcmac_w8`, table | 120.08 / 0.34 / 203.1 | 117.16 / 0.55 / 127.6 | 121.83 / 0.22 / 315.7 |
| `aes_cbcmac_w32`, composite | 112.81 / 0.35 / 82.1 | 105.86 / 0.56 / 52.3 | 117.25 / 0.23 / 129.1 |
| `aes_cbcmac_w32`, table | 118.63 / 0.35 / 156.9 | 114.89 / 0.56 / 98.9 | 120.88 / 0.23 / 242.6 |

The `fmax` of the CRC-32 row (wire-load model `2k`) is not directly comparable
with the AES rows (`10k`).

The composite S-box is smaller but slower. Every report marks its constraint
coverage `incomplete`, as the block's own STA record does: ports have no
arrival budget, so these are register-to-register slacks.

## Test vectors and how they map

The cores compute CBC-MAC with a zero initial value. Byte 0 of a block is
bits [127:120], and the first sample is bit 127.

- **FIPS 197 Appendix B and C.1** (`BLOCKS = 1`): a one-block CBC-MAC with a
  zero IV is the AES-128 cipher itself.
- **SP 800-38A F.2.1, CBC-AES128** (`BLOCKS = 4`): that mode starts from the
  IV `00 01 … 0f`, not from zero. The IV is folded into the first block, so
  CBC-MAC over (P1 ⊕ IV, P2, P3, P4) is the published last ciphertext block
  C4, `3ff1caa1681fac09120eca307586e1a7`. The message is sent twice, so the
  second tag also shows that the chaining value was cleared.

CMAC vectors are not used; CMAC is a different function. This is a check
against published vectors, not a CAVP validation.

Each vector runs plain, with random stalls on both handshakes, and with a
`flush` part way through. Both cores, both S-boxes, RTL and all four mapped
netlists (with the PDK cell models, zero delay) match.

**Negative controls.** A copy of each core with one S-box entry wrong
(`0x19`, which FIPS 197 Appendix B looks up in round 1) fails that vector. A
copy with the first round constant wrong fails every vector. A wrong entry
that no vector happens to read would pass: these vectors do not cover all 256
entries. The two S-box forms are generated from the field arithmetic, and
`gen_sbox.py --check` binds the committed files to it.

## Reproducing

```sh
python3 flow/conditioner-study/gen_sbox.py --check
python3 flow/conditioner-study/run_bench.py          # RTL and negative controls (iverilog)
python3 flow/conditioner-study/run_flow.py           # synthesis and STA (PDK, Yosys, OpenROAD, uvx)
python3 flow/conditioner-study/run_bench.py --gate   # mapped netlists (PDK cell models)
```

`run_flow.py` uses the `klt` pin of `layout/toolchain.json` and the settings
of `flow/synthesize-request.json` and `flow/sta-request.json`. One setting
follows the area: the wire-load model comes from the library's
`4_metls_routing` table (`2k` for the CRC-32 block, `10k` for the AES cores).
Requests are in [`requests/`](requests), reports in [`reports/`](reports)
(each synthesis report carries `netlist_sha256`) and netlists in
[`netlists/`](netlists). `verification/tests/test_conditioner_study.py` checks
on a cold checkout that the reports still describe these sources and netlists
and that the area tables above match them.

## Limits

- These are two hand-written cores, not area-optimized ones. Each is one
  point, not a lower bound for AES. Making the register multiplexing explicit
  by hand was tried and came out larger than what Yosys does from this RTL.
- Flip-flops alone are 40 % of the small core. Sharing registers with the rest
  of the block, latch or memory storage, and clock gating were not explored.
- No place and route, no power figure, no side-channel consideration.
