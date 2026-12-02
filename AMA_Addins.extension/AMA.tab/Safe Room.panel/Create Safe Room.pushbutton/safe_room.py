# -*- coding: utf-8 -*-
"""
Safe Room generator for Revit (written for the Revit 2022+ API, targeting Revit 2026).

Creates a new project from VAULT_STRUCTURAL.rte and models:
  * Global parameters SR_Length = 21'-4", SR_Width = 13'-4", SR_EaveHeight = 8'-0",
    SR_RoofOverhang = 4" (slab sketch edges are dimensioned to the walls and labeled with it)
  * Four 8" CMU bearing walls, outside face to outside face = SR_Length x SR_Width,
    height = SR_EaveHeight (wall height and the dimensions are bound to the parameters)
  * A "Roof Bearing" level at SR_EaveHeight
  * A concrete roof slab bearing on the walls, overhanging their outside faces by 4"
    on all four sides: 8" at the eaves, 12" at a ridge
    that runs parallel to the long (SR_Length) walls. Flat soffit, sloped top
    (variable-thickness layer + shape-edit ridge).
  * A 6" slab on grade under the walls (edges locked to the walls' outside faces), a perimeter
    turndown flush with the outside face, and a continuous footing centered under the wall with
    its top at the bottom of the turndown. Global parameters SR_TurndownDepth = 24" (from top of
    slab), SR_TurndownWidth = 12", SR_FootingWidth = 30", SR_FootingThickness = 12" drive them
    through two Structural Foundation families built in the project ("SR Slab Turndown",
    "SR Continuous Footing").

The new project is saved next to the template as "Safe Room.rvt".

How to run
  * pyRevit / RevitPythonShell: run this file. The finished model is opened and activated.
  * Dynamo (Revit 2026, CPython3): open any project, add a Python Script node containing
        exec(open(r"D:\\repos\\claude-skills\\revit-safe-room\\safe_room.py").read())
    and run. The node output lists the report; open "Safe Room.rvt" afterward.
"""
import os
import datetime

import clr
clr.AddReference("RevitAPI")
clr.AddReference("System")
from System.Collections.Generic import List
import math
from Autodesk.Revit.DB import (
    BuiltInParameter, CompoundStructure, CompoundStructureLayer, Curve, CurveArrArray, CurveArray,
    CurveElement, CurveLoop, DoubleParameterValue, Element, ElementId, ElementTransformUtils,
    FailureProcessingResult, FailureSeverity, FamilyInstanceReferenceType, FilteredElementCollector,
    Floor, FloorType, GlobalParameter, GlobalParametersManager, GroupTypeId, HostObjectUtils,
    IFailuresPreprocessor, IFamilyLoadOptions, JoinGeometryUtils, Level, Line, Material,
    MaterialFunctionAssignment, Options, PlanarFace, Plane, ReferenceArray, ReferencePlane,
    SaveAsOptions, ShellLayerType, SketchEditScope, SketchPlane, Solid, SpecTypeId, Transaction,
    TransactionStatus, ViewFamily, ViewFamilyType, ViewPlan, ViewSection, ViewType, Wall, WallKind,
    WallType, XYZ,
)
from Autodesk.Revit.DB.Structure import StructuralType

# ---------------------------------------------------------------- inputs (feet)
FOLDER = r"D:\repos\claude-skills\revit-safe-room"
try:
    FOLDER = os.path.dirname(os.path.abspath(__file__))
except NameError:
    pass
# A caller (e.g. the pyRevit "Create Safe Room" button) can pass these in through exec globals.
TEMPLATE = globals().get("SAFE_ROOM_TEMPLATE") or os.path.join(FOLDER, "SAFE_ROOM.rte")
OUTPUT = globals().get("SAFE_ROOM_OUTPUT") or os.path.join(FOLDER, "Safe Room.rvt")

LENGTH = 21.0 + 4.0 / 12.0      # outside, long direction (X)
WIDTH = 13.0 + 4.0 / 12.0       # outside, short direction (Y)
EAVE_HEIGHT = 8.0               # top of wall / bearing of roof slab
SLAB_EAVE = 8.0 / 12.0          # slab thickness at eaves
SLAB_RIDGE = 12.0 / 12.0        # slab thickness at ridge
OVERHANG = 4.0 / 12.0           # roof slab overhang past outside face of walls, all four sides
CMU_FALLBACK_WIDTH = 7.625 / 12.0  # actual width of 8" nominal CMU if a type must be made
SOG = 6.0 / 12.0                # slab on grade thickness (type property, not a global parameter)
TD_DEPTH = 24.0 / 12.0          # turndown depth, from top of slab
TD_WIDTH = 12.0 / 12.0          # turndown width, inward from outside face of wall
FTG_WIDTH = 30.0 / 12.0         # continuous footing width, centered on the wall
FTG_THICK = 12.0 / 12.0         # continuous footing thickness, top at bottom of turndown

P_LENGTH, P_WIDTH, P_HEIGHT = "SR_Length", "SR_Width", "SR_EaveHeight"
P_OVERHANG = "SR_RoofOverhang"
P_TD_DEPTH, P_TD_WIDTH = "SR_TurndownDepth", "SR_TurndownWidth"
P_FTG_WIDTH, P_FTG_THICK = "SR_FootingWidth", "SR_FootingThickness"
FAM_TD, FAM_FTG = "SR Slab Turndown", "SR Continuous Footing"

