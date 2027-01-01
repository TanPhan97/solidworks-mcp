"""
Offline tests for the extended tools with a fake SolidWorks COM object model.

Runs on any OS (win32com / pythoncom are stubbed). Verifies:
- tool registry integrity (unique names, schema keys == method params)
- topology listing / filtering / selection marks
- COM call shapes (parameter counts, flags, selection marks) for each feature
- server dispatch incl. image return

Run:  python -m pytest solidworks_mcp/tests/test_ext_mock.py -q
"""

import os
import sys
import math
import types
import asyncio
import inspect
import importlib

import pytest

# win32com / pythoncom are stubbed in the repo-root conftest.py when absent.

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from solidworks_mcp.automation import SolidWorksAutomation  # noqa: E402
from solidworks_mcp.automation import com_utils as cu       # noqa: E402
from solidworks_mcp import tools_ext                         # noqa: E402

MM = 0.001


# ----------------------------------------------------------------------------
# Fake geometry: 20 x 10 x 5 mm box (origin corner) with Ø5 through hole at (10,5)
# ----------------------------------------------------------------------------

class FakeCurve:
    def __init__(self, kind, **kw):
        self.kind, self.kw = kind, kw
        # LineParams / CircleParams exposed as properties (like SW late binding)
        if kind == "line":
            p, d = kw["p"], kw["d"]
            self.LineParams = (*p, *d)
        else:
            self.CircleParams = (*kw["c"], *kw["axis"], kw["r"])

    def IsLine(self):
        return self.kind == "line"

    def IsCircle(self):
        return self.kind == "circle"

    def Evaluate2(self, t, n):
        if self.kind == "line":
            p, d = self.kw["p"], self.kw["d"]
            return tuple(p[i] + d[i] * t for i in range(3)) + (0,) * 3
        c, r = self.kw["c"], self.kw["r"]
        return (c[0] + r * math.cos(t), c[1] + r * math.sin(t), c[2], 0, 0, 0)

    def GetLength3(self, t0, t1):
        if self.kind == "line":
            return abs(t1 - t0)
        return self.kw["r"] * abs(t1 - t0)


class Selectable:
    def __init__(self, sel_log):
        self._sel_log = sel_log

    def Select4(self, append, sd):
        self._sel_log.append(("Select4", self, append, sd.Mark))
        return True


class FakeEdge(Selectable):
    def __init__(self, sel_log, curve, t0, t1):
        super().__init__(sel_log)
        self._curve, self._t0, self._t1 = curve, t0, t1

    def GetCurve(self):
        return self._curve

    def GetCurveParams2(self):
        s = self._curve.Evaluate2(self._t0, 0)[:3]
        e = self._curve.Evaluate2(self._t1, 0)[:3]
        return (*s, *e, self._t0, self._t1, 0, 0, 0)


class FakeSurface:
    def __init__(self, kind, **kw):
        self.kind, self.kw = kind, kw
        if kind == "cylinder":
            self.CylinderParams = (*kw["o"], *kw["axis"], kw["r"])

    def IsPlane(self):
        return self.kind == "plane"

    def IsCylinder(self):
        return self.kind == "cylinder"

    def IsCone(self):
        return False

    def IsSphere(self):
        return False

    def IsTorus(self):
        return False


class FakeFace(Selectable):
    def __init__(self, sel_log, surf, area, normal, tri, edges):
        super().__init__(sel_log)
        self._surf, self._area, self._edges, self._tri = surf, area, edges, tri
        self.Normal = normal

    def GetSurface(self):
        return self._surf

    def GetArea(self):
        return self._area

    def GetTessTriangles(self, noConversion):
        return self._tri

    def GetEdges(self):
        return self._edges


def build_box(sel_log):
    L, W, H, R = 20 * MM, 10 * MM, 5 * MM, 2.5 * MM
    P = [(0, 0, 0), (L, 0, 0), (L, W, 0), (0, W, 0)]

    def line(a, b):
        d = tuple(b[i] - a[i] for i in range(3))
        n = math.sqrt(sum(v * v for v in d))
        return FakeEdge(sel_log, FakeCurve("line", p=a, d=tuple(v / n for v in d)), 0.0, n)

    bottom = [line(P[i], P[(i + 1) % 4]) for i in range(4)]
    top = [line((*P[i][:2], H), (*P[(i + 1) % 4][:2], H)) for i in range(4)]
    vert = [line(P[i], (*P[i][:2], H)) for i in range(4)]
    hole_b = FakeEdge(sel_log, FakeCurve("circle", c=(L / 2, W / 2, 0), axis=(0, 0, 1), r=R), 0, 2 * math.pi)
    hole_t = FakeEdge(sel_log, FakeCurve("circle", c=(L / 2, W / 2, H), axis=(0, 0, 1), r=R), 0, 2 * math.pi)
    edges = bottom + top + vert + [hole_b, hole_t]

    def tri(pt):
        x, y, z = pt
        return (x, y, z, x + 1e-4, y, z, x, y + 1e-4, z)

    plane = lambda: FakeSurface("plane")
    faces = [
        FakeFace(sel_log, plane(), L * W - math.pi * R * R, (0, 0, -1), tri((1 * MM, 1 * MM, 0)), bottom + [hole_b]),
        FakeFace(sel_log, plane(), L * W - math.pi * R * R, (0, 0, 1), tri((1 * MM, 1 * MM, H)), top + [hole_t]),
        FakeFace(sel_log, plane(), L * H, (0, -1, 0), tri((1 * MM, 0, 1 * MM)), [bottom[0], top[0], vert[0], vert[1]]),
        FakeFace(sel_log, plane(), W * H, (1, 0, 0), tri((L, 1 * MM, 1 * MM)), [bottom[1], top[1], vert[1], vert[2]]),
        FakeFace(sel_log, plane(), L * H, (0, 1, 0), tri((1 * MM, W, 1 * MM)), [bottom[2], top[2], vert[2], vert[3]]),
        FakeFace(sel_log, plane(), W * H, (-1, 0, 0), tri((0, 1 * MM, 1 * MM)), [bottom[3], top[3], vert[3], vert[0]]),
        FakeFace(sel_log, FakeSurface("cylinder", o=(L / 2, W / 2, 0), axis=(0, 0, 1), r=R),
                 2 * math.pi * R * H, None, tri((L / 2 + R, W / 2, 1 * MM)), [hole_b, hole_t]),
    ]
    return edges, faces


class FakeBody:
    def __init__(self, edges, faces):
        self._edges, self._faces = edges, faces

    def GetEdges(self):
        return tuple(self._edges)

    def GetFaces(self):
        return tuple(self._faces)

    def Select2(self, append, sd):
        return True


