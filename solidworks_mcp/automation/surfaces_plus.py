"""
Surface modelling II
--------------------
Sweep / boundary / fill / ruled / mid surfaces, trim, untrim, extend, replace face,
move-copy body, and a body check that finds open edges.

Selection marks (SOLIDWORKS API help):
  sweep      profile 1, guide curves 2, path 4
  boundary   direction 1: 8192*n + 1, direction 2: 8192*n + 2   (n = 1, 2, ... curve order)
  fill       boundary 257 contact / 513 tangent / 1025 curvature, constraint curves 4
  replace    faces to replace 1, replacement surfaces 2

Verified on SW 2026:
  - trim: between PreTrimSurface and PostTrimSurface SelectByID2 finds no surface body. The
    body object must be selected with SelectData.X/Y/Z set to the picked point; without the
    point SolidWorks silently keeps an arbitrary piece. The result is checked afterwards;
  - InsertRuledSurfaceFromEdge2 ignores Angle (always 3 degrees): set through the definition;
  - SetNetBlendCurveData ignores the tangency type and IBoundaryBossFeatureData cannot be
    modified, so boundary_surface has no tangency option (loft_surface / fill_surface do);
  - loft / boundary: the pick point of an open profile decides which ends are joined. With
    opposite ends the feature twists and fails, so _pick_profiles picks matching ends.
"""

import functools
import logging
import math
import traceback
from typing import Dict, List

from ..constants import SwErrors
from . import com_utils as cu

logger = logging.getLogger(__name__)

_CONTINUITY = {"contact": 0, "tangent": 1, "curvature": 2}                  # swContactType_e
_RULED = {"tangent": 0, "normal": 1, "tapered": 2, "perpendicular": 3, "sweep": 4}
_EXTEND_END = {"distance": 0, "point": 1, "surface": 2}
_NAMED_TYPES = cu.CURVE_TYPES + ("SURFACEBODY", "PLANE", "SOLIDBODY")