report = []


def log(msg):
    report.append(msg)
    try:
        print(msg)
    except Exception:
        pass


def ftin(feet):
    sign = "-" if feet < 0 else ""
    total_in = round(abs(feet) * 12.0 * 16.0) / 16.0
    ft = int(total_in // 12)
    inch = total_in - ft * 12
    inch_txt = ("%.4f" % inch).rstrip("0").rstrip(".")
    return "%s%d'-%s\"" % (sign, ft, inch_txt)


def name_of(e):
    try:
        return e.Name
    except Exception:
        return Element.Name.GetValue(e)


def ids_equal(a, b):
    return a is not None and b is not None and a.Equals(b)


# ---------------------------------------------------------------- environment
def get_uiapp():
    try:
        return __revit__  # pyRevit / RevitPythonShell  # noqa: F821
    except NameError:
        clr.AddReference("RevitServices")
        from RevitServices.Persistence import DocumentManager
        return DocumentManager.Instance.CurrentUIApplication


IN_DYNAMO = False
try:
    __revit__  # noqa: F821
except NameError:
    IN_DYNAMO = True


# ---------------------------------------------------------------- lookups
def find_material(doc, keywords):
    mats = list(FilteredElementCollector(doc).OfClass(Material))
    for kw in keywords:
        for m in mats:
            if kw.upper() in name_of(m).upper():
                return m.Id
    return ElementId.InvalidElementId


def get_base_level(doc):
    levels = sorted(FilteredElementCollector(doc).OfClass(Level), key=lambda l: l.Elevation)
    for l in levels:
        if abs(l.Elevation) < 1e-6:
            return l
    return levels[0]


def get_cmu_wall_type(doc):
    lo, hi = 7.5 / 12.0 - 1e-6, 8.0 / 12.0 + 1e-6
    basics = [wt for wt in FilteredElementCollector(doc).OfClass(WallType) if wt.Kind == WallKind.Basic]
    scored = []
    for wt in basics:
        n = name_of(wt).upper()
        if lo <= wt.Width <= hi:
            if "CMU" in n:
                scored.append((0, wt))
            elif "MASONRY" in n or "BLOCK" in n:
                scored.append((1, wt))
    if scored:
        scored.sort(key=lambda s: s[0])
        log("Wall type: using existing '%s' (%s thick)" % (name_of(scored[0][1]), ftin(scored[0][1].Width)))
        return scored[0][1]
    new = basics[0].Duplicate('CMU 8" Safe Room')
    mat = find_material(doc, ["Concrete Masonry", "CMU", "Masonry"])
    cs = CompoundStructure.CreateSingleLayerCompoundStructure(
        MaterialFunctionAssignment.Structure, CMU_FALLBACK_WIDTH, mat)
    new.SetCompoundStructure(cs)
    log("Wall type: no 8\" CMU type in template; created '%s' (%s actual)" % (name_of(new), ftin(CMU_FALLBACK_WIDTH)))
    return new


def get_roof_slab_type(doc):
    ftypes = [f for f in FilteredElementCollector(doc).OfClass(FloorType) if not f.IsFoundationSlab]
    base = next((f for f in ftypes if "CONCRETE" in name_of(f).upper()), ftypes[0])
    new = base.Duplicate('Concrete Roof Slab 8" Variable')
    mat = find_material(doc, ["Cast-in-Place", "Concrete"])
    # start from the floor type's own structure so floor-specific settings (end caps) stay valid
    cs = base.GetCompoundStructure()
    layers = List[CompoundStructureLayer]()
    layers.Add(CompoundStructureLayer(SLAB_EAVE, MaterialFunctionAssignment.Structure, mat))
    cs.SetLayers(layers)
    cs.SetNumberOfShellLayers(ShellLayerType.Exterior, 0)
    cs.SetNumberOfShellLayers(ShellLayerType.Interior, 0)
    cs.StructuralMaterialIndex = 0
    cs.VariableLayerIndex = 0   # top of this layer follows shape edits; soffit stays flat
    new.SetCompoundStructure(cs)
    log("Roof slab type: created '%s' (8\" variable concrete layer, from '%s')" % (name_of(new), name_of(base)))
    return new


def get_plan_view(doc, level):
    for v in FilteredElementCollector(doc).OfClass(ViewPlan):
        if not v.IsTemplate and v.GenLevel is not None and ids_equal(v.GenLevel.Id, level.Id):
            return v
    vft = next(t for t in FilteredElementCollector(doc).OfClass(ViewFamilyType)
               if t.ViewFamily in (ViewFamily.StructuralPlan, ViewFamily.FloorPlan))
    return ViewPlan.Create(doc, vft.Id, level.Id)


def get_elevation_view(doc):
    for v in FilteredElementCollector(doc).OfClass(ViewSection):
        if not v.IsTemplate and v.ViewType == ViewType.Elevation:
            return v
    return None


# ---------------------------------------------------------------- parameters
def make_global_param(doc, name, value):
    try:
        from Autodesk.Revit.DB import SpecTypeId
        gp = GlobalParameter.Create(doc, name, SpecTypeId.Length)
    except ImportError:
        from Autodesk.Revit.DB import ParameterType
        gp = GlobalParameter.Create(doc, name, ParameterType.Length)
    gp.SetValue(DoubleParameterValue(value))
    log("Global parameter %s = %s" % (name, ftin(value)))
    return gp


def label_dimension(dim, gp):
    """Label a dimension with a global parameter so the parameter drives the geometry."""
    try:
        if gp.CanLabelDimension(dim.Id):
            gp.LabelDimension(dim.Id)
            return True
        log("  ! %s cannot label dimension %s" % (name_of(gp), dim.Id))
    except Exception as ex:
        log("  ! labeling with %s failed: %s" % (name_of(gp), ex))
    return False


# ---------------------------------------------------------------- slab shape editing
def slab_editor(floor):
    ed = floor.GetSlabShapeEditor() if hasattr(floor, "GetSlabShapeEditor") else floor.SlabShapeEditor
    if hasattr(ed, "Enable"):
        try:
            ed.Enable()
        except Exception:
            pass
    return ed


def call_first(obj, names, *args):
    for n in names:
        fn = getattr(obj, n, None)
        if fn is not None:
            return fn(*args)
    raise AttributeError("none of %s on %s" % (names, obj))


def vertex_near(ed, x, y, tol=0.01):
    for v in ed.SlabShapeVertices:
        if abs(v.Position.X - x) < tol and abs(v.Position.Y - y) < tol:
            return v
    return None


def add_ridge(doc, floor, z_top, rise):
    ed = slab_editor(floor)
    y = WIDTH / 2.0
    ends = []
    for x, inset in ((-OVERHANG, 1.0), (LENGTH + OVERHANG, -1.0)):
        try:
            v = call_first(ed, ["AddPoint", "DrawPoint"], XYZ(x, y, z_top))
        except Exception:
            # some releases refuse a point exactly on the boundary; nudge 1/16" inboard
            x = x + inset * (1.0 / 192.0)
            v = call_first(ed, ["AddPoint", "DrawPoint"], XYZ(x, y, z_top))
        ends.append((x, v))
    call_first(ed, ["AddSplitLine", "DrawSplitLine"], ends[0][1], ends[1][1])
    doc.Regenerate()
    for x, _ in ends:
        v = vertex_near(ed, x, y)
        call_first(ed, ["ModifySubElement"], v, rise)
    doc.Regenerate()
    return ed


# ---------------------------------------------------------------- build
def build(doc):
    if not GlobalParametersManager.AreGlobalParametersAllowed(doc):
        raise Exception("Global parameters are not allowed in this document")

    gp_l = make_global_param(doc, P_LENGTH, LENGTH)
    gp_w = make_global_param(doc, P_WIDTH, WIDTH)
    gp_h = make_global_param(doc, P_HEIGHT, EAVE_HEIGHT)
    make_global_param(doc, P_OVERHANG, OVERHANG)   # bound in bind_roof_overhang, after this transaction
    for name, value in ((P_TD_DEPTH, TD_DEPTH), (P_TD_WIDTH, TD_WIDTH),
                        (P_FTG_WIDTH, FTG_WIDTH), (P_FTG_THICK, FTG_THICK)):
        make_global_param(doc, name, value)        # bound in build_foundation

    base = get_base_level(doc)
    z0 = base.Elevation

    # roof bearing level; walls top out here and its height above base is driven by SR_EaveHeight
    roof_lvl = Level.Create(doc, z0 + EAVE_HEIGHT)
    try:
        roof_lvl.Name = "Roof Bearing"
    except Exception:
        pass
    doc.Regenerate()
    elev = get_elevation_view(doc)
    if elev is None:
        log("  ! no elevation view in template; Roof Bearing level not bound to %s" % P_HEIGHT)
    else:
        n = elev.ViewDirection
        p = XYZ(-6.0, -6.0, z0)
        p = p - n.Multiply((p - elev.Origin).DotProduct(n))   # project into the view plane
        refs = ReferenceArray()
        refs.Append(base.GetPlaneReference())
        refs.Append(roof_lvl.GetPlaneReference())
        dim = doc.Create.NewDimension(elev, Line.CreateBound(p, p + XYZ(0, 0, EAVE_HEIGHT)), refs)
        ok = label_dimension(dim, gp_h)
        log("Dimension %s (%s to %s, view '%s')%s" % (
            ftin(dim.Value), name_of(base), name_of(roof_lvl), name_of(elev),
            " labeled " + P_HEIGHT if ok else ""))
    log("Level '%s' at %s" % (name_of(roof_lvl), ftin(roof_lvl.Elevation)))

    wtype = get_cmu_wall_type(doc)
    h = wtype.Width / 2.0

    # wall centerlines, clockwise so the exterior side faces out
    pts = [XYZ(h, h, z0), XYZ(h, WIDTH - h, z0), XYZ(LENGTH - h, WIDTH - h, z0), XYZ(LENGTH - h, h, z0)]
    outward = [XYZ(-1, 0, 0), XYZ(0, 1, 0), XYZ(1, 0, 0), XYZ(0, -1, 0)]
    labels = ["West", "North", "East", "South"]
    walls = []
    for i in range(4):
        w = Wall.Create(doc, Line.CreateBound(pts[i], pts[(i + 1) % 4]), wtype.Id, base.Id,
                        EAVE_HEIGHT, 0.0, False, True)
        walls.append(w)
    doc.Regenerate()
    for w, out, lab in zip(walls, outward, labels):
        if w.Orientation.DotProduct(out) < 0:
            w.Flip()
        w.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE).Set(roof_lvl.Id)
        w.get_Parameter(BuiltInParameter.WALL_TOP_OFFSET).Set(0.0)
    doc.Regenerate()
    log("Walls: 4 x '%s', '%s' to '%s'" % (name_of(wtype), name_of(base), name_of(roof_lvl)))

    # dimensions between exterior faces, labeled with the global parameters
    view = get_plan_view(doc, base)
    ext = [HostObjectUtils.GetSideFaces(w, ShellLayerType.Exterior)[0] for w in walls]
    for (a, b), line, gp in (
        ((0, 2), Line.CreateBound(XYZ(0, -3, z0), XYZ(LENGTH, -3, z0)), gp_l),
        ((3, 1), Line.CreateBound(XYZ(-3, 0, z0), XYZ(-3, WIDTH, z0)), gp_w),
    ):
        refs = ReferenceArray()
        refs.Append(ext[a])
        refs.Append(ext[b])
        dim = doc.Create.NewDimension(view, line, refs)
        ok = label_dimension(dim, gp)
        log("Dimension %s (outside faces, view '%s')%s" % (
            ftin(dim.Value), name_of(view), " labeled " + name_of(gp) if ok else ""))
    doc.Regenerate()

    floor, ed = create_roof_slab(doc, get_roof_slab_type(doc), roof_lvl)
    return walls, floor, ed, roof_lvl


