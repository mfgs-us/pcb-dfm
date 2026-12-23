"""KiCad project -> DesignData adapter (Tier 1: design-data only)."""

from __future__ import annotations

import math
import pathlib

import pytest

from pcb_dfm.ingest.design_data import load_design_data
from pcb_dfm.ingest.design_intel import build_pad_net_index

# A minimal but realistic KiCad 6/7-style board: 2-copper stackup, four nets,
# a net class, a routed diff pair, and two placed footprints.
_BOARD = """
(kicad_pcb (version 20221018) (generator pcbnew)
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (setup
    (stackup
      (layer "F.SilkS" (type "Top Silk Screen"))
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "USB_DP")
  (net 3 "USB_DN")
  (net_class "HighSpeed" "USB diff pair"
    (clearance 0.2) (trace_width 0.25) (diff_pair_width 0.2) (diff_pair_gap 0.2)
    (add_net "USB_DP") (add_net "USB_DN"))
  (footprint "Resistor_SMD:R_0402_1005Metric" (layer "F.Cu")
    (at 100 50 90)
    (property "Reference" "R1")
    (property "Value" "10k"))
  (footprint "Capacitor_SMD:C_0402" (layer "B.Cu")
    (at 120 60 0)
    (property "Reference" "C1")
    (property "Value" "100nF"))
  (segment (start 100 50) (end 110 50) (width 0.2) (layer "F.Cu") (net 2))
  (segment (start 100 50.3) (end 110 50.3) (width 0.2) (layer "F.Cu") (net 3))
)
"""


def _write_project(tmp_path) -> pathlib.Path:
    d = tmp_path / "proj"
    d.mkdir()
    (d / "proj.kicad_pcb").write_text(_BOARD, encoding="utf-8")
    return d


def test_loads_from_project_dir(tmp_path):
    dd = load_design_data(_write_project(tmp_path))
    assert dd is not None
    assert dd.source == "kicad"


def test_stackup_copper_and_dielectric(tmp_path):
    dd = load_design_data(_write_project(tmp_path))
    su = dd.stackup
    assert su is not None
    # Silk/mask layers are excluded; only copper + dielectric remain.
    assert len(su.copper_layers()) == 2
    assert len(su.dielectric_layers()) == 1
    assert su.er == 4.5
    assert math.isclose(su.total_thickness_mm(), 1.58, abs_tol=1e-9)


def test_stackup_keeps_the_core_prepreg_distinction(tmp_path):
    """KiCad states the dielectric type; collapsing core/prepreg to one "dielectric"
    kind made a core-mirrors-prepreg build invisible to stackup_symmetry."""
    su = load_design_data(_write_project(tmp_path)).stackup
    assert [ly.material for ly in su.dielectric_layers()] == ["core"]
    assert su.has_material_data() is True
    # Copper layers carry no dielectric material.
    assert all(ly.material is None for ly in su.copper_layers())


def test_nets_routes_and_netclass(tmp_path):
    dd = load_design_data(_write_project(tmp_path))
    # Net 0 (unconnected) is dropped; the three named nets remain.
    assert set(dd.nets) == {"GND", "USB_DP", "USB_DN"}
    dp = dd.net("USB_DP")
    assert dp is not None
    assert dp.net_class == "HighSpeed"           # from the board net_class block
    assert math.isclose(dp.routed_length_mm(), 10.0, abs_tol=1e-9)
    assert dp.has_geometry()
    (_seg, layer, width), = dp.route_segments()
    assert layer == "F.Cu" and math.isclose(width, 0.2, abs_tol=1e-9)


