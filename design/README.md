# design

Pre-layout design data. Schematics are drawn with xschem; until a cell has a
schematic, its netlist is a hand-written SPICE fragment and says so.

- [`starved-ring/`](starved-ring/README.md) — the candidate series-starved
  delay cell (`sro_cell`) and a five-stage ring built from it
  ([`sro_ring.sp`](starved-ring/sro_ring.sp)): the jitter-energy bench's
  characterization target, with a design note giving the stage count, the
  device sizes and the reason for each.