def create_roof_slab(doc, ftype, roof_lvl):
    # roof slab overhangs the outside face of walls by OVERHANG, soffit on top of wall
    z, o = roof_lvl.Elevation, OVERHANG
    c = [XYZ(-o, -o, z), XYZ(-o, WIDTH + o, z), XYZ(LENGTH + o, WIDTH + o, z), XYZ(LENGTH + o, -o, z)]
    curves = List[Curve]([Line.CreateBound(c[i], c[(i + 1) % 4]) for i in range(4)])
    loops = List[CurveLoop]()
    loops.Add(CurveLoop.Create(curves))
    floor = Floor.Create(doc, loops, ftype.Id, roof_lvl.Id)
    floor.get_Parameter(BuiltInParameter.FLOOR_HEIGHTABOVELEVEL_PARAM).Set(SLAB_EAVE)
    p_struct = floor.get_Parameter(BuiltInParameter.FLOOR_PARAM_IS_STRUCTURAL)
    if p_struct is not None and not p_struct.IsReadOnly:
        p_struct.Set(1)
    doc.Regenerate()

    z_top = roof_lvl.Elevation + SLAB_EAVE
    ed = add_ridge(doc, floor, z_top, SLAB_RIDGE - SLAB_EAVE)
    log("Roof slab: %s overhang all sides, ridge along y = %s, parallel to %s walls" % (
        ftin(OVERHANG), ftin(WIDTH / 2.0), P_LENGTH))
    return floor, ed