def test_pads_parsed_with_absolute_positions(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    (d / "p.kicad_pcb").write_text(
        '(kicad_pcb (net 0 "")\n'
        '  (footprint "Diode_SMD:D_0603" (layer "F.Cu") (at 100 50 0)\n'
        '    (property "Reference" "D1")\n'
        '    (pad "1" smd rect (at -0.75 0) (size 0.9 0.8) (layers "F.Cu"))\n'
        '    (pad "2" smd rect (at 0.75 0) (size 0.9 0.8) (layers "F.Cu")))\n'
        '  (footprint "Connector:PinHeader" (layer "F.Cu") (at 10 10 0)\n'
        '    (property "Reference" "J1")\n'
        '    (pad "1" thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu"))))',
        encoding="utf-8",
    )
    dd = load_design_data(d)
    comps = {c.ref: c for c in dd.components}
    d1 = comps["D1"]
    assert len(d1.pads) == 2
    p1 = d1.pin1()
    # x = 100 + (-0.75); y is flipped into the Gerber frame (KiCad Y-down -> Y-up)
    assert p1 is not None and p1.x_mm == 99.25 and p1.y_mm == -50.0
    assert not p1.through_hole
    assert comps["J1"].pads[0].through_hole is True


def test_pad_positions_rotate_with_footprint(tmp_path):
    pcb = tmp_path / "rotated.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (net 1 "GND")\n'
        '  (footprint "Test:R" (layer "F.Cu") (at 100 50 90)\n'
        '    (property "Reference" "R1")\n'
        '    (fp_rect (start -2 -1) (end 3 2) (layer "F.CrtYd"))\n'
        '    (fp_rect (start 2 0.5) (end 2.8 1.2) (layer "Edge.Cuts"))\n'
        '    (pad "1" smd rect (at -0.75 0 90) (size 1.1 0.5) (layers "F.Cu") (net 1 "GND"))\n'
        '    (pad "2" smd rect (at 0.75 0.5 90) (size 1.1 0.5) (layers "F.Cu")))\n'
        '  (footprint "Test:R" (layer "F.Cu") (at 125 50 270)\n'
        '    (property "Reference" "R2")\n'
        '    (pad "1" smd rect (at -0.75 0 270) (size 1.1 0.5) (layers "F.Cu"))\n'
        '    (pad "2" smd rect (at 0.75 0.5 45) (size 1.1 0.5) (layers "F.Cu"))))',
        encoding="utf-8",
    )
    dd = load_design_data(pcb)
    r1, r2 = dd.components
    # Flash centres and outlines from KiCad's F.Cu, F.CrtYd and Edge.Cuts Gerbers.
    assert [(p.x_mm, p.y_mm) for p in r1.pads] == [(100, -50.75), (100.5, -49.25)]
    assert [(p.x_mm, p.y_mm) for p in r2.pads] == [(125, -49.25), (124.5, -50.75)]
    point, = dd.nets["GND"].points
    assert (point.x_mm, point.y_mm) == (100, -50.75)
    assert r1.pin1().contains(100, -50.3)   # 0.5 wide, 1.1 tall after placement
    assert not r1.pin1().contains(100.45, -50.75)
    # Pad 2 is angled independently of R2. In the Gerber frame it slopes up.
    assert r2.pads[1].contains(124.8, -50.45)
    assert not r2.pads[1].contains(124.8, -51.05)
    assert (99, -47) in r1.courtyard
    hole, = r1.required_cutouts
    assert min(x for x, _ in hole) == pytest.approx(100.5)
    assert min(y for _, y in hole) == pytest.approx(-48)


def test_vias_parsed_onto_net(tmp_path):
    d = tmp_path / "v"
    d.mkdir()
    (d / "v.kicad_pcb").write_text(
        '(kicad_pcb (net 0 "") (net 1 "CLK")\n'
        '  (segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net 1))\n'
        '  (via (at 5 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)))',
        encoding="utf-8",
    )
    dd = load_design_data(d)
    clk = dd.net("CLK")
    assert clk is not None and len(clk.vias) == 1
    assert clk.vias[0].x_mm == 5.0 and clk.vias[0].to_layer == "B.Cu"


def test_diff_pair_inferred(tmp_path):
    dd = load_design_data(_write_project(tmp_path))
    pairs = {(p.positive, p.negative) for p in dd.diff_pairs}
    assert ("USB_DP", "USB_DN") in pairs