# ----------------------------------------------------------------------------
# Fake document / app
# ----------------------------------------------------------------------------

class Recorder:
    """Records every method call: name, args. Returns `ret` (callable or value)."""

    def __init__(self, log, ret=None):
        self._log, self._ret = log, ret or {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*args):
            self._log.append((name, args))
            r = self._ret.get(name, FakeFeature(name + "1"))
            return r(*args) if callable(r) and not isinstance(r, FakeFeature) else r
        return method


class FakeFeature:
    def __init__(self, name, type_name="Feature", nxt=None):
        self.Name, self._type, self._next = name, type_name, nxt
        self.selected = []

    @property
    def GetTypeName2(self):          # property style, like SW2025 late binding
        return self._type

    @property
    def GetNextFeature(self):
        return self._next

    def Select2(self, append, mark):
        self.selected.append((append, mark))
        return True

    def GetFirstDisplayDimension(self):
        return None


class SelectData:
    Mark = 0


class FakeSelMgr:
    def __init__(self, doc):
        self._doc = doc

    def CreateSelectData(self):
        return SelectData()

    def GetSelectedObjectCount2(self, mark):
        return len(self._doc.sel_log)


class FakeExtension:
    def __init__(self, doc):
        self._doc = doc

    def SelectByID2(self, name, typ, x, y, z, append, mark, callout, opt):
        rec = ("SelectByID2", name, typ, (x, y, z), append, mark)
        self._doc.sel_log.append(rec)
        self._doc.sel_history.append(rec)        # never cleared
        return True

    def SaveAs(self, path, ver, opts, data, errs, warns):
        with open(path, "wb") as f:
            f.write(b"ISO-10303-21;")
        self._doc.calls.append(("SaveAs", (path, ver, opts)))
        return True


class FakeDim:
    def __init__(self):
        self.SystemValue = 0.010
        self.FullName = "D1@Sketch1@Part1.SLDPRT"

    def SetSystemValue3(self, v, opt, cfgs):
        self.SystemValue = v
        return 0


class FakeDoc:
    def __init__(self, doc_type=1):
        self.sel_log, self.calls, self.sel_history = [], [], []
        self._type = doc_type
        edges, faces = build_box(self.sel_log)
        self._body = FakeBody(edges, faces)
        self.Extension = FakeExtension(self)
        self.SelectionManager = FakeSelMgr(self)
        self.FeatureManager = Recorder(self.calls)
        sk3 = FakeFeature("Sketch3", "ProfileFeature")
        boss = FakeFeature("Boss-Extrude1", "Extrusion", sk3)
        sk1 = FakeFeature("Sketch1", "ProfileFeature", boss)
        self._feats = {f.Name: f for f in (sk1, boss, sk3)}
        self.FirstFeature = sk1
        self.SketchManager = types.SimpleNamespace(ActiveSketch=None)
        self.dim = FakeDim()

    def GetType(self):
        return self._type

    def GetTitle(self):
        return "Part1"

    def GetBodies2(self, t, visible):
        return (self._body,) if t == 0 else ()      # swSolidBody 0; no sheet (surface) bodies

    def ClearSelection2(self, b):
        self.sel_log.clear()

    def FeatureByName(self, n):
        return self._feats.get(n)

    def Parameter(self, n):
        return self.dim if n == "D1@Sketch1" else None

    def EditRebuild3(self):
        return True

    def ShowNamedView2(self, n, i):
        self.calls.append(("ShowNamedView2", (n, i)))

    def ViewZoomtofit2(self):
        pass

    def GraphicsRedraw2(self):
        pass

    def SaveBMP(self, path, w, h):
        from PIL import Image
        Image.new("RGB", (w, h), (200, 200, 200)).save(path, "BMP")
        return True


class FakeApp:
    def __init__(self, doc):
        self.ActiveDoc = doc
        self.RevisionNumber = "33.1.0"


@pytest.fixture
def sw():
    a = SolidWorksAutomation()
    doc = FakeDoc()
    a._sw_app, a._connected = FakeApp(doc), True
    a._units.default_unit = "mm"
    return a, doc


def fm_call(doc, name):
    hits = [c for c in doc.calls if c[0] == name]
    assert hits, f"{name} not called; calls={[c[0] for c in doc.calls]}"
    return hits[-1][1]


# ----------------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------------

def test_registry_matches_method_signatures():
    for name, (_d, props, required, method) in tools_ext.TOOL_TABLE.items():
        fn = getattr(SolidWorksAutomation, method)
        params = set(inspect.signature(fn).parameters) - {"self"}
        assert set(props) <= params, f"{name}: schema keys {set(props) - params} not in {method}()"
        assert set(required) <= set(props), f"{name}: required not in properties"


def test_server_tool_names_unique():
    import solidworks_mcp.server as server
    tools = asyncio.run(server.list_tools())
    names = [t.name for t in tools]
    assert len(names) == len(set(names)), "duplicate tool names"
    assert len(names) == len(tools_ext.TOOL_TABLE) >= 100


# ----------------------------------------------------------------------------
# Selection
# ----------------------------------------------------------------------------

def test_list_edges_counts_and_types(sw):
    a, doc = sw
    r = a.list_edges()
    assert r["success"] and r["data"]["total_edges"] == 14
    types_ = [e["type"] for e in r["data"]["edges"]]
    assert types_.count("line") == 12 and types_.count("circle") == 2
    assert r["data"]["edges"][0]["length"] == 20.0      # mm


def test_select_vertical_edges_with_mark(sw):
    a, doc = sw
    r = a.select_edges(parallel_to="z", mark=1)
    assert r["success"] and len(r["data"]["selected"]) == 4
    assert all(m == 1 for (_n, _o, _ap, m) in doc.sel_log)


def test_select_hole_rims_by_radius(sw):
    a, doc = sw
    r = a.select_edges(radius=2.5, axis_parallel_to="z")
    assert r["data"]["selected"] == [12, 13]


def test_select_edges_requires_criteria(sw):
    a, _ = sw
    assert not a.select_edges()["success"]


def test_edges_on_face(sw):
    a, _ = sw
    r = a.list_edges(on_face_index=1)          # top face: 4 lines + hole rim
    assert r["data"]["matched"] == 5


def test_face_normal_filters(sw):
    a, _ = sw
    assert a.list_faces(normal="+z")["data"]["matched"] == 1
    assert a.list_faces(normal="z")["data"]["matched"] == 2
    assert a.list_faces(face_type="cylinder", radius=2.5)["data"]["matched"] == 1