class _KeepGoing(IFailuresPreprocessor):
    def PreprocessFailures(self, fa):
        for f in fa.GetFailureMessages():
            if f.GetSeverity() == FailureSeverity.Warning:
                fa.DeleteWarning(f)
        return FailureProcessingResult.Continue


def bind_roof_overhang(doc, floor, walls):
    """Dimension each slab sketch edge to the outside face of its wall, labeled SR_RoofOverhang.
    Must run outside any open transaction (SketchEditScope)."""
    gp = doc.GetElement(GlobalParametersManager.FindByName(doc, P_OVERHANG))
    faces = {}
    for w in walls:
        faces[(round(w.Orientation.X), round(w.Orientation.Y))] = \
            HostObjectUtils.GetSideFaces(w, ShellLayerType.Exterior)[0]
    o = OVERHANG
    scope = SketchEditScope(doc, "Bind " + P_OVERHANG)
    scope.Start(floor.SketchId)
    t = Transaction(doc, "Overhang dimensions")
    t.Start()
    labeled = 0
    for eid in doc.GetElement(floor.SketchId).GetAllElements():
        ce = doc.GetElement(eid)
        if not isinstance(ce, CurveElement):
            continue
        m = ce.GeometryCurve.Evaluate(0.5, True)
        if abs(m.X + o) < 1e-3:
            key, a, b = (-1, 0), XYZ(-o, WIDTH * 0.25, m.Z), XYZ(0, WIDTH * 0.25, m.Z)
        elif abs(m.X - LENGTH - o) < 1e-3:
            key, a, b = (1, 0), XYZ(LENGTH, WIDTH * 0.25, m.Z), XYZ(LENGTH + o, WIDTH * 0.25, m.Z)
        elif abs(m.Y + o) < 1e-3:
            key, a, b = (0, -1), XYZ(LENGTH * 0.25, -o, m.Z), XYZ(LENGTH * 0.25, 0, m.Z)
        elif abs(m.Y - WIDTH - o) < 1e-3:
            key, a, b = (0, 1), XYZ(LENGTH * 0.25, WIDTH, m.Z), XYZ(LENGTH * 0.25, WIDTH + o, m.Z)
        else:
            continue
        refs = ReferenceArray()
        refs.Append(faces[key])
        refs.Append(ce.GeometryCurve.Reference)
        dim = doc.Create.NewDimension(None, Line.CreateBound(a, b), refs)   # sketch dims take no view
        if label_dimension(dim, gp):
            labeled += 1
    t.Commit()
    scope.Commit(_KeepGoing())
    log("Roof overhang: %d slab edge dimensions labeled %s" % (labeled, P_OVERHANG))