def test_components_placement(tmp_path):
    dd = load_design_data(_write_project(tmp_path))
    comps = {c.ref: c for c in dd.components}
    assert set(comps) == {"R1", "C1"}
    r1 = comps["R1"]
    assert r1.value == "10k" and r1.side == "top"
    # Y flipped into the Gerber frame (KiCad Y-down -> Y-up)
    assert r1.x_mm == 100.0 and r1.y_mm == -50.0 and r1.rotation_deg == 90.0
    assert comps["C1"].side == "bottom"


def test_project_netclass_patterns(tmp_path):
    """KiCad 7 stores net classes in the .kicad_pro; assign by glob pattern."""
    d = tmp_path / "p7"
    d.mkdir()
    (d / "p7.kicad_pcb").write_text(
        '(kicad_pcb (net 0 "") (net 1 "DDR_A0") (net 2 "DDR_A1") (net 3 "SPI_CLK"))',
        encoding="utf-8",
    )
    (d / "p7.kicad_pro").write_text(
        '{"net_settings": {"netclass_patterns": [{"netclass": "DDR", "pattern": "DDR_*"}]}}',
        encoding="utf-8",
    )
    dd = load_design_data(d)
    assert dd.net("DDR_A0").net_class == "DDR"
    assert dd.net("DDR_A1").net_class == "DDR"
    assert dd.net("SPI_CLK").net_class is None


# --------------------------------------------------------------------------- #
# KiCad 10.99 (file version 20260623) format (#34)
#   - no (net N "name") table; net refs are name-only: (net "/SIG")
#   - footprint placement via (transform (translate X Y) (rotate R))
# --------------------------------------------------------------------------- #

_NEW_FORMAT = """(kicad_pcb
  (version 20260623)
  (generator "pcbnew")
  (generator_version "10.99")
  (footprint "R_0402"
    (layer "F.Cu")
    (transform (translate 10 10) (rotate 0) (scale 1 1))
    (property "Reference" "R1" (at 0 0 0))
    (property "Value" "10k" (at 0 0 0))
    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net "/SIG"))
    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu"))
  )
  (segment (start 10 10) (end 20 10) (width 0.2) (layer "F.Cu") (net "/SIG"))
  (via (at 15 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "/SIG"))
)
"""


def _new_board(tmp_path):
    d = tmp_path / "new"
    d.mkdir()
    (d / "new.kicad_pcb").write_text(_NEW_FORMAT, encoding="utf-8")
    return d


def test_new_format_name_only_nets(tmp_path):
    """No numbered net table -> nets are discovered from name-only references."""
    dd = load_design_data(_new_board(tmp_path))
    assert dd is not None and dd.source == "kicad"
    assert "/SIG" in dd.nets
    net = dd.nets["/SIG"]
    assert net.features and net.vias          # routed segment + via resolved
    assert net.vias[0].to_layer == "B.Cu"


def test_new_format_transform_placement(tmp_path):
    """Footprint placement comes from (transform (translate ...))."""
    dd = load_design_data(_new_board(tmp_path))
    r1 = {c.ref: c for c in dd.components}["R1"]
    # Y flipped into the Gerber frame (translate Y 10 -> -10)
    assert r1.x_mm == 10.0 and r1.y_mm == -10.0
    assert len(r1.pads) == 2
    # pad 1 at footprint-relative (-0.5, 0) -> absolute (9.5, 10) -> flipped (9.5, -10)
    p1 = next(p for p in r1.pads if p.name == "1")
    assert abs(p1.x_mm - 9.5) < 1e-9 and abs(p1.y_mm - -10.0) < 1e-9


def test_new_format_pad_net_points_seeded(tmp_path):
    """A pad's (net ...) seeds an access point so pads resolve to nets."""
    dd = load_design_data(_new_board(tmp_path))
    idx = build_pad_net_index(dd)
    assert idx.pad_net.get(("R1", "1")) == "/SIG"   # netted leg
    assert ("R1", "2") not in idx.pad_net           # floating leg