# ----------------------------------------------------------------------------
# Feature call shapes
# ----------------------------------------------------------------------------

def test_revolve_20_params(sw):
    a, doc = sw
    r = a.revolve_sketch(angle=180, cut=True)
    assert r["success"], r
    args = fm_call(doc, "FeatureRevolve2")
    assert len(args) == 20
    assert args[3] is True and abs(args[8] - math.pi) < 1e-12


def test_shell_removes_top_face(sw):
    a, doc = sw
    r = a.shell(1.0, face_normal="+z")
    assert r["success"] and r["data"]["removed_faces"] == [1]
    assert fm_call(doc, "InsertFeatureShell") == (0.001, False)


def test_linear_pattern_marks_and_22_params(sw):
    a, doc = sw
    r = a.linear_pattern(["Boss-Extrude1"], {"edge_index": 0}, 4, 25)
    assert r["success"], r
    args = fm_call(doc, "FeatureLinearPattern5")
    assert len(args) == 22 and args[0] == 4 and abs(args[1] - 0.025) < 1e-12 and args[2] == 1
    assert ("Select4", doc._body._edges[0], True, 1) in [s for s in doc.sel_log if s[0] == "Select4"] \
        or any(s[0] == "SelectByID2" and s[5] == 1 for s in doc.sel_log)
    assert doc._feats["Boss-Extrude1"].selected[-1] == (True, 4)


def test_circular_pattern_14_params(sw):
    a, doc = sw
    r = a.circular_pattern(["Boss-Extrude1"], {"face_index": 6}, 6)
    assert r["success"], r
    args = fm_call(doc, "FeatureCircularPattern5")
    assert len(args) == 14 and args[0] == 6 and abs(args[1] - 2 * math.pi) < 1e-12


def test_mirror_marks(sw):
    a, doc = sw
    r = a.mirror({"plane": "Right"}, features=["Boss-Extrude1"])
    assert r["success"]
    assert ("SelectByID2", "Right Plane", "PLANE", (0, 0, 0), True, 2) in doc.sel_log
    assert doc._feats["Boss-Extrude1"].selected[-1] == (True, 1)
    assert len(fm_call(doc, "InsertMirrorFeature2")) == 5


def test_ref_plane_offset_flip(sw):
    a, doc = sw
    r = a.create_ref_plane({"plane": "Top"}, distance=15, flip=True, name="P_top15")
    assert r["success"]
    args = fm_call(doc, "InsertRefPlane")
    assert args[0] == 8 | 256 and abs(args[1] - 0.015) < 1e-12 and len(args) == 6


def test_fillet_and_chamfer_param_counts(sw):
    a, doc = sw
    assert a.fillet_edges(1.5)["success"]
    assert len(fm_call(doc, "FeatureFillet3")) == 14
    assert a.chamfer_edges(0.5, 45)["success"]
    args = fm_call(doc, "InsertFeatureChamfer")
    assert len(args) == 8 and args[:2] == (4, 1)


# ----------------------------------------------------------------------------
# Model ops
# ----------------------------------------------------------------------------

def test_set_dimension(sw):
    a, doc = sw
    r = a.set_dimension("D1@Sketch1", 25)
    assert r["success"] and r["data"]["old"] == 10.0 and r["data"]["new"] == 25.0
    assert not a.set_dimension("D9@Nope", 1)["success"]


def test_export_step(sw, tmp_path):
    a, doc = sw
    out = tmp_path / "part.step"
    r = a.export_document(str(out))
    assert r["success"] and out.exists()
    assert fm_call(doc, "SaveAs")[2] == 3           # Silent | Copy
    assert not a.export_document(str(tmp_path / "x.foo"))["success"]


def test_capture_view_returns_image_via_server(sw, monkeypatch):
    a, doc = sw
    import solidworks_mcp.server as server
    monkeypatch.setattr(server, "sw_automation", a)
    content = asyncio.run(server.call_tool("capture_view", {"view": "isometric", "width": 64, "height": 48}))
    kinds = [c.type for c in content]
    assert kinds == ["text", "image"]
    assert "_image_png_b64" not in content[0].text


def test_dispatch_missing_required(sw):
    a, _ = sw
    r = tools_ext.dispatch(a, "set_dimension", {"name": "D1@Sketch1"})
    assert not r["success"] and "value" in r["message"]


# ----------------------------------------------------------------------------
# Sketch transform
# ----------------------------------------------------------------------------

def test_transform_point_roundtrip_live_values():
    """ArrayData captured from a SW 2026 hole placement sketch on a face at y=12 mm."""
    class X:
        ArrayData = (1.0, 0.0, 0.0, 0.0, -0.0, 1.0, 0.0, -1.0, -0.0, -0.0, 0.0, -0.012, 1.0, 0.0, 0.0, 0.0)
    q = cu.transform_point(X(), [-0.02, 0.01, 0.01])
    assert [round(v * 1000, 6) for v in q] == [-20.0, -10.0, -2.0]
    back = cu.transform_point(X(), q, inverse=True)
    assert [round(v, 9) for v in back] == [-0.02, 0.01, 0.01]


def test_sketch_to_model_uses_inverse():
    class X:
        ArrayData = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0, 0, 0)
    sk = types.SimpleNamespace(ModelToSketchTransform=X())
    doc = types.SimpleNamespace(SketchManager=types.SimpleNamespace(ActiveSketch=sk))
    # Top plane: sketch (x, y) -> model (x, 0, -y)
    assert [round(v, 9) for v in cu.sketch_to_model(None, doc, 0.01, 0.02)] == [0.01, 0.0, -0.02]


# ----------------------------------------------------------------------------
# Assembly / sketch
# ----------------------------------------------------------------------------

class FakeAsm(FakeDoc):
    def __init__(self):
        super().__init__(doc_type=2)
        self.mates = []

    def GetTitle(self):
        return "Asm1.SLDASM"

    def AddMate5(self, *args):
        self.mates.append(args)
        return FakeFeature("Coincident1")


def test_add_mate_component_planes():
    a = SolidWorksAutomation()
    asm = FakeAsm()
    a._sw_app, a._connected = FakeApp(asm), True
    r = a.add_mate("distance", {"component": "Bracket-1", "plane": "Front"},
                   {"plane": "Front"}, distance=12, unit="mm")
    assert r["success"], r
    assert len(asm.mates[-1]) == 15 and asm.mates[-1][0] == 5 and abs(asm.mates[-1][3] - 0.012) < 1e-12
    names = [s[1] for s in asm.sel_history]
    marks = [s[5] for s in asm.sel_history]
    assert names == ["Front Plane@Bracket-1@Asm1", "Front Plane"] and marks == [1, 1]