# ---------------------------------------------------------------- foundation: strip family
# Turndown and footing are instances of point-based Structural Foundation families built here
# in memory, because global parameters can only drive instance parameters, and the widths and
# thicknesses of floors and wall foundations are type properties. (A line-based family would be
# simpler, but Revit pins line-based Structural Foundations at internal z = 0.)
#
# Each strip runs along family +X from the insertion point (plane 'Center (Left/Right)') to plane
# 'Strip End' (reference Right) at Strip Length, and hangs below the level: top at -Strip Drop,
# bottom at -(Strip Drop + Strip Depth).
#   centered=False: Strip Width wide, from the placement line to its left (+Y)
#   centered=True:  Strip Width wide, centered on a line Strip Offset left of the placement line,
#                   each end extended by half the width less the offset, so a closed loop placed on
#                   the walls' outside faces meets at square corners.
# Only plain parameters label dimensions; halves come from EQ constraints. Labels driven by formulas
# regenerate fine in the family but fail when the project's constraint solver flexes the instances.

def _family_template(app):
    hits = []
    for dp, _, files in os.walk(app.FamilyTemplatePath):
        for f in files:
            if f.lower() == "structural foundation.rft":
                hits.append(os.path.join(dp, f))
    if not hits:
        raise Exception("Structural Foundation.rft not found under " + app.FamilyTemplatePath)
    hits.sort(key=lambda p: (0 if "Imperial" in p else 1, p))
    return hits[0]


def _fam_plane(fdoc, view, name, p0, p1):
    rp = fdoc.FamilyCreate.NewReferencePlane(p0, p1, XYZ.BasisZ, view)
    rp.Name = name
    return rp


def _fam_dim(fdoc, view, planes, p0, p1, label=None):
    refs = ReferenceArray()
    for rp in planes:
        refs.Append(rp.GetReference())
    d = fdoc.FamilyCreate.NewDimension(view, Line.CreateBound(p0, p1), refs)
    if label is not None:
        d.FamilyLabel = label
    else:
        d.AreSegmentsEqual = True
    return d


def _face_at(ext, axis, value):
    opt = Options()
    opt.ComputeReferences = True
    for g in ext.get_Geometry(opt):
        if isinstance(g, Solid):
            for f in g.Faces:
                if not isinstance(f, PlanarFace):
                    continue
                n, o = f.FaceNormal, f.Origin
                if axis == "x" and abs(abs(n.X) - 1) < 1e-6 and abs(o.X - value) < 1e-4:
                    return f.Reference
                if axis == "y" and abs(abs(n.Y) - 1) < 1e-6 and abs(o.Y - value) < 1e-4:
                    return f.Reference
    raise Exception("no extrusion face at %s = %s" % (axis, value))


class _Overwrite(IFamilyLoadOptions):
    def OnFamilyFound(self, inUse, overwrite):
        overwrite.Value = True
        return True

    def OnSharedFamilyFound(self, shared, inUse, source, overwrite):
        overwrite.Value = True
        return True


