# Changelog

Versioning follows **MAJOR.MINOR.PATCH**: a new group of tools raises MINOR, fixes only raise PATCH.
Numbering continues from the original project (server 4.0.0 by Samsaam Ali Baig).

| Version | Date | Tools | Summary |
|---|---|---|---|
| 4.5.1 | 2027-01-01 | 149 | Fix: solid `sweep` and `loft` accept curves (helix, composite, XYZ); warning when only part of a path is swept |
| 4.5.0 | 2027-01-01 | 149 | Surfacing: sweep, boundary, fill, trim, extend, ruled, mid-surface, replace face, body check; curves; bounding box |
| 4.4.1 | 2027-01-01 | 132 | Fixes: early-bound COM calls, `delete_body`, reconnect after a SolidWorks restart; much faster face/edge reading |
| 4.4.0 | 2026-10-26 | 132 | Surface, sheet metal, multi-body, mold/3D-print tools, advanced mates, BOM CSV, Pack and Go, drawing tables |
| 4.3.1 | 2026-10-26 | 105 | Audit fixes: COM signatures, `close_document` safety |
| 4.3.0 | 2026-10-26 | 105 | Single tool registry; part / assembly / drawing additions; many fixes |
| 4.2.0 | 2026-10-26 | 76 | Drawing, loft/sweep, batch export/import, feature editing, rib/draft/Hole Wizard |
| 4.1.0 | 2026-10-25 | 58 | Selection & topology, parametric edit, patterns, export, basic assembly; installer |
| 4.0.0 | 2026-03-22 | 25 | Original server, fixed for SolidWorks 2025 (Samsaam Ali Baig) |
| 3.0.0 | 2026-03-22 | 22 | Original package release (Samsaam Ali Baig) |

## 4.5.1 — 2027-01-01 (149 tools)

**Fixes**
- `sweep`: the path and guides can be curves given by name (helix, composite, projected, XYZ curve), so springs and cut
  threads are one call. It only accepted sketches before ("Path 'Helix/Spiral1' not found"). Same for `loft` guides.
- `sweep`, `sweep_surface`: SolidWorks sweeps only part of the path, without an error, when the profile is not at an end
  of it. This is now reported as a warning with the coordinates of the path ends.
- Projected curves could not be selected by name, so `sweep_surface`, `fill_surface` and the other surface tools did not
  accept them (4.5.0).
- `helix` returns its start and end points, where the sweep profile has to be sketched.

**Tests**
- Smoke section `loftsweep`: 12 new checks (spring and thread volume, partial sweep warning); `curves`: 2 (sweep
  along a projected curve).

## 4.5.0 — 2027-01-01 (149 tools, +17)

**New tools**
- Surface (10): `sweep_surface`, `boundary_surface`, `fill_surface` (contact / tangent / curvature), `ruled_surface`,
  `mid_surface`, `trim_surface` (standard / mutual), `untrim_surface`, `extend_surface`, `replace_face`,
  `check_bodies` (open edge loops, watertight, faults).
- Curves (5): `curve_through_points`, `helix` (and spiral), `project_curve`, `composite_curve`, `split_line`.
- `move_copy_body` (solid and surface bodies), `get_bounding_box` (part, body, assembly).

**Improved**
- `loft_surface`: edges and curves as profiles, guides, centerline, tangency; profile ends are matched, so a profile
  drawn in the opposite direction no longer twists the loft and makes it fail.
- `planar_surface`: accepts a closed loop of edges.
- Tools that read back their new feature are faster (`FeatureByPositionReverse` instead of a tree walk, 0.5 s → 0.02 s).

**Fixes**
- `CommandInProgress` is a counter in SolidWorks. The 4.4.1 helper wrote the old value back, which left SolidWorks in
  "command in progress" for good when calls were nested. Each True now gets exactly one False.

**Notes verified on SolidWorks 2026**
- Trim: the piece is chosen by `SelectData.X/Y/Z`; without it SolidWorks silently keeps an arbitrary piece. The tool
  checks the result and removes the feature if the wrong piece was kept.
- `InsertRuledSurfaceFromEdge2` ignores the angle; it is set through the feature definition.
- `InsertCompositeCurve` silently drops curves that do not connect; this is reported as a failure.
- `InsertSplitLineIntersect` needs selection marks 16 (tool) and 32 (faces), which the API help does not mention.
- Boundary surface tangency cannot be set through the API; use `loft_surface` or `fill_surface` for a tangent joint.

## 4.4.1 — 2027-01-01 (132 tools)

**Fixes**
- `list_faces`, `list_edges` and tools that use them: `CommandInProgress` is set while reading and then restored
  (30-face part: `list_faces` about 8.5 s → 0.2 s).