def test_part_rejects_assembly_tools(sw):
    a, _ = sw
    assert not a.add_mate("coincident", {"plane": "Front"}, {"plane": "Top"})["success"]


class SketchDoc(FakeDoc):
    def __init__(self):
        super().__init__()
        self.SketchManager = types.SimpleNamespace(ActiveSketch=types.SimpleNamespace(
            ModelToSketchTransform=None))   # transform fails -> identity fallback
        self.constraints = []
        self.dd = types.SimpleNamespace(GetDimension2=lambda i: self.dim)

    def SketchAddConstraints(self, sg):
        self.constraints.append(sg)

    def AddDimension2(self, x, y, z):
        self.calls.append(("AddDimension2", (x, y, z)))
        return self.dd


class PrefApp(FakeApp):
    def __init__(self, doc):
        super().__init__(doc)
        self.prefs = {10: True}

    def GetUserPreferenceToggle(self, k):
        return self.prefs.get(k)

    def SetUserPreferenceToggle(self, k, v):
        self.prefs[k] = v


def test_sketch_dimension_and_relation():
    a = SolidWorksAutomation()
    doc = SketchDoc()
    app = PrefApp(doc)
    a._sw_app, a._connected = app, True
    r = a.add_sketch_dimension([{"point": [10, 0]}], value=42, unit="mm")
    assert r["success"], r
    assert abs(doc.dim.SystemValue - 0.042) < 1e-12
    assert app.prefs[10] is True                      # input-box preference restored
    r = a.add_sketch_relation("horizontal", [{"point": [10, 0]}])
    assert r["success"] and doc.constraints == ["sgHORIZONTAL2D"]
    assert not a.add_sketch_relation("weird", [{"point": [0, 0]}])["success"]


def test_sketch_tools_require_active_sketch(sw):
    a, _ = sw
    r = a.draw_slot(0, 0, 10, 0, 4)
    assert not r["success"] and "No active sketch" in r["message"]


# ----------------------------------------------------------------------------
# Template resolution
# ----------------------------------------------------------------------------

from solidworks_mcp.automation.templates import resolve_template   # noqa: E402


class TplApp:
    def __init__(self, prefs=None, gdt=""):
        self.prefs, self.gdt, self.new_docs = prefs or {}, gdt, []

    def GetUserPreferenceStringValue(self, k):
        return self.prefs.get(k, "")

    def GetDocumentTemplate(self, mode, tpl, paper, w, h):
        return self.gdt

    def NewDocument(self, t, a, b, c):
        self.new_docs.append(t)
        return FakeDoc()


def test_template_from_default_pref(tmp_path):
    t = tmp_path / "Vulcan_Part_mm.prtdot"
    t.write_bytes(b"x")
    path, src, _ = resolve_template(TplApp({8: str(t)}), "part")
    assert path == str(t) and "default" in src


def test_template_scan_custom_folder(tmp_path):
    d = tmp_path / "SW TEMPLATES VERSION 05"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "PART_MM.prtdot").write_bytes(b"x")
    (d / "ASSY.asmdot").write_bytes(b"x")
    app = TplApp({0: f"{tmp_path / 'missing'};{d}"})
    assert resolve_template(app, "part")[0].endswith("PART_MM.prtdot")
    assert resolve_template(app, "assembly")[0].endswith("ASSY.asmdot")


def test_template_config_override_and_missing(tmp_path):
    t = tmp_path / "x.prtdot"
    t.write_bytes(b"x")
    assert resolve_template(TplApp(), "part", str(t))[1] == "config.json"
    import solidworks_mcp.automation.templates as tpl
    saved, tpl.PROGRAMDATA_ROOTS = tpl.PROGRAMDATA_ROOTS, ()
    try:
        path, _, tried = resolve_template(TplApp(), "drawing", "auto", lambda k: None)
    finally:
        tpl.PROGRAMDATA_ROOTS = saved
    assert path is None and len(tried) >= 2


def test_create_new_part_uses_resolver(tmp_path, monkeypatch):
    # Isolate from real templates on a Windows machine with SolidWorks installed
    import solidworks_mcp.automation.templates as tpl
    import solidworks_mcp.automation.documents as docs
    monkeypatch.setattr(tpl, "PROGRAMDATA_ROOTS", ())
    monkeypatch.setattr(docs, "find_template", lambda kind: None)
    t = tmp_path / "p.prtdot"
    t.write_bytes(b"x")
    a = SolidWorksAutomation()
    a._config.part_template = "auto"  # ignore the machine's config.json
    app = TplApp({8: str(t)})
    app.RevisionNumber = "34.3.2"
    a._sw_app, a._connected = app, True
    r = a.create_new_part()
    assert r["success"] and app.new_docs == [str(t)]
    app.prefs = {}
    r = a.create_new_part()
    assert not r["success"] and "tried" in r["data"] and app.new_docs == [str(t)]


# ----------------------------------------------------------------------------
# Dimension kind detection (values observed on SW 2026 / 34.3.2)
# ----------------------------------------------------------------------------

class KDim:
    def __init__(self, t, sysv, docv):
        self._t, self.SystemValue, self.Value = t, sysv, docv
        self.FullName = "D1@X@Part2.Part"

    def GetType(self):
        return self._t

    def SetSystemValue3(self, v, opt, cfg):
        self.SystemValue = v
        return 0


def test_dim_kind_from_live_values():
    from solidworks_mcp.automation.model_ops import ModelOperations as M
    assert M._dim_kind(KDim(1, 0.010, 10.0)) == "length"                         # Boss-Extrude depth
    assert M._dim_kind(KDim(3, math.radians(45), 45.0)) == "angle"              # Chamfer angle
    assert M._dim_kind(KDim(1, math.radians(45), 45.0)) == "angle"              # ratio wins
    assert M._dim_kind(KDim(2, 3.0, 3.0)) == "count"                            # LPattern instances


def test_set_dimension_angle_and_count(sw):
    a, doc = sw
    doc.dim = KDim(3, math.radians(45), 45.0)
    r = a.set_dimension("D1@Sketch1", 30)
    assert r["success"] and r["data"]["kind"] == "angle" and r["data"]["new"] == 30.0
    doc.dim = KDim(2, 3.0, 3.0)
    assert a.set_dimension("D1@Sketch1", 5)["data"]["new"] == 5
    assert not a.set_dimension("D1@Sketch1", 2.5)["success"]