def build_strip_family(doc, app, name, centered, width, depth, drop=0.0, offset=0.0):
    """Create the strip family in memory and load it into doc. Call outside any transaction on doc.
    The loaded family keeps the unsaved family document's name until renamed in the project."""
    length = 10.0
    fdoc = app.NewFamilyDocument(_family_template(app))
    t = Transaction(fdoc, "Build " + name)
    try:
        t.Start()
        fm = fdoc.FamilyManager
        if fm.CurrentType is None:
            fm.NewType(name)
        p = {}
        for n in ("Strip Length", "Strip Width", "Strip Depth", "Strip Drop", "Strip Z Top", "Strip Z Bottom"):
            p[n] = fm.AddParameter(n, GroupTypeId.Geometry, SpecTypeId.Length, True)
        mat = fm.AddParameter("Strip Material", GroupTypeId.Materials, SpecTypeId.Reference.Material, False)
        fm.Set(p["Strip Length"], length)
        fm.Set(p["Strip Width"], width)
        fm.Set(p["Strip Depth"], depth)
        fm.Set(p["Strip Drop"], drop)
        fm.SetFormula(p["Strip Z Top"], "-Strip Drop")
        fm.SetFormula(p["Strip Z Bottom"], "-(Strip Drop + Strip Depth)")

        view = next(v for v in FilteredElementCollector(fdoc).OfClass(ViewPlan)
                    if not v.IsTemplate and v.ViewType == ViewType.FloorPlan)
        rps = dict((rp.Name, rp) for rp in FilteredElementCollector(fdoc).OfClass(ReferencePlane))
        start, center = rps["Center (Left/Right)"], rps["Center (Front/Back)"]
        hz = lambda n, y: _fam_plane(fdoc, view, n, XYZ(-5, y, 0), XYZ(length + 5, y, 0))
        vt = lambda n, x: _fam_plane(fdoc, view, n, XYZ(x, -5, 0), XYZ(x, 5, 0))
        end = vt("Strip End", length)
        end.get_Parameter(BuiltInParameter.ELEM_REFERENCE_NAME).Set(int(FamilyInstanceReferenceType.Right))
        fdoc.Regenerate()
        _fam_dim(fdoc, view, (start, end), XYZ(0, -4, 0), XYZ(length, -4, 0), p["Strip Length"])

        h = width / 2.0
        if centered:
            p["Strip Offset"] = fm.AddParameter("Strip Offset", GroupTypeId.Geometry, SpecTypeId.Length, True)
            fm.Set(p["Strip Offset"], offset)
            e = h - offset
            y0, y1, x0, x1 = offset - h, offset + h, -e, length + e
            mid, front, back = hz("Strip Centerline", offset), hz("Strip Front", y0), hz("Strip Back", y1)
            # at each end: a cross centerline Strip Offset in from the line end; the strip ends half a width past it
            c0, f0, endl = vt("Strip Cross Start", offset), vt("Strip Cross Start Far", offset + h), vt("Strip Extension Start", x0)
            c1, f1, endr = (vt("Strip Cross End", length - offset), vt("Strip Cross End Far", length - offset - h),
                            vt("Strip Extension End", x1))
            fdoc.Regenerate()
            _fam_dim(fdoc, view, (center, mid), XYZ(0.5, 0, 0), XYZ(0.5, offset, 0), p["Strip Offset"])
            _fam_dim(fdoc, view, (front, back), XYZ(2, y0, 0), XYZ(2, y1, 0), p["Strip Width"])
            _fam_dim(fdoc, view, (front, mid, back), XYZ(1.5, y0, 0), XYZ(1.5, y1, 0))
            _fam_dim(fdoc, view, (start, c0), XYZ(0, -2, 0), XYZ(offset, -2, 0), p["Strip Offset"])
            _fam_dim(fdoc, view, (endl, f0), XYZ(x0, -3, 0), XYZ(offset + h, -3, 0), p["Strip Width"])
            _fam_dim(fdoc, view, (endl, c0, f0), XYZ(x0, -2.5, 0), XYZ(offset + h, -2.5, 0))
            _fam_dim(fdoc, view, (c1, end), XYZ(length - offset, -2, 0), XYZ(length, -2, 0), p["Strip Offset"])
            _fam_dim(fdoc, view, (f1, endr), XYZ(length - offset - h, -3, 0), XYZ(x1, -3, 0), p["Strip Width"])
            _fam_dim(fdoc, view, (f1, c1, endr), XYZ(length - offset - h, -2.5, 0), XYZ(x1, -2.5, 0))
            yplanes, xplanes = ((y0, front), (y1, back)), ((x0, endl), (x1, endr))
        else:
            y0, y1, x0, x1 = 0.0, width, 0.0, length
            inside = hz("Strip Inside", y1)
            fdoc.Regenerate()
            _fam_dim(fdoc, view, (center, inside), XYZ(1, 0, 0), XYZ(1, y1, 0), p["Strip Width"])
            yplanes, xplanes = ((y0, center), (y1, inside)), ((x0, start), (x1, end))
        fdoc.Regenerate()

        c = [XYZ(x0, y0, 0), XYZ(x1, y0, 0), XYZ(x1, y1, 0), XYZ(x0, y1, 0)]
        loop = CurveArray()
        for i in range(4):
            loop.Append(Line.CreateBound(c[i], c[(i + 1) % 4]))
        prof = CurveArrArray()
        prof.Append(loop)
        sp = SketchPlane.Create(fdoc, Plane.CreateByNormalAndOrigin(XYZ.BasisZ, XYZ.Zero))
        ext = fdoc.FamilyCreate.NewExtrusion(True, prof, sp, -depth)
        fdoc.Regenerate()
        fm.AssociateElementParameterToFamilyParameter(ext.get_Parameter(BuiltInParameter.EXTRUSION_START_PARAM), p["Strip Z Top"])
        fm.AssociateElementParameterToFamilyParameter(ext.get_Parameter(BuiltInParameter.EXTRUSION_END_PARAM), p["Strip Z Bottom"])
        fm.AssociateElementParameterToFamilyParameter(ext.get_Parameter(BuiltInParameter.MATERIAL_ID_PARAM), mat)
        fdoc.Regenerate()
        for y, rp in yplanes:
            fdoc.FamilyCreate.NewAlignment(view, rp.GetReference(), _face_at(ext, "y", y))
        for x, rp in xplanes:
            fdoc.FamilyCreate.NewAlignment(view, rp.GetReference(), _face_at(ext, "x", x))
        fm.RenameCurrentType(name)
        t.Commit()
        loaded = fdoc.LoadFamily(doc, _Overwrite())
    except Exception:
        if t.GetStatus() == TransactionStatus.Started:
            t.RollBack()
        raise
    finally:
        fdoc.Close(False)
    return loaded


# ---------------------------------------------------------------- foundation: model
def get_sog_type(doc):
    """A 6" concrete slab type: the template's foundation slab, else any 6" slab, else a new one."""
    ftypes = list(FilteredElementCollector(doc).OfClass(FloorType))
    six = [f for f in ftypes if f.GetCompoundStructure() is not None
           and abs(f.GetCompoundStructure().GetWidth() - SOG) < 1e-6 and "DECK" not in name_of(f).upper()]
    for pick in (lambda f: name_of(f) == '6" Foundation Slab', lambda f: f.IsFoundationSlab, lambda f: True):
        hit = next((f for f in six if pick(f)), None)
        if hit is not None:
            log("Slab on grade type: using '%s'" % name_of(hit))
            return hit
    base = next(f for f in ftypes if "CONCRETE" in name_of(f).upper())
    new = base.Duplicate('Concrete Slab on Grade 6"')
    cs = base.GetCompoundStructure()
    layers = List[CompoundStructureLayer]()
    layers.Add(CompoundStructureLayer(SOG, MaterialFunctionAssignment.Structure,
                                      find_material(doc, ["Cast-in-Place", "Concrete,"])))
    cs.SetLayers(layers)
    cs.SetNumberOfShellLayers(ShellLayerType.Exterior, 0)
    cs.SetNumberOfShellLayers(ShellLayerType.Interior, 0)
    cs.StructuralMaterialIndex = 0
    new.SetCompoundStructure(cs)
    log("Slab on grade type: created '%s' from '%s'" % (name_of(new), name_of(base)))
    return new