- `open_document`, `activate_document`: failed with early-bound SolidWorks objects.
- `import_file` with `save_as`: `SaveAs` failed with early-bound objects; same change in `save_document` and copies.
- `delete_body`: always failed (wrong `Select2` argument).
- Connection check really calls SolidWorks, so a restarted SolidWorks should be detected (not yet tried with a live restart).
- The server log records the error name and message of failed tools.

**Tests**
- `pytest.ini`: plain `pytest` runs only the unit tests, not the live smoke test.
- Smoke test no longer depends on component order.

## 4.4.0 — 2026-10-26 (132 tools, +27)

**New tools**
- Surface (9): `surface_extrude`, `surface_revolve`, `planar_surface`, `offset_surface`, `loft_surface`,
  `knit_surfaces` (optionally to a solid), `thicken_surface`, `cut_with_surface`, `delete_face` (delete / patch / fill).
- Sheet metal (4): `base_flange`, `edge_flange`, `flatten`, `export_flat_pattern` (DXF/DWG with bend lines).
- Multi-body (4): `list_bodies` (solid / surface), `combine_bodies`, `split_body`, `delete_body`.
- Part (3): `sketch_text`, `scale_part` (shrinkage), `cosmetic_thread` (metric size → diameter).
- Assembly (3): `add_advanced_mate` (symmetric, width, gear, slot, hinge, limit distance/angle),
  `export_bom` (CSV: parts only / top level / indented), `pack_and_go`.
- Drawing (4): `add_revision`, `insert_hole_table`, `add_auxiliary_view`, `add_broken_out_section`.

**Fixes**
- `list_edges`: wrong midpoint on reversed straight edges (Curve.Evaluate2 vs GetCurveParams2).
- Zero-argument COM members (`EditRebuild3`, `GetType`, `GetFirstDocument`, `EditSuppress2`, `SketchMirror`,
  `EditSketch`…) are now called through `cu.call`: depending on how pywin32 bound the object they are
  methods or properties. `rebuild` used to report failure after a successful rebuild.
- `list_faces` / `list_edges` include surface bodies (after the solids, so solid indices are unchanged).
- Table templates (BOM / revision / hole): company template folders are searched first.
- Package and server versions unified (`solidworks_mcp.__version__` was still 3.0.0).

**Notes verified on SolidWorks 2026**
- Knit and thicken need the surface body selected with mark 1; knit's "form solid" is set through the feature definition.
- Edge flange needs `InsertSketchForEdgeFlange`; its length is `OffsetDistance`.
- Hinge mate entities are a parameterised property (concentric pair, coincident pair).
- `GetPackAndGo` fails through late-bound COM, so Pack and Go copies the files and re-points references with
  `ReplaceReferencedDocument`.
- `insert_component` centres the component's bounding box on the given point.

**Tests**: 51 offline unit tests; live smoke test 216/216 checks in 13 sections.

## 4.3.1 — 2026-10-26

- All 236 COM calls checked against the SolidWorks 2026 type library; dead fallbacks with wrong signatures removed.
- `close_document` no longer drops unsaved changes silently (needs `save` or `discard_changes`).

## 4.3.0 — 2026-10-26 (105 tools, +29)

- Architecture: `server.py` reduced from 915 to 84 lines; one registry (`TOOL_TABLE`) generates schemas and dispatch.
- Part: full-option `extrude`, spline, ellipse, convert/offset entities, sketch mirror/pattern, construction
  geometry, reference axis, configurations, equations, measure, delete/rename feature.
- Assembly: move / fix / suppress / replace component, component pattern, list mates, interference, exploded view.
- Drawing: center marks, notes, multiple sheets, activate sheet; section/detail placement; no overlapping views.
- Fixes: silent save (no dialog), rebuild no longer exits a sketch, STEP/STL export clears the selection, PDF not
  locked by the viewer, import of a file named like an open document, `add_sheet` with a missing sheet-format
  file, center-mark duplicates, mate WIDTH constant.

## 4.2.0 — 2026-10-26 (76 tools, +18)

Feature groups from a comparison with other SolidWorks MCP servers: drawing creation (views, section, detail,
annotations, BOM, balloons), loft / sweep, batch export, neutral-format import, feature editing
(`get_feature_info`, `edit_feature`), rib / draft / Hole Wizard.

## 4.1.0 — 2026-10-25 (58 tools, +33)

Selection and topology (`list_edges`, `select_faces`…), sketch centerline / slot / fillet / dimensions / relations,
revolve, shell, patterns, mirror, reference planes, dimensions and suppression, undo, mass properties, materials,
custom properties, export, view / capture, basic assembly (insert, mate, list). Template resolver, dimension
kinds, Claude Desktop registration script.

## 4.0.0 / 3.0.0 — 2026-03-22

Original project by Samsaam Ali Baig ([alisamsam/solidworks-mcp](https://github.com/alisamsam/solidworks-mcp)).