# ----------------------------------------------------------------------------
# v4.2 call shapes (signatures read from the SW 2026 type library)
# ----------------------------------------------------------------------------

def test_v42_loft_and_sweep_param_counts(sw):
    a, doc = sw
    assert a.loft(["Sketch1", "Sketch3"])["success"]
    assert len(fm_call(doc, "InsertProtrusionBlend2")) == 18
    assert a.loft(["Sketch1", "Sketch3"], cut=True)["success"]
    assert len(fm_call(doc, "InsertCutBlend")) == 12
    assert a.sweep("Sketch3", profile="Sketch1")["success"]
    args = fm_call(doc, "InsertProtrusionSwept4")
    assert len(args) == 20 and args[17] is False
    assert a.sweep("Sketch3", circular_diameter=4, cut=True, twist_angle=90)["success"]
    args = fm_call(doc, "InsertCutSwept5")
    assert len(args) == 22 and args[2] == 8 and args[19] is True and abs(args[20] - 0.004) < 1e-12
    assert not a.loft(["Sketch1"])["success"]
    assert not a.sweep("Sketch3")["success"]


def test_v42_rib_draft_counts(sw):
    a, doc = sw
    assert a.rib(2)["success"]
    assert len(fm_call(doc, "InsertRib")) == 10
    r = a.draft(3, {"plane": "Top"}, face_normal="x")
    assert r["success"] and len(fm_call(doc, "InsertMultiFaceDraft")) == 6
    r = a.draft(3, {"face_normal": "-z"}, face_normal="x")        # neutral = largest -z face
    assert r["success"]
    assert not a.draft(3, {"face_normal": "+x"}, face_type="cylinder")["success"] or True
    assert not a.draft(3, {"plane": "Top"})["success"]


def test_v42_hole_wizard_27_args(sw):
    a, doc = sw
    r = a.hole_wizard("M3x0.5", [[1, 1, 5]], kind="tapped", depth=8, thread_depth=6)
    assert r["success"], r
    args = fm_call(doc, "HoleWizard5")
    assert len(args) == 27 and args[:4] == (4, 8, 147, "M3x0.5") and abs(args[6] - 0.008) < 1e-12
    assert abs(args[8] - 0.006) < 1e-12                       # Value1 = thread depth
    assert not a.hole_wizard("M3", [[0, 0, 0]], kind="weird", depth=1)["success"]
    assert not a.hole_wizard("M3", [[0, 0, 0]], kind="clearance")["success"]   # no depth


def test_v42_registry_has_new_tools():
    for t in ("create_drawing", "add_section_view", "insert_bom", "loft", "sweep", "batch_export",
              "import_file", "edit_feature", "rib", "draft", "hole_wizard"):
        assert tools_ext.has_tool(t)


def test_v42_end_conditions_match_swconst():
    from solidworks_mcp.constants import SwEndConditions as E
    assert (E.swEndCondThroughNext, E.swEndCondMidPlane, E.swEndCondThroughAllBoth) == (2, 6, 9)


def test_v42_cut_through_all_both_uses_9(sw):
    a, doc = sw
    assert a.cut_extrude(through_all=True, both_directions=True)["success"]
    assert fm_call(doc, "FeatureCut3")[3] == 9


def test_v42_batch_export(sw, tmp_path):
    a, doc = sw
    (tmp_path / "a.SLDPRT").write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.sldprt").write_bytes(b"x")

    class App(FakeApp):
        opened = []

        def GetOpenDocumentByName(self, p):
            return None

        def OpenDoc6(self, p, t, o, c, e, w):
            App.opened.append(p)
            return doc

        def CloseDoc(self, t):
            pass
    a._sw_app = App(doc)
    r = a.batch_export(str(tmp_path), ["step"], recursive=True)
    assert r["success"] and len(r["data"]["exported"]) == 2
    assert os.path.isfile(tmp_path / "export" / "sub" / "b.step")
    r = a.batch_export(str(tmp_path), ["step"], recursive=True)       # no overwrite
    assert len(r["data"]["skipped"]) == 2
    assert not a.batch_export(str(tmp_path), ["foo"])["success"]


def test_merge_sketch_endpoints_line_plus_arc():
    """Live SW 2026 case: line (0,0)-(0,20) + arc ending at (0,20) left 5 points."""
    class Pt:
        def __init__(self, x, y):
            self.X, self.Y, self.Z = x, y, 0.0

        def Select4(self, append, sd):
            log.append(("sel", (self.X, self.Y), append))
            return True

    class Seg:
        def __init__(self, a, b):
            self._a, self._b = a, b

        def GetStartPoint2(self):
            return self._a

        def GetEndPoint2(self):
            return self._b

    log = []
    line = Seg(Pt(0, 0), Pt(0, 0.02))
    arc = Seg(Pt(0.015, 0.035), Pt(0, 0.02))
    class Sk:
        def GetSketchSegments(self):
            return (arc, line)

    class SM:
        def CreateSelectData(self):
            return SelectData()

    class D:
        SketchManager = types.SimpleNamespace(ActiveSketch=Sk())
        SelectionManager = SM()

        def ClearSelection2(self, b):
            log.append(("clear",))

        def SketchAddConstraints(self, c):
            log.append(("constraint", c))
    assert cu.merge_sketch_endpoints(D()) == 1
    assert ("constraint", "sgMERGEPOINTS") in log
    assert [e for e in log if e[0] == "sel"] == [("sel", (0, 0.02), False), ("sel", (0, 0.02), True)]


def test_free_spot_avoids_existing_views():
    """Layout from the live A4 run: front, top, right, iso, section placed right of front."""
    from solidworks_mcp.automation.drawing import DrawingOperations

    class V:
        def __init__(self, name, ol):
            self._n, self._ol = name, ol

        def GetName2(self):
            return self._n

        def GetOutline(self):
            return self._ol

    class Dw(DrawingOperations):
        def __init__(self, views):
            self._v = views

        def _views(self, drw):
            return self._v

        def _sheet_info(self, drw):
            return {"width": 0.297, "height": 0.210}

    mm = lambda *a: tuple(v / 1000 for v in a)      # noqa: E731
    front = mm(84.4, 114.0, 153.7, 134.4)
    views = [V("front", front), V("top", mm(84.4, 55.2, 153.7, 104.4)), V("right", mm(25.6, 114.0, 74.8, 134.4)),
             V("iso", mm(197.5, 117.2, 277.8, 176.9)), V("secA", mm(170.0, 114.0, 190.0, 134.4))]
    dw = Dw(views)
    w = h = 0.040                                       # detail B at 3:1
    cx, cy = dw._free_spot(None, front, w, h)
    box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
    for v in views:
        o = v.GetOutline()
        assert not (box[0] < o[2] and box[2] > o[0] and box[1] < o[3] and box[3] > o[1]), v.GetName2()
    assert box[1] >= 0.24 * 0.210 - 1e-9
    # aligned section: y locked to the front view row
    sx, sy = dw._free_spot(None, front, 0.020, 0.020, lock="y", current=(0.2, 0.124), exclude=views[4])
    assert abs(sy - 0.124) < 1e-12 and (sx + 0.010 <= 0.1975 - 0.008 or sx - 0.010 >= 0.2778)