def load_strip_families(doc, app, walls):
    """Outside any transaction. The footing is offset half a wall width in from the outside face."""
    h = walls[0].Width / 2.0
    return {FAM_TD: build_strip_family(doc, app, FAM_TD, False, TD_WIDTH, TD_DEPTH),
            FAM_FTG: build_strip_family(doc, app, FAM_FTG, True, FTG_WIDTH, FTG_THICK, TD_DEPTH, h)}


def _wall_faces(walls):
    faces = {}
    for w in walls:
        faces[(int(round(w.Orientation.X)), int(round(w.Orientation.Y)))] = \
            HostObjectUtils.GetSideFaces(w, ShellLayerType.Exterior)[0]
    return faces


def build_foundation(doc, fams, walls):
    """Slab on grade under the walls, perimeter turndown, continuous footing. Inside a transaction."""
    base = doc.GetElement(walls[0].LevelId)
    z = base.Elevation
    gp = lambda n: GlobalParametersManager.FindByName(doc, n)
    mat = find_material(doc, ["Cast-in-Place", "Concrete,"])
    syms = {}
    for name, fam in fams.items():
        fam.Name = name
        sym = doc.GetElement(list(fam.GetFamilySymbolIds())[0])
        sym.Name = name
        sym.LookupParameter("Strip Material").Set(mat)
        sm = sym.get_Parameter(BuiltInParameter.STRUCTURAL_MATERIAL_PARAM)
        if sm is not None and not sm.IsReadOnly:
            sm.Set(mat)
        if not sym.IsActive:
            sym.Activate()
        syms[name] = sym
    doc.Regenerate()

    # slab: walls' outside faces, top at the base level (the walls stand on it)
    pts = [XYZ(0, 0, z), XYZ(LENGTH, 0, z), XYZ(LENGTH, WIDTH, z), XYZ(0, WIDTH, z)]
    loops = List[CurveLoop]()
    loops.Add(CurveLoop.Create(List[Curve]([Line.CreateBound(pts[i], pts[(i + 1) % 4]) for i in range(4)])))
    stype = get_sog_type(doc)
    slab = Floor.Create(doc, loops, stype.Id, base.Id)
    slab.get_Parameter(BuiltInParameter.FLOOR_HEIGHTABOVELEVEL_PARAM).Set(0.0)
    p_struct = slab.get_Parameter(BuiltInParameter.FLOOR_PARAM_IS_STRUCTURAL)
    if p_struct is not None and not p_struct.IsReadOnly:
        p_struct.Set(1)

    # strips along the walls' outside faces, counter-clockwise so the room is on each strip's left
    sides = [(0, -1), (1, 0), (0, 1), (-1, 0)]          # S, E, N, W outward normals
    strips = {FAM_TD: [], FAM_FTG: []}
    for name, sym in syms.items():
        for i in range(4):
            a, b = pts[i], pts[(i + 1) % 4]
            # the point's z is added to the level elevation, so place at z = 0 relative to the level
            inst = doc.Create.NewFamilyInstance(XYZ(a.X, a.Y, 0), sym, base, StructuralType.Footing)
            d = b - a
            ElementTransformUtils.RotateElement(doc, inst.Id, Line.CreateUnbound(a, XYZ.BasisZ), math.atan2(d.Y, d.X))
            inst.LookupParameter("Strip Length").Set(d.GetLength())
            strips[name].append(inst)
    doc.Regenerate()

    bind = {FAM_TD: (("Strip Width", P_TD_WIDTH), ("Strip Depth", P_TD_DEPTH)),
            FAM_FTG: (("Strip Width", P_FTG_WIDTH), ("Strip Depth", P_FTG_THICK), ("Strip Drop", P_TD_DEPTH))}
    for name, pairs in bind.items():
        for inst in strips[name]:
            for pname, gname in pairs:
                inst.LookupParameter(pname).AssociateWithGlobalParameter(gp(gname))
    doc.Regenerate()

    # keep everything on the walls: align each strip's line to its wall and its start to the wall before it.
    # Turndown ends are aligned to the wall after it; footing lengths follow SR_Length / SR_Width instead,
    # since aligning those ends lets the solver flex Strip Offset off center.
    view = get_plan_view(doc, base)
    faces = _wall_faces(walls)
    RT = FamilyInstanceReferenceType
    for name in (FAM_TD, FAM_FTG):
        for i, inst in enumerate(strips[name]):
            locks = [(RT.CenterFrontBack, sides[i]), (RT.CenterLeftRight, sides[(i - 1) % 4])]
            if name == FAM_TD:
                locks.append((RT.Right, sides[(i + 1) % 4]))
            else:
                inst.LookupParameter("Strip Length").AssociateWithGlobalParameter(gp(P_LENGTH if i % 2 == 0 else P_WIDTH))
            for rtype, side in locks:
                doc.Create.NewAlignment(view, faces[side], list(inst.GetReferences(rtype))[0])

    for td in strips[FAM_TD]:
        JoinGeometryUtils.JoinGeometry(doc, slab, td)
    for name in (FAM_TD, FAM_FTG):
        for i in range(4):
            JoinGeometryUtils.JoinGeometry(doc, strips[name][i], strips[name][(i + 1) % 4])
    log("Foundation: '%s' slab, 4 x '%s', 4 x '%s'" % (name_of(stype), FAM_TD, FAM_FTG))
    return slab, strips


