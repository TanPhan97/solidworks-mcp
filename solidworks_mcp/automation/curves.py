"""
Curves and bounding box
-----------------------
Reference curves used as profiles, paths, guides and boundaries of surfaces:
curve through XYZ points, helix / spiral, projected curve, composite curve, split line.

Selection marks (SOLIDWORKS API help):
  composite curve 1; split line by projection: sketch 4, faces 1; projected curve: sketch and faces 0
  split line by intersection: tool 16, faces 32 (not documented, found on SW 2026)
A composite curve silently drops items that do not connect, so the joined count is checked.
"""

import math
from typing import Dict, List

from ..constants import SwErrors
from . import com_utils as cu
from .surfaces_plus import tool_guard

_HELIX_DEF = {"pitch_revolution": 0, "height_revolution": 1, "height_pitch": 2, "spiral": 3}


class CurveOperations:
    """Mixin. Requires SurfaceOperations and SurfacePlusOperations helpers."""

    @tool_guard
    def curve_through_points(self, points: List[List[float]], closed: bool = False, unit: str = None) -> Dict:
        """3D spline curve through XYZ points (model coordinates)."""
        doc, err = self._surf_doc()
        if err:
            return err
        if len(points or []) < 2 or any(len(p) != 3 for p in points):
            raise ValueError("Give at least 2 points [x, y, z]")
        pts = [[self._units.to_meters(v, unit) for v in p] for p in points]
        if closed and math.dist(pts[0], pts[-1]) > 1e-9:
            pts.append(pts[0])
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        cu.call(doc, "InsertCurveFileBegin")
        for p in pts:
            doc.InsertCurveFilePoint(*p)
        cu.call(doc, "InsertCurveFileEnd")
        return self._finish_feature(doc, before, f"curve through {len(points)} points")

    @tool_guard
    def helix(self, sketch: str = None, pitch: float = None, revolutions: float = None, height: float = None,
              spiral: bool = False, clockwise: bool = False, reverse: bool = False, start_angle: float = 0.0,
              taper_angle: float = 0.0, taper_outward: bool = False, unit: str = None) -> Dict:
        """Helix or flat spiral from a sketch with one circle (its diameter)."""
        doc, err = self._surf_doc()
        if err:
            return err
        given = [n for n, v in (("height", height), ("pitch", pitch), ("revolution", revolutions)) if v]
        if spiral and given != ["pitch", "revolution"]:
            raise ValueError("A spiral needs pitch and revolutions")
        if len(given) != 2:
            raise ValueError("Give exactly two of pitch, revolutions, height")
        kind = "spiral" if spiral else "_".join(given)
        before = self._last_name(doc)
        name = self._select_sketch(doc, sketch)
        cu.call(doc, "InsertHelix", bool(reverse), bool(clockwise), bool(taper_angle), bool(taper_outward),
                _HELIX_DEF[kind], self._units.to_meters(height or 0.0, unit),
                self._units.to_meters(pitch or 0.0, unit), float(revolutions or 0.0),
                math.radians(taper_angle), math.radians(start_angle))
        r = self._finish_feature(doc, before, f"{'spiral' if spiral else 'helix'} from {name}",
                                 "The sketch must contain one circle")
        ends = self._path_ends(doc, r["data"]["feature"]) if r["success"] else []
        if ends:                                     # a sweep profile must be sketched at one of these
            r["data"]["start"], r["data"]["end"] = (
                [round(self._units.from_meters(v, unit), 4) for v in p] for p in ends)
            r["message"] += f", starts at {r['data']['start']}"
        return r

    @tool_guard
    def project_curve(self, sketch: str, faces: List[Dict], reverse: bool = False, unit: str = None) -> Dict:
        """Project a sketch onto faces as a 3D curve."""
        doc, err = self._surf_doc()
        if err:
            return err
        if not faces:
            raise ValueError("Give at least one face")
        before = self._last_name(doc)
        self._select_sketch(doc, sketch)
        for f in faces:
            self._pick(doc, f, 0, unit)
        cu.call(doc, "InsertProjectedSketch2", 1 if reverse else 0)
        return self._finish_feature(doc, before, f"projected {sketch}",
                                    "The sketch normal must hit the face; try reverse")

    @tool_guard
    def composite_curve(self, items: List, unit: str = None) -> Dict:
        """Join connected edges, sketches and curves into one curve."""
        doc, err = self._surf_doc()
        if err:
            return err
        if not items:
            raise ValueError("Give edges, sketches or curves")
        before = self._last_name(doc)
        doc.ClearSelection2(True)
        for i in items:
            self._pick(doc, i, 1, unit, cu.CURVE_TYPES)
        cu.call(doc, "InsertCompositeCurve")
        r = self._finish_feature(doc, before, f"composite curve from {len(items)} item(s)",
                                 "The items must connect end to end")
        if r["success"]:
            d = cu.call(cu.find_feature(doc, r["data"]["feature"]), "GetDefinition")
            joined = int(cu.try_call(d, "GetEntitiesToJoinCount", default=len(items)))
            if joined < len(items):
                self._remove_feature(doc, r["data"]["feature"])
                return self._result(False, f"Only {joined} of {len(items)} items connect, feature removed",
                                    SwErrors.swFeatureError)
        return r

    @tool_guard
    def split_line(self, faces: List[Dict], sketch: str = None, tool=None, single_direction: bool = False,
                   reverse: bool = False, unit: str = None) -> Dict:
        """Split faces with a projected sketch, or with an intersecting plane / surface."""
        doc, err = self._surf_doc()
        if err:
            return err
        if bool(sketch) == bool(tool):
            raise ValueError("Give either sketch (projection) or tool (intersection)")
        if not faces:
            raise ValueError("Give at least one face")
        before, n0 = self._last_name(doc), len(self._face_records(doc))
        doc.ClearSelection2(True)
        if sketch:
            self._pick(doc, sketch, 4, unit, ("SKETCH",))
        else:
            self._pick(doc, tool, 16, unit, ("SURFACEBODY", "PLANE"))
        for f in faces:
            self._pick(doc, f, 1 if sketch else 32, unit)
        if sketch:
            cu.call(doc, "InsertSplitLineProject", bool(single_direction), bool(reverse))
        else:
            doc.FeatureManager.InsertSplitLineIntersect(7)
        r = self._finish_feature(doc, before, "split line", "The sketch / tool must cross the faces")
        if r["success"]:
            r["data"]["faces_before"], r["data"]["faces_after"] = n0, len(self._face_records(doc))
        return r

    @tool_guard
    def get_bounding_box(self, per_body: bool = False, unit: str = None) -> Dict:
        """Axis-aligned size of the active part or assembly."""
        doc, err = self.get_active_doc()
        if err:
            return err
        kind = cu.doc_type(doc)
        if kind not in (1, 2):
            raise ValueError("Active document is not a part or assembly")
        scale = self._units.from_meters
        named = []
        if kind == 1:
            bodies = self._get_bodies(doc)
            if not bodies:
                raise ValueError("The part has no bodies")
            with cu.fast_com(self.app):
                named = [(str(cu.call(b, "Name")), _tight_box(b)) for b in bodies]
        else:
            named = [("assembly", [float(v) for v in cu.as_list(doc.GetBox(0))])]
            if len(named[0][1]) != 6:
                raise ValueError("The assembly has no visible geometry")

        def public(box):
            lo, hi = box[:3], box[3:]
            return {"min": [round(scale(v, unit), 4) for v in lo], "max": [round(scale(v, unit), 4) for v in hi],
                    "size": [round(scale(b - a, unit), 4) for a, b in zip(lo, hi)]}
        total = [min(b[i] for _, b in named) for i in range(3)] + [max(b[i] for _, b in named) for i in range(3, 6)]
        data = public(total)
        data["unit"] = unit or self._units.default_unit.value
        if per_body and kind == 1:
            data["bodies"] = [dict(public(b), name=n) for n, b in named]
        return self._result(True, "Size {} x {} x {} {}".format(*data["size"], data["unit"]),
                            SwErrors.swSuccess, data)


def _tight_box(body) -> List[float]:
    """Exact box from IBody2.GetExtremePoint (GetBodyBox is only approximate for curved bodies)."""
    box = [0.0] * 6
    for axis in range(3):
        for sign, slot in ((-1.0, axis), (1.0, axis + 3)):
            d = [0.0, 0.0, 0.0]
            d[axis] = sign
            outs = [cu.byref_double() for _ in range(3)]
            r = cu.call(body, "GetExtremePoint", *d, *outs)
            box[slot] = float(r[axis + 1]) if isinstance(r, tuple) else float(outs[axis].value)
    return box