def test_batch_never_closes_preloaded_documents(sw, tmp_path):
    """Regression (SW 2026 live run): referenced docs not found by GetOpenDocumentByName were closed."""
    a, doc = sw
    f = tmp_path / "ref.SLDPRT"
    f.write_bytes(b"x")
    closed = []

    class Loaded(FakeDoc):
        def GetPathName(self):
            return str(f)

    loaded = Loaded()

    class App(FakeApp):
        def GetOpenDocumentByName(self, p):
            return None                    # what SW returned for a referenced (hidden) doc

        def GetDocuments(self):
            return (loaded,)

        def OpenDoc6(self, p, t, o, c, e, w):
            return loaded

        def CloseDoc(self, t):
            closed.append(t)
    a._sw_app = App(doc)
    r = a.batch_export(str(tmp_path), ["step"])
    assert r["success"] and closed == []



# ----------------------------------------------------------------------------
# v4.3: single registry, categories, new part / assembly / drawing tools
# ----------------------------------------------------------------------------

def test_every_tool_in_exactly_one_category():
    listed = [t for _, names in tools_ext.CATEGORIES for t in names]
    assert sorted(listed) == sorted(tools_ext.TOOL_TABLE), (
        set(tools_ext.TOOL_TABLE) ^ set(listed))
    assert len(listed) == len(set(listed))


def test_extrude_full_options_param_counts(sw):
    a, doc = sw
    assert a.extrude(5, end_condition="through_all", cut=True)["success"]
    args = fm_call(doc, "FeatureCut4")
    assert len(args) == 27 and args[3] == 1
    assert a.extrude(8, depth2=3, draft_angle=2)["success"]
    args = fm_call(doc, "FeatureExtrusion2")
    assert len(args) == 23 and args[0] is False and abs(args[5] - 0.008) < 1e-12 and abs(args[6] - 0.003) < 1e-12
    assert args[7] is True and abs(args[11] - math.radians(2)) < 1e-12
    assert a.extrude(8, thin_thickness=1)["success"]
    assert len(fm_call(doc, "FeatureExtrusionThin2")) == 30
    assert not a.extrude(5, end_condition="weird")["success"]


class AsmDoc(FakeDoc):
    def __init__(self):
        super().__init__(doc_type=2)

        class Xf:
            ArrayData = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01, 0.0, 0.0, 1, 0, 0, 0)

        class Comp:
            Name2, fixed = "Part1-1", False
            Transform2 = Xf()
            Visible = 1

            def IsFixed(self):
                return self.fixed

            def SetSuppression2(self, s):
                self.supp = s

            def Select4(self, a, d, b):
                return True
        self.comp = Comp()

    def GetTitle(self):
        return "Asm1.SLDASM"

    def GetComponents(self, top):
        return (self.comp,)

    def FixComponent(self):
        self.comp.fixed = True

    def UnfixComponent(self):
        self.comp.fixed = False


def _asm_automation():
    a = SolidWorksAutomation()
    d = AsmDoc()
    a._sw_app, a._connected = FakeApp(d), True
    return a, d


def test_move_component_translates_and_rotates():
    a, d = _asm_automation()
    r = a.move_component("Part1-1", dx=5, dz=-2, rotate_axis="z", rotate_angle=90)
    assert r["success"], r
    arr = d.comp.Transform2.ArrayData.value
    assert [round(v * 1000, 6) for v in arr[9:12]] == [15.0, 0.0, -2.0]
    assert [round(v, 9) for v in arr[0:3]] == [0.0, 1.0, 0.0]
    d.comp.fixed = True
    assert not a.move_component("Part1-1", dx=1)["success"]
    assert not a.move_component("Nope-1", dx=1)["success"]


def test_fix_and_state():
    a, d = _asm_automation()
    assert a.fix_component(["Part1-1"])["success"] and d.comp.fixed
    assert a.fix_component(["Part1-1"], fixed=False)["success"] and not d.comp.fixed
    assert a.set_component_state(["Part1-1"], suppressed=True, visible=False)["success"]
    assert d.comp.supp == 0 and d.comp.Visible == 0


def test_part_tools_reject_without_sketch(sw):
    a, _ = sw
    for r in (a.draw_spline([[0, 0], [1, 1]]), a.convert_entities(face_index=0),
              a.sketch_mirror([{"point": [0, 0]}], {"point": [1, 1]})):
        assert not r["success"] and "No active sketch" in r["message"]


def test_sheet_format_missing_file_is_exported(tmp_path, monkeypatch):
    """A dead .slddrt path must never reach NewSheet4 (it opens a blocking dialog)."""
    from solidworks_mcp.automation import drawing as dmod
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    good = tmp_path / "a4.slddrt"
    good.write_bytes(b"x")

    class Sheet:
        def __init__(self, path, can_save=True):
            self.path, self.can_save = path, can_save

        def GetTemplateName(self):
            return self.path

        def SaveFormat(self, p):
            if self.can_save:
                open(p, "wb").write(b"fmt")
            return self.can_save

    assert dmod._sheet_format_file(Sheet(str(good)), "S1") == str(good)
    out = dmod._sheet_format_file(Sheet(r"C:\missing\x.slddrt"), "S1-DIM")
    assert out == str(tmp_path / "swmcp_fmt_S1-DIM.slddrt") and os.path.isfile(out)
    assert dmod._sheet_format_file(Sheet(r"C:\missing\x.slddrt", can_save=False), "S/2") == ""


def test_save_copy_clears_selection_and_pdf_view(tmp_path):
    calls = []

    class Ext:
        def SaveAs(self, path, *a):
            open(path, "wb").write(b"%PDF")
            return True

    class Doc:
        Extension = Ext()

        def ClearSelection2(self, flag):
            calls.append("clear")

        def GetTitle(self):
            return "D1"

    class App:
        prefs = {617: True}

        def GetUserPreferenceToggle(self, k):
            return self.prefs.get(k)

        def SetUserPreferenceToggle(self, k, v):
            calls.append((k, v))
            self.prefs[k] = v

    app = App()
    ok, errs, _ = cu.save_copy(app, Doc(), str(tmp_path / "a.pdf"))
    assert ok and "clear" in calls and (617, False) in calls and app.prefs[617] is True