def bind_slab_edges(doc, slab, walls):
    """Align each slab-on-grade sketch edge to the outside face of its wall. Outside any transaction."""
    faces = _wall_faces(walls)
    view = get_plan_view(doc, doc.GetElement(walls[0].LevelId))
    scope = SketchEditScope(doc, "Bind slab on grade edges")
    scope.Start(slab.SketchId)
    t = Transaction(doc, "Slab edge alignments")
    t.Start()
    n = 0
    for eid in doc.GetElement(slab.SketchId).GetAllElements():
        ce = doc.GetElement(eid)
        if not isinstance(ce, CurveElement):
            continue
        m = ce.GeometryCurve.Evaluate(0.5, True)
        key = ((-1, 0) if abs(m.X) < 1e-3 else (1, 0) if abs(m.X - LENGTH) < 1e-3 else
               (0, -1) if abs(m.Y) < 1e-3 else (0, 1) if abs(m.Y - WIDTH) < 1e-3 else None)
        if key is not None:
            doc.Create.NewAlignment(view, faces[key], ce.GeometryCurve.Reference)
            n += 1
    t.Commit()
    scope.Commit(_KeepGoing())
    log("Slab on grade: %d edges aligned to the walls' outside faces" % n)


def verify_foundation(slab, strips):
    def extents(els):
        bbs = [e.get_BoundingBox(None) for e in els]
        return [min(b.Min.X for b in bbs), max(b.Max.X for b in bbs), min(b.Min.Y for b in bbs),
                max(b.Max.Y for b in bbs), min(b.Min.Z for b in bbs), max(b.Max.Z for b in bbs)]
    for label, els in (("Slab on grade", [slab]), ("Turndown", strips[FAM_TD]), ("Footing", strips[FAM_FTG])):
        log("%s: x %s..%s, y %s..%s, z %s..%s" % tuple([label] + [ftin(v) for v in extents(els)]))


def verify(walls, floor, ed, roof_lvl):
    log("---- check ----")
    xs, ys, ztops = [], [], []
    for w in walls:
        bb = w.get_BoundingBox(None)
        xs += [bb.Min.X, bb.Max.X]
        ys += [bb.Min.Y, bb.Max.Y]
        ztops.append(bb.Max.Z)
    log("Outside walls: %s x %s (target %s x %s)" % (
        ftin(max(xs) - min(xs)), ftin(max(ys) - min(ys)), ftin(LENGTH), ftin(WIDTH)))
    log("Top of walls: %s (target %s)" % (ftin(max(ztops)), ftin(EAVE_HEIGHT)))
    bb = floor.get_BoundingBox(None)
    log("Slab soffit %s, top at eave %s, top at ridge %s" % (
        ftin(bb.Min.Z), ftin(roof_lvl.Elevation + SLAB_EAVE), ftin(bb.Max.Z)))
    log("Slab thickness: eave %s, ridge %s (target 8\" / 12\")" % (
        ftin(roof_lvl.Elevation + SLAB_EAVE - bb.Min.Z), ftin(bb.Max.Z - bb.Min.Z)))
    for v in ed.SlabShapeVertices:
        log("  vertex (%s, %s) z = %s" % (ftin(v.Position.X), ftin(v.Position.Y), ftin(v.Position.Z)))


def main():
    uiapp = get_uiapp()
    app = uiapp.Application
    if not os.path.exists(TEMPLATE):
        raise Exception("Template not found: " + TEMPLATE)

    out = OUTPUT
    if os.path.exists(out):
        out = OUTPUT.replace(".rvt", datetime.datetime.now().strftime(" %Y%m%d-%H%M%S.rvt"))

    doc = app.NewProjectDocument(TEMPLATE)
    t = Transaction(doc, "Create Safe Room")
    t.Start()
    try:
        result = build(doc)
        t.Commit()
    except Exception:
        t.RollBack()
        doc.Close(False)
        raise
    walls, floor = result[0], result[1]
    bind_roof_overhang(doc, floor, walls)
    fams = load_strip_families(doc, app, walls)
    t = Transaction(doc, "Safe Room foundation")
    t.Start()
    try:
        slab, strips = build_foundation(doc, fams, walls)
        t.Commit()
    except Exception:
        t.RollBack()
        doc.Close(False)
        raise
    bind_slab_edges(doc, slab, walls)
    verify(*result)
    verify_foundation(slab, strips)

    opts = SaveAsOptions()
    doc.SaveAs(out, opts)
    doc.Close(False)
    log("Saved: " + out)

    if not IN_DYNAMO:
        uiapp.OpenAndActivateDocument(out)
    else:
        log("Open the saved file to view the model.")
    return report


try:
    OUT = main()
except Exception as ex:
    import traceback
    log("FAILED: %s" % ex)
    log(traceback.format_exc())
    OUT = report