def tool_guard(fn):
    """
    Bad input (ValueError) -> swInvalidInput, anything else -> logged swFeatureError.
    Runs with CommandInProgress on: these tools make many small COM calls.
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            with cu.fast_com(self.app):
                return fn(self, *args, **kwargs)
        except ValueError as e:
            return self._result(False, str(e), SwErrors.swInvalidInput)
        except Exception as e:  # noqa: BLE001
            logger.error(f"{fn.__name__} error: {e}\n{traceback.format_exc()}")
            return self._result(False, f"Error: {e}", SwErrors.swFeatureError)
    return wrapper


class SurfacePlusOperations:
    """Mixin. Requires SurfaceOperations, SelectionOperations and the base helpers."""

    # ------------------------------------------------------------------ helpers
    def _pick(self, doc, item, mark: int, unit=None, types=_NAMED_TYPES) -> None:
        """Append one item to the selection: a name (sketch, curve, body, plane) or a reference spec."""
        if isinstance(item, str):
            ok = any(cu.select_by_id(doc, item, t, 0, 0, 0, True, mark) for t in types)
        else:
            ok = self._select_ref(doc, item, True, mark, unit)
        if not ok:
            raise ValueError(f"Could not select {item!r}")

    def _profile_ends(self, doc, item) -> List[List[float]]:
        """Two end points (metres) of an open edge / sketch profile, [] if closed or unknown."""
        if isinstance(item, dict):
            if "edge_index" not in item:
                return []
            rec = next((r for r in self._edge_records(doc) if r["index"] == int(item["edge_index"])), {})
            ends = [rec[k] for k in ("start", "end") if k in rec]
        else:
            feat = cu.find_feature(doc, item)
            if feat is None or str(cu.try_call(feat, "GetTypeName2", default="")) != "ProfileFeature":
                return []
            sketch = cu.call(feat, "GetSpecificFeature2")
            xform, pts = cu.call(sketch, "ModelToSketchTransform"), []
            for seg in cu.as_list(cu.try_call(sketch, "GetSketchSegments")):
                if cu.try_call(seg, "ConstructionGeometry"):
                    continue
                for name in ("GetStartPoint2", "GetEndPoint2"):
                    p = cu.try_call(seg, name)
                    if p is not None:
                        pts.append([float(cu.call(p, c)) for c in "XYZ"])
            ends = [cu.transform_point(xform, p, inverse=True) for p in pts
                    if sum(math.dist(p, q) < 1e-8 for q in pts) == 1]
        return ends if len(ends) == 2 and math.dist(*ends) > 1e-8 else []

    def _curve_segments(self, doc, item) -> List:
        """Edge objects of a reference curve given by name; [] for sketches and reference specs."""
        feat = cu.find_feature(doc, item) if isinstance(item, str) else None
        if feat is None or str(cu.try_call(feat, "GetTypeName2", default="")) == "ProfileFeature":
            return []
        return cu.as_list(cu.try_call(cu.try_call(feat, "GetSpecificFeature2"), "GetSegments"))

    def _path_ends(self, doc, item) -> List[List[float]]:
        """Start and end (metres) of an open path: sketch, edge or reference curve; [] if closed or unknown."""
        segments = self._curve_segments(doc, item)
        if not segments:
            return self._profile_ends(doc, item)
        pts = []
        for seg in segments:
            p = cu.as_list(cu.try_call(seg, "GetCurveParams2"))
            if len(p) >= 6:
                pts += [[float(v) for v in p[:3]], [float(v) for v in p[3:6]]]
        ends = [p for p in pts if sum(math.dist(p, q) < 1e-8 for q in pts) == 1]
        return ends if len(ends) == 2 else []

    def _nearer_than_ends(self, doc, sketch, xform, path, ends) -> bool:
        """True if a point inside the reference curve `path` is much nearer to the profile than its ends."""
        pts = []
        for seg in cu.as_list(cu.try_call(sketch, "GetSketchSegments")):
            p = None if cu.try_call(seg, "ConstructionGeometry") else cu.try_call(seg, "GetStartPoint2")
            if p is not None:
                pts.append([float(cu.call(p, c)) for c in "XYZ"])
        near = []
        if pts:
            mid = cu.transform_point(xform, [sum(c) / len(pts) for c in zip(*pts)], inverse=True)
            for seg in self._curve_segments(doc, path):
                q = cu.as_list(cu.try_call(seg, "GetClosestPointOn", *mid))
                if len(q) >= 3:
                    near.append(math.dist(q[:3], mid))
        return bool(near) and min(near) < 0.5 * min(math.dist(p, mid) for p in ends) - 1e-6

    def _path_warning(self, doc, profile, path, unit=None) -> str:
        """
        SolidWorks sweeps only part of the path, without any error, when the profile is not at
        an end of it: the profile plane misses both ends, or (helix) the plane goes through an
        end but the profile sits at another crossing. Returns a warning for that case, else "".
        """
        try:
            ends = self._path_ends(doc, path)
            sketch = cu.try_call(cu.find_feature(doc, profile), "GetSpecificFeature2") \
                if isinstance(profile, str) and ends else None
            if sketch is None:
                return ""
            xform = cu.call(sketch, "ModelToSketchTransform")
            on_plane = [p for p in ends if abs(cu.transform_point(xform, p)[2]) < 1e-6]
            if on_plane and not self._nearer_than_ends(doc, sketch, xform, path, on_plane):
                return ""
            at = " and ".join(str([round(self._units.from_meters(v, unit), 4) for v in p]) for p in ends)
            return (f"WARNING: {profile} is not at an end of the path, so only part of the path may be swept. "
                    f"The path ends are {at}; sketch the profile there")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"path check skipped: {e}")
            return ""

    def _pick_profiles(self, doc, items: List, mark, unit=None) -> None:
        """Append profiles with mark(1), mark(2)...; open profiles are picked at matching ends."""
        last = None
        for i, item in enumerate(items, 1):
            ends = self._profile_ends(doc, item)
            if not ends:
                self._pick(doc, item, mark(i), unit)
                continue
            last = ends[0] if last is None else min(ends, key=lambda p: math.dist(p, last))
            if isinstance(item, str):
                ok = cu.select_by_id(doc, item, "SKETCH", *last, True, mark(i))
            else:
                rec = next(r for r in self._edge_records(doc) if r["index"] == int(item["edge_index"]))
                sel_data = cu.call(cu.call(doc, "SelectionManager"), "CreateSelectData")
                sel_data.Mark = mark(i)
                sel_data.X, sel_data.Y, sel_data.Z = last
                ok = bool(rec["_obj"].Select4(True, sel_data))
            if not ok:
                raise ValueError(f"Could not select {item!r}")

    def _surface_names(self, doc) -> List[str]:
        return [str(cu.call(b, "Name")) for b in self._sheet_bodies(doc)]

    def _surface_at(self, doc, point, tol: float = 1e-5):
        """Surface body with a face at `point` (metres), or None."""
        best, found = tol, None
        for body in self._sheet_bodies(doc):
            for face in cu.as_list(cu.call(body, "GetFaces")):
                near = cu.as_list(cu.try_call(face, "GetClosestPointOn", *point))
                if len(near) >= 3 and math.dist(near[:3], point) <= best:
                    best, found = math.dist(near[:3], point), body
        return found

    def _select_piece(self, doc, point) -> bool:
        body = self._surface_at(doc, point)
        if body is None:
            return False
        sel_data = cu.call(cu.call(doc, "SelectionManager"), "CreateSelectData")
        sel_data.X, sel_data.Y, sel_data.Z = point
        return bool(body.Select2(True, sel_data))

    def _remove_feature(self, doc, name: str) -> None:
        doc.ClearSelection2(True)
        cu.try_call(cu.find_feature(doc, name), "Select2", False, 0)
        cu.try_call(doc.Extension, "DeleteSelection2", 0)

    def _modify(self, doc, name: str, change) -> bool:
        """Edit a new feature through its definition; if that fails the feature is removed."""
        feat = cu.find_feature(doc, name)
        d = cu.call(feat, "GetDefinition")
        d.AccessSelections(doc, cu.nothing())
        try:
            change(d)
            ok = bool(feat.ModifyDefinition(d, doc, cu.nothing()))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"modify {name} failed: {e}")
            ok = False
        if not ok:
            cu.try_call(d, "ReleaseSelectionAccess")
            self._remove_feature(doc, name)
        return ok

    def _finish_feature(self, doc, before: str, what: str, hint: str = "", data: Dict = None) -> Dict:
        """Result for a feature that should now be last in the tree; a feature with an error is removed."""
        doc.ClearSelection2(True)
        name = self._last_name(doc)
        if not name or name == before:
            return self._result(False, f"{what} failed" + (f". {hint}" if hint else ""), SwErrors.swFeatureError)
        feat, warning = cu.find_feature(doc, name), cu.byref_bool(False)
        code = cu.try_call(feat, "GetErrorCode2", warning, default=0)
        if isinstance(code, tuple):
            code, warn = code[0], bool(code[1])
        else:
            warn = bool(warning.value)
        if code and not warn:
            self._remove_feature(doc, name)
            return self._result(False, f"{what} failed to rebuild (error {code}), feature removed"
                                + (f". {hint}" if hint else ""), SwErrors.swFeatureError)
        out = {"feature": name, "surface_bodies": self._surface_names(doc)}
        out.update(data or {})
        return self._result(True, f"{name}: {what}", SwErrors.swSuccess, out)

    # ------------------------------------------------------------------ create
    @tool_guard
    def sweep_surface(self, path, profile=None, circular_diameter: float = None, guides: List = None,
                      twist_angle: float = 0.0, keep_normal_constant: bool = False, unit: str = None) -> Dict:
        """Swept surface: open or closed profile (or a circle) along a path."""
        doc, err = self._surf_doc()
        if err:
            return err
        if bool(profile) == bool(circular_diameter):
            raise ValueError("Give either profile or circular_diameter")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        if profile:
            self._pick(doc, profile, 1, unit)
        self._pick(doc, path, 4, unit)
        for g in guides or []:
            self._pick(doc, g, 2, unit)
        twist = (8 if twist_angle else 0) + (1 if keep_normal_constant else 0)   # swTwistControlType_e
        dia = self._units.to_meters(circular_diameter, unit) if circular_diameter else 0.0
        doc.FeatureManager.InsertSweepSurface3(False, twist, True, False, 0, 0, 0, True, True,
                                               math.radians(twist_angle or 0.0), True,
                                               bool(circular_diameter), dia, 0)
        r = self._finish_feature(doc, before, "surface sweep",
                                 "The path must start on the profile plane; guides must touch the profile")
        warning = self._path_warning(doc, profile, path, unit) if r["success"] else ""
        if warning:
            r["message"] += f". {warning}"
            r["data"]["warning"] = warning
        return r

    @tool_guard
    def boundary_surface(self, direction1: List, direction2: List = None, closed: bool = False,
                         unit: str = None) -> Dict:
        """Boundary surface through curves in one or two directions."""
        doc, err = self._surf_doc()
        if err:
            return err
        d1, d2 = list(direction1 or []), list(direction2 or [])
        if len(d1) + len(d2) < 2 or not d1:
            raise ValueError("Give at least 2 curves (2 in direction1, or 1 + 1)")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        self._pick_profiles(doc, d1, lambda i: 8192 * i + 1, unit)
        self._pick_profiles(doc, d2, lambda i: 8192 * i + 2, unit)
        fm = doc.FeatureManager
        for direction, curves in ((0, d1), (1, d2)):
            for i in range(len(curves)):
                fm.SetNetBlendCurveData(direction, i, 0, 0.0, 1.0, True)
            fm.SetNetBlendDirectionData(direction, 32, 0, bool(closed) and direction == 0, False)
        fm.InsertNetBlend2(2, len(d1), len(d2), False, 0.0001, False, True, True, True, False, -1, -1,
                           False, -1, False, False, -1, False, -1, True, False)
        return self._finish_feature(doc, before, f"boundary surface, {len(d1)} x {len(d2)} curves",
                                    "Curves of direction1 and direction2 must intersect" if d2 else "")

    @tool_guard
    def fill_surface(self, boundary: List, continuity: str = "contact", constraint_curves: List = None,
                     merge: bool = False, form_solid: bool = False, unit: str = None) -> Dict:
        """Patch a closed boundary of edges, sketches or curves."""
        doc, err = self._surf_doc()
        if err:
            return err
        if continuity not in _CONTINUITY:
            raise ValueError(f"continuity must be one of {sorted(_CONTINUITY)}")
        if not boundary:
            raise ValueError("boundary is empty")
        before = self._last_name(doc)
        solids = len(cu.as_list(doc.GetBodies2(0, True)))
        doc.ClearSelection2(True)
        for b in boundary:
            self._pick(doc, b, (256 << _CONTINUITY[continuity]) + 1, unit)
        for c in constraint_curves or []:
            self._pick(doc, c, 4, unit)
        options = 1 | (2 if form_solid else 0) | (4 if merge or form_solid else 0)   # swFeatureFillSurfaceOptions_e
        doc.FeatureManager.InsertFillSurface2(3, options, cu.nothing(), cu.nothing(), cu.nothing(), cu.nothing())
        solid = len(cu.as_list(doc.GetBodies2(0, True))) > solids
        return self._finish_feature(doc, before, f"filled surface ({continuity})" + (" → solid" if solid else ""),
                                    "The boundary must be closed", {"solid": solid})

    @tool_guard
    def ruled_surface(self, edges: List, length: float, kind: str = "tangent", direction: Dict = None,
                      angle: float = 0.0, flip: bool = False, alternate_face: bool = False,
                      knit: bool = True, unit: str = None) -> Dict:
        """Ruled surface from edges: tangent / normal to the face, tapered / perpendicular to a direction."""
        doc, err = self._surf_doc()
        if err:
            return err
        if kind not in _RULED:
            raise ValueError(f"kind must be one of {sorted(_RULED)}")
        if kind in ("tapered", "perpendicular", "sweep") and not direction:
            raise ValueError(f"kind '{kind}' needs a direction (plane, face, edge or axis)")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for e in edges or []:
            self._pick(doc, e, 6 if alternate_face else 4, unit)
        if direction:
            self._pick(doc, direction, 1, unit)
        doc.FeatureManager.InsertRuledSurfaceFromEdge2(
            _RULED[kind], self._units.to_meters(length, unit), bool(flip), bool(flip), bool(knit),
            math.radians(angle), False, 0.0, 0.0, 0.0, True)
        r = self._finish_feature(doc, before, f"ruled surface ({kind}, {length})", "Try flip=true")
        if r["success"] and kind == "tapered":
            if not self._modify(doc, r["data"]["feature"], lambda d: setattr(d, "Angle", math.radians(angle))):
                return self._result(False, f"Angle {angle} could not be set, feature removed", SwErrors.swFeatureError)
        return r

    @tool_guard
    def mid_surface(self, faces: List[Dict], placement: float = 0.0, knit: bool = True, unit: str = None) -> Dict:
        """Mid-surface between pairs of opposite faces of a thin solid."""
        doc, err = self._surf_doc()
        if err:
            return err
        if len(faces or []) < 2 or len(faces) % 2:
            raise ValueError("Give faces in pairs: [outer1, inner1, outer2, inner2, ...]")
        if not -1 <= placement <= 1:
            raise ValueError("placement must be from -1 to 1 (0 = middle)")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for f in faces:
            self._pick(doc, f, 0, unit)
        doc.FeatureManager.InsertMidSurface(cu.nothing(), cu.nothing(), float(placement), bool(knit))
        return self._finish_feature(doc, before, f"mid-surface from {len(faces) // 2} face pair(s)",
                                    "Each pair must be two opposite faces of one solid")

    # ------------------------------------------------------------------ modify
    @tool_guard
    def trim_surface(self, points: List[List[float]], tool=None, mutual_surfaces: List[str] = None,
                     keep: bool = True, knit: bool = True, unit: str = None) -> Dict:
        """Trim with a tool (surface, plane, sketch) or trim surfaces against each other."""
        doc, err = self._surf_doc()
        if err:
            return err
        if bool(tool) == bool(mutual_surfaces):
            raise ValueError("Give either tool (standard trim) or mutual_surfaces (mutual trim)")
        if not points:
            raise ValueError("Give points [[x, y, z], ...] lying on the pieces to " + ("keep" if keep else "remove"))
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for t in (mutual_surfaces or [tool]):
            self._pick(doc, t, 0, unit, ("SURFACEBODY", "SKETCH", "PLANE", "REFERENCECURVES", "REFCURVE"))
        fm = doc.FeatureManager
        if not fm.PreTrimSurface(bool(mutual_surfaces), True, False, not keep):
            return self._result(False, "Trim failed: the tool does not intersect a surface", SwErrors.swFeatureError)
        pts = [[self._units.to_meters(v, unit) for v in p] for p in points]
        missed = [p for p, m in zip(points, pts) if not self._select_piece(doc, m)]
        if missed:
            cu.try_call(fm, "PostTrimSurface", False)
            doc.ClearSelection2(True)
            return self._result(False, f"No surface at {missed} (points must lie on a surface)",
                                SwErrors.swSelectionError)
        fm.PostTrimSurface(bool(knit))
        r = self._finish_feature(doc, before, f"trim, {'kept' if keep else 'removed'} {len(points)} piece(s)",
                                 "The tool must cross the surface completely")
        if r["success"]:
            wrong = [p for p, m in zip(points, pts) if (self._surface_at(doc, m) is not None) != bool(keep)]
            if wrong:
                self._remove_feature(doc, r["data"]["feature"])
                return self._result(False, f"Trim did not {'keep' if keep else 'remove'} the piece at {wrong}, "
                                           "feature removed", SwErrors.swFeatureError)
        return r

    @tool_guard
    def untrim_surface(self, items: List[Dict], distance: float = 0.0, edges: str = "all",
                       connect_endpoints: bool = False, merge: bool = True, unit: str = None) -> Dict:
        """Untrim a surface: fill its holes / extend it past its trimmed edges."""
        doc, err = self._surf_doc()
        if err:
            return err
        face_type = {"all": 0, "internal": 1, "external": 2}.get(edges)          # swFaceUntrimType_e
        if face_type is None:
            raise ValueError("edges must be all, internal or external")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for i in items or []:
            self._pick(doc, i, 0, unit)
        doc.FeatureManager.InsertUntrimSurface2(face_type, 1 if connect_endpoints else 2,
                                                self._units.to_meters(distance, unit), bool(merge), False)
        return self._finish_feature(doc, before, "untrim surface")

    @tool_guard
    def extend_surface(self, items: List[Dict], distance: float = None, up_to: Dict = None,
                       linear: bool = False, unit: str = None) -> Dict:
        """Extend a surface at edges (or at all edges of a face)."""
        doc, err = self._surf_doc()
        if err:
            return err
        if (distance is None) == (up_to is None):
            raise ValueError("Give either distance or up_to")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for i in items or []:
            self._pick(doc, i, 1, unit)
        end = "distance"
        if up_to is not None:
            end = "point" if str(up_to.get("type", "")).upper() in ("VERTEX", "SKETCHPOINT", "EXTSKETCHPOINT") \
                else "surface"
            self._pick(doc, up_to, 2 if end == "point" else 4, unit)
        cu.call(doc, "InsertExtendSurface", bool(linear), _EXTEND_END[end],
                self._units.to_meters(distance or 0.0, unit))
        return self._finish_feature(doc, before, f"extend surface by {distance}" if end == "distance"
                                    else f"extend surface up to {end}")

    @tool_guard
    def replace_face(self, faces: List[Dict], surfaces: List[str], unit: str = None) -> Dict:
        """Replace faces of a body with surface bodies."""
        doc, err = self._surf_doc()
        if err:
            return err
        if not faces or not surfaces:
            raise ValueError("Give faces and surfaces")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for f in faces:
            self._pick(doc, f, 1, unit)
        for s in surfaces:
            self._pick(doc, s, 2, unit, ("SURFACEBODY",))
        cu.call(doc, "InsertFeatureReplaceFace")
        return self._finish_feature(doc, before, f"replaced {len(faces)} face(s)",
                                    "The surface must extend past the faces next to the replaced one")

    @tool_guard
    def move_copy_body(self, bodies: List[str], translate: List[float] = None, rotate: List[float] = None,
                       origin: List[float] = None, copy: bool = False, copies: int = 1,
                       unit: str = None) -> Dict:
        """Move / rotate (degrees about X, Y, Z through origin) or copy solid and surface bodies."""
        doc, err = self._surf_doc()
        if err:
            return err
        if not bodies or not (translate or rotate):
            raise ValueError("Give bodies and translate [dx, dy, dz] and/or rotate [rx, ry, rz]")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for b in bodies:
            self._pick(doc, b, 1, unit, ("SURFACEBODY", "SOLIDBODY"))
        t = [self._units.to_meters(v, unit) for v in (translate or [0, 0, 0])]
        o = [self._units.to_meters(v, unit) for v in (origin or [0, 0, 0])]
        r = [math.radians(v) for v in (rotate or [0, 0, 0])]
        doc.FeatureManager.InsertMoveCopyBody2(*t, 0.0, *o, *r, bool(copy), int(copies) if copy else 1)
        return self._finish_feature(doc, before, f"{'copied' if copy else 'moved'} {len(bodies)} body(ies)")

    # ------------------------------------------------------------------ check
    @tool_guard
    def check_bodies(self, kind: str = "all", unit: str = None) -> Dict:
        """Open edges (grouped into loops), faults and size of every body."""
        doc, err = self._surf_doc()
        if err:
            return err
        edges = self._edge_records(doc)
        solids = len(cu.as_list(doc.GetBodies2(0, True)))
        out = []
        with cu.fast_com(self.app):
            for b_i, body in enumerate(self._get_bodies(doc)):
                is_solid = b_i < solids
                if kind != "all" and is_solid != (kind == "solid"):
                    continue
                open_e = [e for e in edges if e["body"] == b_i
                          and sum(f is not None for f in
                                  cu.as_list(cu.try_call(e["_obj"], "GetTwoAdjacentFaces2"))) == 1]
                out.append({"name": str(cu.call(body, "Name")), "kind": "solid" if is_solid else "surface",
                            "faces": int(cu.try_call(body, "GetFaceCount", default=0) or 0),
                            "watertight": not open_e, "open_edges": len(open_e),
                            "open_loops": _loops(open_e),
                            "faults": _fault_count(body)})
        bad = sum(b["faults"] for b in out)
        gaps = sum(len(b["open_loops"]) for b in out)
        return self._result(True, f"{len(out)} bod{'y' if len(out) == 1 else 'ies'}: {gaps} open loop(s), "
                                  f"{bad} fault(s)", SwErrors.swSuccess, {"bodies": out})


def _fault_count(body) -> int:
    fault = cu.try_call(body, "Check3")
    return int(cu.try_call(fault, "Count", default=0) or 0) if fault is not None else 0


def _loops(edges: List[Dict], tol: float = 1e-6) -> List[Dict]:
    """Group open edges into chains by shared end points: [{edges: [index, ...], closed}]."""
    left, loops = [e for e in edges if "start" in e], []
    while left:
        e = left.pop(0)
        chain, first, tail = [e["index"]], e["start"], e["end"]
        grown = True
        while grown and math.dist(first, tail) > tol:
            grown = False
            for c in left:
                if math.dist(c["start"], tail) <= tol:
                    tail = c["end"]
                elif math.dist(c["end"], tail) <= tol:
                    tail = c["start"]
                else:
                    continue
                chain.append(c["index"])
                left.remove(c)
                grown = True
                break
        loops.append({"edges": chain, "closed": math.dist(first, tail) <= tol})
    return loops