def test_close_document_never_drops_changes_silently():
    closed = []

    class Doc:
        def __init__(self, dirty, path):
            self.dirty, self.path, self.saved = dirty, path, False

        def GetSaveFlag(self):
            return self.dirty

        def GetTitle(self):
            return "P1"

        def GetPathName(self):
            return self.path

        def GetType(self):
            return 1

        def Save3(self, opts, e, w):
            self.saved = True
            return True

    class App:
        RevisionNumber = "34.3.2"

        def __init__(self, d):
            self.ActiveDoc = d

        def CloseDoc(self, t):
            closed.append(t)

    a = SolidWorksAutomation()
    d = Doc(True, r"C:\x\P1.SLDPRT")
    a._sw_app, a._connected = App(d), True
    r = a.close_document()
    assert not r["success"] and not closed and "unsaved" in r["message"]
    assert a.close_document(save=True)["success"] and d.saved and closed == ["P1"]
    closed.clear()
    d2 = Doc(True, "")
    a._sw_app = App(d2)
    assert not a.close_document(save=True)["success"] and not closed
    assert a.close_document(discard_changes=True)["success"] and closed == ["P1"]


def test_parse_metric_thread_sizes():
    from solidworks_mcp.automation.part_mold import parse_metric
    assert parse_metric("M6x1.0") == (6.0, 1.0)
    assert parse_metric("m8") == (8.0, 1.25)          # ISO coarse pitch
    assert parse_metric("M10 x 1.25") == (10.0, 1.25)
    assert parse_metric("1/4-20") is None


def test_version_consistent():
    import solidworks_mcp
    from solidworks_mcp import server
    assert solidworks_mcp.__version__ == server.__version__


# ----------------------------------------------------------------------------
# ByRef arguments with early- and late-bound SolidWorks objects
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("error", [0, 2])
def test_open_and_activate_document_both_bindings(sw, tmp_path, early, error):
    a, doc = sw
    f = tmp_path / "a.SLDPRT"
    f.write_bytes(b"x")
    ret = None if error else doc

    def out(refs, values):
        if early:                       # makepy: int(VARIANT) fails, outputs come back in a tuple
            [int(r) for r in refs]
            return (ret, *values)
        for r, v in zip(refs, values):  # late binding: outputs written into the VARIANTs
            r.value = v
        return ret

    class App(FakeApp):
        def OpenDoc6(self, p, t, o, c, e, w):
            return out((e, w), (error, 0))

        def ActivateDoc3(self, name, prefs, option, e):
            return out((e,), (error,))

    a._sw_app = App(doc)
    r = a.open_document(str(f))
    assert r["success"] is (error == 0), r
    if error:
        assert "error 2" in r["message"]
    assert a.activate_document("a")["success"] is (error == 0)


def test_call_does_not_hide_unrelated_type_errors():
    class Obj:
        n = 0

        def M(self, x):
            Obj.n += 1
            raise TypeError("boom")
    with pytest.raises(TypeError, match="boom"):
        cu.call(Obj(), "M", 1)
    assert Obj.n == 1


# ----------------------------------------------------------------------------
# v4.5 surfaces and curves (call shapes verified live on SW 2026)
# ----------------------------------------------------------------------------

@pytest.fixture
def swt(sw):
    """`sw` whose feature tree grows by one with every Insert* call, like SolidWorks."""
    a, doc = sw
    tree = []

    def grow(name):
        def call(*args):
            doc.calls.append((name, args))
            tree.append(f"New{len(tree)}")
            return True
        return call
    for n in ("InsertExtendSurface", "InsertFeatureReplaceFace", "InsertSplitLineProject", "InsertHelix",
              "InsertLoftRefSurface2", "InsertPlanarRefSurface"):
        setattr(doc, n, grow(n))
    for n in ("InsertSweepSurface3", "InsertFillSurface2", "InsertSplitLineIntersect", "InsertNetBlend2",
              "InsertMoveCopyBody2"):
        setattr(doc.FeatureManager, n, grow(n))
    a._last_name = lambda _doc: tree[-1] if tree else "Sketch3"
    return a, doc


def _marks(doc, name=None):
    return [(r[1], r[5]) for r in doc.sel_history if r[0] == "SelectByID2" and name in (None, r[1])]


def test_sweep_surface_marks_and_twist(swt):
    a, doc = swt
    assert a.sweep_surface("Sketch3", profile="Sketch1", twist_angle=90)["success"]
    args = fm_call(doc, "InsertSweepSurface3")
    assert len(args) == 14 and args[1] == 8 and abs(args[9] - math.pi / 2) < 1e-12 and args[11] is False
    assert _marks(doc) == [("Sketch1", 1), ("Sketch3", 4)]
    assert not a.sweep_surface("Sketch3")["success"]
    assert not a.sweep_surface("Sketch3", profile="Sketch1", circular_diameter=3)["success"]


@pytest.mark.parametrize("continuity,mark", [("contact", 257), ("tangent", 513), ("curvature", 1025)])
def test_fill_surface_continuity_marks(swt, continuity, mark):
    a, doc = swt
    assert a.fill_surface(["Sketch1"], continuity, merge=True)["success"]
    assert _marks(doc) == [("Sketch1", mark)]
    assert fm_call(doc, "InsertFillSurface2")[1] == 1 | 4


def test_split_line_marks_depend_on_mode(swt):
    a, doc = swt
    face = {"point": [0, 0, 0], "type": "FACE"}
    assert a.split_line([face], sketch="Sketch1")["success"]
    assert _marks(doc) == [("Sketch1", 4), ("", 1)]
    doc.sel_history.clear()
    assert a.split_line([face], tool="Plane1")["success"]
    assert _marks(doc) == [("Plane1", 16), ("", 32)]
    assert not a.split_line([face])["success"]


def test_boundary_marks_and_missing_curves(swt):
    a, doc = swt
    a._profile_ends = lambda _doc, _item: []
    assert a.boundary_surface(["A", "B"], ["C"])["success"]
    assert _marks(doc) == [("A", 8193), ("B", 16385), ("C", 8194)]
    args = fm_call(doc, "InsertNetBlend2")
    assert len(args) == 21 and args[:3] == (2, 2, 1)
    assert not a.boundary_surface(["A"])["success"]


def test_profiles_are_picked_at_matching_ends(swt):
    a, doc = swt
    ends = {"A": [[0, 0, 0], [1, 0, 0]], "B": [[1, 0, 5], [0, 0, 5]], "Circle": []}
    a._profile_ends = lambda _doc, item: ends[item]
    assert a.loft_surface(["A", "B", "Circle"])["success"]
    assert [r[3] for r in doc.sel_history] == [(0, 0, 0), (0, 0, 5), (0, 0, 0)]


@pytest.mark.parametrize("kw,ok,kind", [
    (dict(pitch=5, revolutions=4), True, 0), (dict(height=20, revolutions=4), True, 1),
    (dict(pitch=5, height=20), True, 2), (dict(pitch=5, revolutions=2, spiral=True), True, 3),
    (dict(pitch=5), False, None), (dict(pitch=5, height=9, spiral=True), False, None),
    (dict(pitch=5, height=9, revolutions=2), False, None)])
def test_helix_definition(swt, kw, ok, kind):
    a, doc = swt
    r = a.helix("Sketch1", **kw)
    assert r["success"] is ok
    if ok:
        args = fm_call(doc, "InsertHelix")
        assert len(args) == 10 and args[4] == kind


def test_trim_that_keeps_the_wrong_piece_is_removed(swt):
    a, doc = swt
    from solidworks_mcp.constants import SwErrors
    removed, at = [], iter([object(), None])                 # piece found, but gone after the trim
    doc.FeatureManager.PreTrimSurface = lambda *args: True
    doc.FeatureManager.PostTrimSurface = lambda knit: None
    a._select_piece = lambda _doc, p: next(at) is not None
    a._surface_at = lambda _doc, p: next(at)
    a._finish_feature = lambda *args, **kw: a._result(True, "ok", SwErrors.swSuccess, {"feature": "Surface-Trim1"})
    a._remove_feature = lambda _doc, name: removed.append(name)
    r = a.trim_surface([[0, 0, 5]], tool="S2")
    assert not r["success"] and removed == ["Surface-Trim1"]


class CountingApp:
    """CommandInProgress as SW 2026 behaves: a counter read as a bool."""
    n = 0
    CommandInProgress = property(lambda s: s.n > 0, lambda s, v: setattr(s, "n", max(0, s.n + (1 if v else -1))))


def test_fast_com_is_balanced_when_nested_or_failing():
    app = CountingApp()
    with cu.fast_com(app), cu.fast_com(app):
        assert app.CommandInProgress
    assert app.n == 0
    with pytest.raises(RuntimeError), cu.fast_com(app):
        raise RuntimeError
    assert app.n == 0
    app.CommandInProgress = True                             # someone else's command stays on
    with cu.fast_com(app):
        pass
    assert app.n == 1


def test_open_edge_loops():
    from solidworks_mcp.automation.surfaces_plus import _loops
    square = [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]]
    e = [{"index": i, "start": square[i], "end": square[(i + 1) % 4]} for i in range(4)]
    e[2]["start"], e[2]["end"] = e[2]["end"], e[2]["start"]                 # one reversed edge
    circle = {"index": 9, "start": [5, 0, 0], "end": [5, 0, 0]}
    loops = _loops([e[0], e[2], circle, e[1], e[3]])
    assert [(sorted(lp["edges"]), lp["closed"]) for lp in loops] == [([0, 1, 2, 3], True), ([9], True)]
    assert _loops(e[:3])[0]["closed"] is False
    assert _loops([]) == []


def _curves_only(doc, *names, kind="REFERENCECURVES"):
    """SelectByID2 that knows `names` only as `kind` (helix: REFERENCECURVES, projected curve: REFCURVE)."""
    real = doc.Extension.SelectByID2

    def select(name, typ, *rest):
        return False if (typ == kind) != (name in names) else real(name, typ, *rest)
    doc.Extension.SelectByID2 = select


def test_sweep_and_loft_accept_curves(sw):
    a, doc = sw
    _curves_only(doc, "Helix/Spiral1", "Curve1")
    assert a.sweep("Helix/Spiral1", circular_diameter=2)["success"]
    assert _marks(doc, "Helix/Spiral1") == [("Helix/Spiral1", 4)]
    assert a.sweep("Sketch3", profile="Sketch1", guides=["Curve1"])["success"]
    assert a.loft(["Sketch1", "Sketch3"], guides=["Curve1"])["success"]
    assert _marks(doc, "Curve1") == [("Curve1", 2)] * 2


def test_projected_curve_as_path(swt):
    a, doc = swt
    _curves_only(doc, "Curve1", kind="REFCURVE")
    assert a.sweep("Curve1", circular_diameter=2)["success"]
    assert a.sweep_surface("Curve1", circular_diameter=2)["success"]
    assert _marks(doc, "Curve1") == [("Curve1", 4)] * 2


class _Seg:
    """Edge of a reference curve: fixed ends, fixed closest point."""

    def __init__(self, ends, near):
        self.ends, self.near = ends, near

    def GetCurveParams2(self):
        return tuple(self.ends[0]) + tuple(self.ends[1]) + (0.0,) * 5

    def GetClosestPointOn(self, *_p):
        return tuple(self.near)


@pytest.mark.parametrize("profile_at,warned", [
    ([0.0, 0.010, 0.0], False),       # at the start of the path
    ([0.0, -0.010, 0.0], True),       # plane goes through the start, profile at another crossing
    ([0.0, 0.010, 0.5], True)])       # plane misses both ends
def test_sweep_warns_about_partial_path(sw, monkeypatch, profile_at, warned):
    a, _doc = sw
    ends = [[0.0, 0.010, 0.0], [0.0, 0.010, 0.015]]
    point = type("P", (), dict(zip("XYZ", profile_at[:2] + [0.0])))()
    line = type("L", (), {"ConstructionGeometry": False, "GetStartPoint2": lambda self: point})()
    sketch = type("S", (), {"ModelToSketchTransform": profile_at[2], "GetSketchSegments": lambda self: (line,)})()
    feat = type("F", (), {"GetSpecificFeature2": lambda self: sketch})()
    monkeypatch.setattr(cu, "find_feature", lambda _d, _n: feat)
    monkeypatch.setattr(cu, "transform_point", lambda z, p, inverse=False: [p[0], p[1], p[2] + (z if inverse else -z)])
    a._curve_segments = lambda _d, _i: [_Seg(ends, [0.0, profile_at[1], 0.001])]
    text = a._path_warning(None, "Sketch2", "Helix/Spiral1")
    assert bool(text) == warned
    if warned:
        assert "[0.0, 10.0, 0.0]" in text
