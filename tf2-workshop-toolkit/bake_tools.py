"""
Workshop Toolkit – Bake Tools Module
Tangent Normal baking (multi-mesh high→low) and per-selection Bevel Normal
stamping onto a non-destructive copy of the normal map.

Bake-set matching
-----------------
Objects are grouped into "bake sets" by stripping the _low / _high suffix
(and any trailing Blender duplicate counter like .001) from their name.

  cube_low          → base "cube",  role LOW
  cube_high         → base "cube",  role HIGH
  cube_high.001     → base "cube",  role HIGH  (floater)
  cone_low          → base "cone",  role LOW
  cone_high         → base "cone",  role HIGH

Each LOW bakes ONLY against its matching HIGHs — no cross-set projection bleed.

Auto-naming
-----------
  Tangent bake  → named from the active object's slot-0 material: {mat}_normal
  Bevel stamps  → accumulated in {mat}_normal_bevel_layer (packed, float)
  Bevel result  → {mat}_normal_bevels = {mat}_normal + layer, rebuilt on
                  every stamp and after every re-bake of {mat}_normal
"""

import bpy
import os
from contextlib import contextmanager
import re
from bpy.props import (
    BoolProperty, EnumProperty, FloatProperty,
    IntProperty, StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup


# ============================================================ #
#                       CONSTANTS / ENUMS                      #
# ============================================================ #

SIZE_ITEMS = [
    ("512",    "512",    ""),
    ("1024",   "1024",   ""),
    ("2048",   "2048",   ""),
    ("4096",   "4096",   ""),
    ("CUSTOM", "Custom", "Enter a custom resolution"),
]
AA_ITEMS = [
    ("NONE", "None", "Bake at target resolution"),
    ("2X",   "2x",   "Bake at 2x then downscale"),
    ("4X",   "4x",   "Bake at 4x then downscale"),
]
DEPTH_ITEMS = [
    ("8",  "8-bit",  ""),
    ("16", "16-bit", ""),
    ("32", "32-bit", ""),
]

BAKE_NODE_LABEL = "_wstk_bake_target"
_DUPE_RE = re.compile(r"\.\d+$")


# ============================================================ #
#                     BAKE-SET GROUPING                        #
# ============================================================ #

def _base_name(obj_name):
    name = _DUPE_RE.sub("", obj_name)
    name = re.sub(r"[_\-](low|high)$", "", name, flags=re.IGNORECASE)
    return name

def _is_high(obj):
    return bool(re.search(r"[_\-]high$", _DUPE_RE.sub("", obj.name), re.IGNORECASE))

def _is_low(obj):
    return bool(re.search(r"[_\-]low$",  _DUPE_RE.sub("", obj.name), re.IGNORECASE))

def _build_bake_sets(objects):
    from collections import defaultdict
    lows, highs, ungrouped = defaultdict(list), defaultdict(list), []
    for obj in objects:
        if   _is_low(obj):  lows [_base_name(obj.name)].append(obj)
        elif _is_high(obj): highs[_base_name(obj.name)].append(obj)
        else:               ungrouped.append(obj)
    sets, orphan_bases = [], []
    for base, low_list in lows.items():
        for low in low_list:
            sets.append({"low": low, "highs": highs.get(base, [])})
    for base in highs:
        if base not in lows:
            orphan_bases.append(base)
    for obj in ungrouped:
        sets.append({"low": obj, "highs": []})
    return sets, orphan_bases


# ============================================================ #
#                    AUTO-NAME HELPERS                         #
# ============================================================ #

def _tangent_name_from_context(context):
    """
    Return the auto-generated tangent bake name from the active object's
    first material.  Falls back to 'normal_bake' if nothing is active.
    """
    obj = context.active_object
    if obj and obj.type == "MESH" and obj.data.materials:
        mat = obj.data.materials[0]
        if mat:
            return f"{mat.name}_normal"
    return "normal_bake"

# ============================================================ #
#                       HELPER FUNCTIONS                       #
# ============================================================ #

def _ensure_image(name, width, height, is_hdr=False):
    img = bpy.data.images.get(name)
    if img:
        # An image whose source file was deleted on disk ends up with
        # source == 'FILE' and has_data == False (Blender never loaded it).
        # Trying to bake into it with use_clear=True raises:
        #   RuntimeError: Error: Uninitialized image "..." from object "..."
        # Detect this state and recreate the datablock from scratch.
        file_missing = (
            img.source == "FILE"
            and bool(img.filepath)
            and not img.has_data
        )
        wrong_size = (img.size[0] != width or img.size[1] != height)
        if file_missing or wrong_size or img.is_float != is_hdr:
            # Hand existing users (material nodes, editors) to the replacement.
            new = bpy.data.images.new(
                name, width=width, height=height,
                alpha=False, float_buffer=is_hdr,
            )
            img.user_remap(new)
            bpy.data.images.remove(img)
            new.name = name
            img = new
    else:
        img = bpy.data.images.new(
            name, width=width, height=height,
            alpha=False, float_buffer=is_hdr,
        )
    img.colorspace_settings.name = "Non-Color"
    return img

def _inject_bake_node(mat, image):
    if not mat.use_nodes:
        mat.use_nodes = True
    nodes = mat.node_tree.nodes
    for n in nodes:
        n.select = False
    node = next(
        (n for n in nodes if n.type == "TEX_IMAGE" and n.label == BAKE_NODE_LABEL),
        None,
    )
    if node is None:
        node = nodes.new("ShaderNodeTexImage")
        node.label    = BAKE_NODE_LABEL
        node.location = (-300, -600)
    node.image   = image
    node.select  = True
    nodes.active = node
    return node

def _remove_bake_nodes(mat):
    if mat and mat.use_nodes:
        for n in list(mat.node_tree.nodes):
            if n.type == "TEX_IMAGE" and n.label == BAKE_NODE_LABEL:
                mat.node_tree.nodes.remove(n)

def _prepare_obj_for_bake(obj, image):
    if not obj.data.uv_layers:
        obj.data.uv_layers.new(name="UVMap")
    records = []
    if not obj.data.materials:
        tmp = bpy.data.materials.new(name=f"_bake_tmp_{obj.name}")
        tmp.use_nodes = True
        obj.data.materials.append(tmp)
        _inject_bake_node(tmp, image)
        records.append((tmp, True))
    else:
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None:
                mat = bpy.data.materials.new(name=f"_bake_tmp_slot_{obj.name}")
                mat.use_nodes = True
                slot.material = mat
                _inject_bake_node(mat, image)
                records.append((mat, True))
            else:
                _inject_bake_node(mat, image)
                records.append((mat, False))
    return records

def _cleanup_obj(obj, records):
    slot_mats = {s.material for s in obj.material_slots}
    for mat, was_tmp in records:
        if was_tmp and mat in slot_mats:
            for slot in obj.material_slots:
                if slot.material == mat:
                    slot.material = None
            bpy.data.materials.remove(mat, do_unlink=True)
        else:
            _remove_bake_nodes(mat)

def _resolve_size(props):
    if props.bake_size == "CUSTOM":
        return props.bake_size_custom, props.bake_size_custom
    s = int(props.bake_size)
    return s, s

def _aa_multiplier(props):
    return {"NONE": 1, "2X": 2, "4X": 4}[props.bake_aa]

def _scale_down(image, w, h):
    if image.size[0] != w or image.size[1] != h:
        image.scale(w, h)

def _flip_green(image):
    import numpy as np
    px = np.empty(len(image.pixels), dtype=np.float32)
    image.pixels.foreach_get(px)
    px[1::4] = 1.0 - px[1::4]
    image.pixels.foreach_set(px)

def _save_image(image, name):
    if not bpy.data.is_saved:
        return
    bakes_dir = os.path.join(os.path.dirname(bpy.data.filepath), "bakes")
    os.makedirs(bakes_dir, exist_ok=True)
    image.filepath_raw = os.path.join(bakes_dir, f"{name}.tga")
    image.file_format  = "TARGA"
    image.save()



# ============================================================ #
#                         PROPERTIES                           #
# ============================================================ #

class BAKE_Props(PropertyGroup):

    # Shared
    bake_size: EnumProperty(name="Resolution", items=SIZE_ITEMS, default="2048")
    bake_size_custom: IntProperty(
        name="Custom Size", default=2048, min=64, max=16384,
        description="Custom bake resolution (power-of-two recommended)",
    )
    bake_depth: EnumProperty(name="Bit Depth", items=DEPTH_ITEMS, default="8")
    bake_padding: IntProperty(name="Padding", default=8, min=0, max=256,
                              description="UV island margin in pixels")
    bake_aa: EnumProperty(name="Anti-Aliasing", items=AA_ITEMS, default="NONE",
                          description="Supersample then downscale for smoother edges")
    swizzle_y: EnumProperty(
        name="Y Channel",
        items=[
            ("PLUS",  "Y+ OpenGL",  "Standard Blender/OpenGL convention"),
            ("MINUS", "Y- DirectX", "Unreal/DirectX – flips green channel"),
        ],
        default="MINUS",
    )

    # Tangent Normal — output_name is auto-set at bake time; stored so the
    # composite section and save buttons can reference it without needing context
    cage_extrusion: FloatProperty(name="Cage Extrusion",
                                  default=0.5, min=0.0, max=10.0, step=1, precision=4)
    ray_distance: FloatProperty(name="Max Ray Distance",
                                default=0.0, min=0.0, max=10.0, step=1, precision=4)
    output_name: StringProperty(name="Output Name", default="")
    save_external: BoolProperty(name="Save to Disk", default=True,
                                description="Save TGA to /bakes/ next to .blend")

    # Bevel Normal — baked per selection in Edit Mode, stamped onto
    # {base}_bevels via a non-destructive {base}_bevel_layer
    bevel_samples: IntProperty(name="Bevel Samples", default=16, min=2, max=32,
                               description="Rays used by the Bevel shader")
    bevel_radius: FloatProperty(name="Bevel Radius",
                                default=0.1, min=0.0, max=1.0, step=1, precision=4)
    bevel_cage_extrusion: FloatProperty(
        name="Bevel Cage Extrusion", default=0.02, min=0.0, max=10.0,
        step=1, precision=4,
        description="Cage extrusion for bevel bakes only. Keep it small; "
                    "the main bake's cage is not used here",
    )
    bevel_ray_distance: FloatProperty(
        name="Bevel Max Ray Distance", default=0.0, min=0.0, max=10.0,
        step=1, precision=4,
        description="Max ray distance for bevel bakes only (0 = automatic)",
    )
    bevel_cover: FloatProperty(
        name="Cover", default=1.5, min=1.0, soft_max=5.0, max=50.0, step=10, precision=1,
        description="How far from the edge the bevel fully hides the main normal "
                    "map, as a multiple of Bevel Radius. Raise it if details of "
                    "the main map crowd the bevel",
    )
    bevel_blend: FloatProperty(
        name="Blend", default=10.0, min=0.0, soft_max=20.0, max=100.0, step=10, precision=1,
        description="How far past the bevel its shading eases into the main "
                    "normal map, as a multiple of Bevel Radius. Only matters "
                    "where the main map doesn't already shade the edge as hard",
    )
    bevel_auto_save: BoolProperty(
        name="Auto-save _bevels", default=False,
        description="Write {material}_normal_bevels.tga to /bakes/ after every stamp",
    )



@contextmanager
def object_mode(context):
    """Bake in Object Mode, then return to the mode the user was in."""
    active = context.view_layer.objects.active
    mode = active.mode if active else "OBJECT"
    if mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    try:
        yield
    finally:
        if mode != "OBJECT" and context.view_layer.objects.active == active:
            bpy.ops.object.mode_set(mode=mode)


@contextmanager
def _without_own_normal_map(bake_sets, img_name):
    """
    Unplug the map being baked (and its _bevels version) from the materials
    involved. Otherwise whatever is previewed gets baked into the new map.
    """
    from .reproject import upstream_image

    own = {img_name, _bevel_names(img_name)[1], img_name + LIVE_SUFFIX}
    materials = {slot.material for bset in bake_sets
                 for obj in (bset["low"], *bset["highs"])
                 for slot in obj.material_slots if slot.material}
    unplugged = []
    for mat in materials:
        if not mat.use_nodes:
            continue
        tree = mat.node_tree
        for node in tree.nodes:
            if node.type != "NORMAL_MAP":
                continue
            tex = upstream_image(node.inputs["Color"])
            if tex is None or tex.image.name not in own:
                continue
            for link in list(node.outputs["Normal"].links):
                unplugged.append((tree, link.from_socket, link.to_socket))
                tree.links.remove(link)
    try:
        yield
    finally:
        for tree, from_socket, to_socket in unplugged:
            tree.links.new(from_socket, to_socket)


def _run_bake_sets(operator, context, bake_sets, img_name, props):
    """
    Core bake execution shared by BAKE_OT_TangentNormal and TF2_OT_BakeAssetNormal.
    bake_sets: list of {"low": obj, "highs": [obj, ...]}
    img_name:  name for the output image datablock
    props:     context.scene.bake_props
    Returns {"FINISHED"} or {"CANCELLED"}.
    """
    import numpy as np  # needed for _flip_green

    scene  = context.scene
    cycles = scene.cycles

    target_w, target_h = _resolve_size(props)
    aa_mult = _aa_multiplier(props)
    bake_w  = target_w * aa_mult
    bake_h  = target_h * aa_mult
    is_hdr  = props.bake_depth == "32"

    bake_img = _ensure_image(img_name, bake_w, bake_h, is_hdr=is_hdr)

    prev_engine  = scene.render.engine
    prev_device  = cycles.device
    prev_samples = cycles.samples
    prev_sel     = list(context.selected_objects)
    prev_active  = context.view_layer.objects.active

    all_records = {}
    try:
        scene.render.engine = "CYCLES"
        cycles.device        = "GPU"
        cycles.samples       = 1

        first_set = True

        for bset in bake_sets:
            low   = bset["low"]
            highs = bset["highs"]

            records = _prepare_obj_for_bake(low, bake_img)
            all_records[low] = records

            bpy.ops.object.select_all(action="DESELECT")

            if highs:
                for h in highs:
                    h.select_set(True)
                low.select_set(True)
                context.view_layer.objects.active = low

                bpy.ops.object.bake(
                    type                   = "NORMAL",
                    normal_space           = "TANGENT",
                    use_selected_to_active = True,
                    cage_extrusion         = props.cage_extrusion,
                    max_ray_distance       = props.ray_distance,
                    margin                 = props.bake_padding,
                    use_clear              = first_set,
                )
            else:
                low.select_set(True)
                context.view_layer.objects.active = low
                _prepare_obj_for_bake(low, bake_img)

                bpy.ops.object.bake(
                    type         = "NORMAL",
                    normal_space = "TANGENT",
                    margin       = props.bake_padding,
                    use_clear    = first_set,
                )

            first_set = False

        if props.swizzle_y == "MINUS":
            _flip_green(bake_img)
        if aa_mult > 1:
            _scale_down(bake_img, target_w, target_h)
        if props.save_external:
            _save_image(bake_img, img_name)
        # Keep {img}_bevels in sync with a fresh main bake
        bevels_img = _rebuild_bevels(bake_img)
        if bevels_img is not None and props.save_external:
            _save_image(bevels_img, bevels_img.name)
        from . import live_bevel
        live_bevel.main_map_baked(bake_img)
    finally:
        for obj, records in all_records.items():
            _cleanup_obj(obj, records)

        scene.render.engine = prev_engine
        cycles.device        = prev_device
        cycles.samples       = prev_samples
        bpy.ops.object.select_all(action="DESELECT")
        for o in prev_sel:
            try: o.select_set(True)
            except Exception: pass
        context.view_layer.objects.active = prev_active

    operator.report({"INFO"},
                    f"Baked {len(bake_sets)} set(s) → '{img_name}' "
                    f"({target_w}x{target_h})")
    return {"FINISHED"}


# ============================================================ #
#                          OPERATORS                           #
# ============================================================ #

class BAKE_OT_TangentNormal(Operator):
    """Bake tangent-space normal from selection. Pairs _low with matching _high objects; output named {mat}_normal."""
    bl_idname  = "bake.tangent_normal"
    bl_label   = "Bake Tangent Normal"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return (context.selected_objects
                and any(o.type == "MESH" for o in context.selected_objects))

    def execute(self, context):
        props = context.scene.bake_props

        all_meshes = [o for o in context.selected_objects if o.type == "MESH"]
        bake_sets, orphans = _build_bake_sets(all_meshes)

        if not bake_sets:
            self.report({"ERROR"}, "No valid bake sets found in selection.")
            return {"CANCELLED"}
        if orphans:
            self.report({"WARNING"},
                        f"HIGHs with no matching LOW (skipped): {', '.join(orphans)}")

        img_name = _tangent_name_from_context(context)
        props.output_name = img_name

        with object_mode(context):
            with _without_own_normal_map(bake_sets, img_name):
                return _run_bake_sets(self, context, bake_sets, img_name, props)


# ------------------------------------------------------------------ #
#  Bevel layer                                                       #
#                                                                    #
#  "Bake Selected Bevels" (Edit Mode) bakes a temporary copy of the  #
#  low mesh, with the chosen edges sharp, onto the low itself twice: #
#  with the Bevel shader and without it (the reference).             #
#                                                                    #
#  {base}_bevel_layer  RGB = beveled normal, A = blend to main map   #
#  {base}_bevel_ref    RGB = unbeveled normal, A = stamp priority    #
#                                                                    #
#  {base}_bevels = the bevel near the edge (Cover), easing into the #
#  main map turned by the difference in shading between the two.     #
#  {base}_normal itself is never modified.                           #
# ------------------------------------------------------------------ #

BEVEL_LAYER_SUFFIX  = "_bevel_layer"
BEVEL_REF_SUFFIX    = "_bevel_ref"
BEVEL_RESULT_SUFFIX = "_bevels"
LIVE_SUFFIX         = "_live"      # written by live_bevel.py
_BEVEL_MIN_CHANGE   = 0.02  # normal change that counts as real bevel detail

# One step of undo per layer image, kept in memory: {session_uid: (layer, ref) pixels}.
# Names repeat between .blend files; session_uid does not.
_bevel_undo = {}


def _bevel_names(base_name):
    return base_name + BEVEL_LAYER_SUFFIX, base_name + BEVEL_RESULT_SUFFIX


def _read_pixels(img):
    import numpy as np
    if img.source == "FILE" and img.filepath and not img.has_data:
        img.reload()
    w, h = img.size
    px = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    return px.reshape((h, w, 4))


def _write_pixels(img, px):
    img.pixels.foreach_set(px.reshape(-1))
    img.update()


def _persist_layer(layer):
    """Pack the layer into the .blend so it survives a reload."""
    try:
        layer.file_format = "OPEN_EXR"
        layer.pack()
    except Exception:
        pass


def _bevel_ref_name(base_name):
    return base_name + BEVEL_REF_SUFFIX


def _get_bevel_image(base_img, name, create=False):
    """Fetch a bevel data image at the main map's resolution."""
    import numpy as np
    bw, bh = base_img.size
    img = bpy.data.images.get(name)
    if img is not None and (img.size[0], img.size[1]) != (bw, bh):
        # Main bake changed resolution: carry the stamps over.
        if img.source == "FILE" and not img.has_data:
            img.reload()
        img.scale(bw, bh)
    if img is None and create:
        img = bpy.data.images.new(name, width=bw, height=bh,
                                  alpha=True, float_buffer=True)
        img.colorspace_settings.name = "Non-Color"
        # RGB and A are separate data; never multiply them together.
        img.alpha_mode = "CHANNEL_PACKED"
        _write_pixels(img, np.zeros((bh, bw, 4), dtype=np.float32))
        img.use_fake_user = True
    return img


def _unit(v):
    import numpy as np
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-6)


def _turn(v, a, b):
    """Apply to v the smallest rotation that takes a to b (rows of unit vectors)."""
    import numpy as np
    c = np.sum(a * b, axis=1, keepdims=True)
    k = np.cross(a, b)
    return v * c + np.cross(k, v) + k * np.sum(k * v, axis=1, keepdims=True) / np.maximum(1.0 + c, 1e-3)


def _local_share(shape, ys, xs, value, total):
    """
    Local sum(value) / sum(total), clamped to 0..1, at pixels (ys, xs).
    Averaging over a neighborhood separates overall shading from fine detail.
    """
    import numpy as np
    cell = max(1, max(shape) // 128)
    gh, gw = shape[0] // cell + 1, shape[1] // cell + 1
    index = (ys // cell) * gw + xs // cell

    def grid(weights):
        g = np.bincount(index, weights=weights, minlength=gh * gw).reshape((gh, gw))
        return _blur(g / (cell * cell), 4)

    share = np.clip(grid(value) / (grid(total) + 1e-6), 0.0, 1.0)
    y = np.clip((ys + 0.5) / cell - 0.5, 0, gh - 1)
    x = np.clip((xs + 0.5) / cell - 0.5, 0, gw - 1)
    y0, x0 = y.astype(int), x.astype(int)
    y1, x1 = np.minimum(y0 + 1, gh - 1), np.minimum(x0 + 1, gw - 1)
    fy, fx = y - y0, x - x0
    return ((share[y0, x0] * (1 - fx) + share[y0, x1] * fx) * (1 - fy)
            + (share[y1, x0] * (1 - fx) + share[y1, x1] * fx) * fy)[:, None].astype(np.float32)


def _compose_bevels(base, lay, ref):
    """Return base (h, w, 4) with the stamped bevels applied on top of it."""
    import numpy as np
    out = base.copy()
    ys, xs = np.nonzero(lay[:, :, 3] > 0.0)
    if not len(ys):
        return out
    shape = base.shape[:2]
    blend  = np.minimum(lay[ys, xs, 3:4], 1.0)
    main   = _unit(base[ys, xs, :3] * 2.0 - 1.0)
    beveled = _unit(lay[ys, xs, :3] * 2.0 - 1.0)
    hard   = _unit(ref[ys, xs, :3] * 2.0 - 1.0)
    up     = np.array([0.0, 0.0, 1.0], dtype=np.float32)
    bend   = beveled - hard
    bend2  = np.sum(bend * bend, axis=1)

    # Which surface was the main map made for? share = 1: it already shades
    # the edge as hard (baked from a crisp high poly). 0: it follows the low's
    # smooth shading (self bake). Judged mostly outside the bevel itself.
    tilt   = hard - up
    trust  = 1.0 / (1.0 + bend2 / 1e-3)
    share  = _local_share(shape, ys, xs, np.sum((main - up) * tilt, axis=1) * trust,
                          np.sum(tilt * tilt, axis=1) * trust)
    start  = _unit(up + tilt * share)
    # Within Cover the bevel replaces the main map, then the map's own details
    # (or its own softer bevel) return over about the same distance again.
    priority = ref[ys, xs, 3:4]     # 0.5 at the end of Cover, 0.3 at 2.3 x Cover
    drop   = np.clip((priority - 0.3) / 0.2, 0.0, 1.0)
    drop   = drop * drop * (3.0 - 2.0 * drop)
    # The high's edge rarely lands exactly on the low's, which leaves a jagged
    # line beside it. Drop such large jumps a little further out as well.
    jump   = np.linalg.norm(main - start, axis=1, keepdims=True)
    jump   = np.clip((jump - 0.3) / 0.3, 0.0, 1.0)
    jump   = jump * jump * (3.0 - 2.0 * jump) * np.clip((priority - 0.25) / 0.1, 0.0, 1.0)
    main   = _unit(main + (start - main) * np.maximum(drop, jump))

    # Further out, turning the map instead of replacing it keeps its details.
    goal   = _unit(start + (beveled - start) * blend)
    out[ys, xs, :3] = np.clip(_unit(_turn(main, start, goal)) * 0.5 + 0.5, 0.0, 1.0)
    return out


def _rebuild_bevels(base_img):
    """Recompose {base}_bevels from the untouched base and the stamps."""
    import numpy as np
    layer_name, result_name = _bevel_names(base_img.name)
    layer = _get_bevel_image(base_img, layer_name)
    if layer is None:
        return None
    # While _bevels is shown nothing else uses the main map; keep it on save.
    base_img.use_fake_user = True
    ref = _get_bevel_image(base_img, _bevel_ref_name(base_img.name))
    base, lay = _read_pixels(base_img), _read_pixels(layer)
    if ref is not None:
        out = _compose_bevels(base, lay, _read_pixels(ref))
    else:
        # Stamped by an older version: plain normals blended by alpha.
        a = np.clip(lay[:, :, 3:4], 0.0, 1.0)
        out = base.copy()
        out[:, :, :3] = base[:, :, :3] * (1.0 - a) + lay[:, :, :3] * a

    bw, bh = base_img.size
    result = _ensure_image(result_name, bw, bh, is_hdr=base_img.is_float)
    _write_pixels(result, out)
    return result


def _collect_bevel_area(context, obj, reach):
    """
    Read the edit-mode selection and return (area, edge_indices, error).
    Face select mode → boundary edges of the selected faces.
    Vertex/edge mode → the selected edges.
    area = (edge segments, triangle UVs, triangle positions, near), in world
    space; near marks triangles connected to the edges and within reach.
    """
    import bmesh
    import numpy as np

    bm = bmesh.from_edit_mesh(obj.data)
    uv_layer = bm.loops.layers.uv.active
    if uv_layer is None:
        return None, [], "The mesh has no UV map."

    face_mode = tuple(context.tool_settings.mesh_select_mode) == (False, False, True)
    if face_mode:
        sel = {f for f in bm.faces if f.select}
        if not sel:
            return None, [], "Select a face loop (or switch to edge mode and select edges)."
        edges = [e for e in bm.edges
                 if sum(1 for f in e.link_faces if f in sel) == 1]
        if not edges:
            return None, [], "The selected faces have no boundary edges."
    else:
        edges = [e for e in bm.edges if e.select]
        if not edges:
            return None, [], "Select an edge loop (or a face loop in face mode)."

    mw = obj.matrix_world
    segments = np.array([[mw @ v.co for v in e.verts] for e in edges], dtype=np.float32)

    # Walk outward over connected faces, so nearby separate surfaces are left alone.
    near = {f for e in edges for f in e.link_faces}
    queue = list(near)
    while queue:
        for edge in queue.pop().edges:
            for face in edge.link_faces:
                if face in near:
                    continue
                points = np.array([mw @ v.co for v in face.verts], dtype=np.float32)
                center = points.mean(axis=0)
                size = np.linalg.norm(points - center, axis=1).max()
                if _segment_distance(center[None], segments).min() - size < reach:
                    near.add(face)
                    queue.append(face)
    if not near:
        return None, [], "The selected edges have no faces."

    loops = bm.calc_loop_triangles()
    uvs = np.array([[l[uv_layer].uv[:] for l in tri] for tri in loops], dtype=np.float64)
    positions = np.array([[mw @ l.vert.co for l in tri] for tri in loops], dtype=np.float32)
    is_near = [tri[0].face in near for tri in loops]
    bm.edges.index_update()
    return (segments, uvs, positions, is_near), [e.index for e in edges], None


def _segment_distance(points, segments):
    """Distance from each point (n, 3) to the closest of the segments (m, 2, 3)."""
    import numpy as np
    best = np.full(len(points), np.inf, dtype=np.float32)
    for a, b in segments:
        ab = b - a
        t = np.clip((points - a) @ ab / max(float(ab @ ab), 1e-12), 0.0, 1.0)
        d = points - a - t[:, None] * ab
        np.minimum(best, np.einsum("ij,ij->i", d, d), out=best)
    return np.sqrt(best)


def _distance_to_each(point, segments):
    """Distance from one point to each of the segments (m, 2, 3)."""
    import numpy as np
    a, ab = segments[:, 0], segments[:, 1] - segments[:, 0]
    t = np.sum((point - a) * ab, axis=1) / np.maximum(np.sum(ab * ab, axis=1), 1e-12)
    return np.linalg.norm(point - a - np.clip(t, 0.0, 1.0)[:, None] * ab, axis=1)


def _edge_distance_map(area, width, height, reach, padding):
    """(height, width) surface distance to the chosen edges; inf beyond reach."""
    import numpy as np
    segments, uvs, positions, is_near = area
    dist    = np.full((height, width), np.inf, dtype=np.float32)
    covered = np.zeros((height, width), dtype=bool)
    for uv, pos, near in zip(uvs * (width, height), positions, is_near):
        a, b, c = uv
        det = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if abs(det) < 1e-9:
            continue
        x0, y0 = np.maximum(np.floor(uv.min(axis=0)).astype(int), 0)
        x1, y1 = np.minimum(np.ceil(uv.max(axis=0)).astype(int), (width - 1, height - 1))
        if x0 > x1 or y0 > y1:
            continue
        gx, gy = np.meshgrid(np.arange(x0, x1 + 1) + 0.5 - a[0],
                             np.arange(y0, y1 + 1) + 0.5 - a[1])
        v = (gx * (c[1] - a[1]) - gy * (c[0] - a[0])) / det
        w = (gy * (b[0] - a[0]) - gx * (b[1] - a[1])) / det
        iy, ix = np.nonzero((v >= -1e-6) & (w >= -1e-6) & (v + w <= 1 + 1e-6))
        if not len(iy):
            continue
        covered[y0 + iy, x0 + ix] = True
        if not near:
            continue
        v, w = v[iy, ix, None].astype(np.float32), w[iy, ix, None].astype(np.float32)
        points = pos[0] + v * (pos[1] - pos[0]) + w * (pos[2] - pos[0])
        # Work in small tiles, each compared only with edges that can be closest.
        tile  = (iy // 64) * (x1 // 64 + 2) + ix // 64
        order = np.argsort(tile, kind="stable")
        for part in np.split(order, np.flatnonzero(np.diff(tile[order])) + 1):
            spot = points[part]
            center = (spot.min(axis=0) + spot.max(axis=0)) / 2
            size = np.linalg.norm(spot - center, axis=1).max()
            away = _distance_to_each(center, segments)
            close = segments[(away - size < reach) & (away <= away.min() + 2 * size + 1e-6)]
            if len(close):
                at = (y0 + iy[part], x0 + ix[part])
                dist[at] = np.minimum(dist[at], _segment_distance(spot, close))

    # Continue into the gutter around UV islands, like the bake margin.
    for _ in range(max(2, padding)):
        grown, reached = dist.copy(), covered.copy()
        for to, frm in ((np.s_[1:, :], np.s_[:-1, :]), (np.s_[:-1, :], np.s_[1:, :]),
                        (np.s_[:, 1:], np.s_[:, :-1]), (np.s_[:, :-1], np.s_[:, 1:])):
            grown[to] = np.where(covered[to], grown[to], np.minimum(grown[to], dist[frm]))
            reached[to] |= covered[frm]
        dist, covered = grown, reached
    return dist


def _blur(arr, radius):
    """Fast approximate Gaussian: three separable box blurs."""
    import numpy as np
    r = max(1, int(round(radius / 2.0)))
    out = arr.astype(np.float32)
    for _ in range(3):
        for axis in (0, 1):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (r + 1, r)
            c = np.cumsum(np.pad(out, pad), axis=axis, dtype=np.float64)
            n = out.shape[axis]
            hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
            lo = np.take(c, np.arange(0, n), axis=axis)
            out = ((hi - lo) / (2 * r + 1)).astype(np.float32)
    return out


def _make_bevel_material(props, mask, uv_map):
    """
    Return (material, link); removing the link turns the bevel off.
    The Bevel shader is slow, so mask limits it to pixels near the chosen
    edges: Cycles skips a Mix Shader input whose weight is zero.
    """
    mat = bpy.data.materials.new(name="_wstk_bevel_tmp")
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()
    bevel = nodes.new("ShaderNodeBevel")
    bevel.samples = props.bevel_samples
    bevel.inputs[0].default_value = props.bevel_radius
    plain, rounded = (nodes.new("ShaderNodeBsdfDiffuse") for _ in range(2))
    uv = nodes.new("ShaderNodeUVMap")
    uv.uv_map = uv_map
    tex = nodes.new("ShaderNodeTexImage")
    tex.image = mask
    tex.interpolation = "Closest"
    mix = nodes.new("ShaderNodeMixShader")
    out = nodes.new("ShaderNodeOutputMaterial")
    links.new(bevel.outputs["Normal"], rounded.inputs["Normal"])
    links.new(uv.outputs["UV"], tex.inputs["Vector"])
    links.new(plain.outputs["BSDF"], mix.inputs[1])
    links.new(rounded.outputs["BSDF"], mix.inputs[2])
    links.new(mix.outputs["Shader"], out.inputs["Surface"])
    return mat, links.new(tex.outputs["Color"], mix.inputs["Fac"])


def _sharpen_edges(obj, edge_indices):
    """
    Mark edges sharp on the temporary bevel source. The Bevel shader rounds
    shading normals, so it sees nothing to round on a smooth edge.
    """
    _sharpen_mesh(obj.data, edge_indices)
    for mod in obj.modifiers:
        if mod.type == "WEIGHTED_NORMAL":
            mod.keep_sharp = True


def _sharpen_mesh(mesh, edge_indices):
    """Mark edges sharp, keeping custom normals away from them."""
    import numpy as np

    def corner_normals():
        out = np.empty(len(mesh.loops) * 3, dtype=np.float32)
        mesh.corner_normals.foreach_get("vector", out)
        return out.reshape((-1, 3))

    custom = corner_normals() if mesh.has_custom_normals else None
    if custom is not None:
        # Custom normals override sharp edges; drop them to get real ones.
        mesh.attributes.remove(mesh.attributes["custom_normal"])
    for i in edge_indices:
        mesh.edges[i].use_edge_sharp = True
    if custom is not None:
        # Keep the custom normals everywhere except around the chosen edges.
        verts = np.empty(len(mesh.loops), dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", verts)
        chosen = np.isin(verts, [v for i in edge_indices for v in mesh.edges[i].vertices])
        custom[chosen] = corner_normals()[chosen]
        mesh.normals_split_custom_set(custom.tolist())


def _bake_bevel_pass(context, obj, base_img, props, edge_indices, near):
    """
    Bake a temporary copy of obj onto obj (selected to active) with the bevel
    cage settings: once with the Bevel shader, once without. The chosen edges
    are sharp on the copy only, so obj keeps its own shading and the result
    fits it. near is a (h, w) bool array of the pixels that need the bevel.
    Object Mode only. Returns both as float pixels (h, w, 4) at
    base_img resolution, with the Y swizzle applied.
    """
    import numpy as np
    scene  = context.scene
    cycles = scene.cycles
    bw, bh = base_img.size
    aa     = _aa_multiplier(props)

    scratch = bpy.data.images.new("_wstk_bevel_scratch", width=bw * aa,
                                  height=bh * aa, alpha=False, float_buffer=True)
    scratch.colorspace_settings.name = "Non-Color"

    mask = bpy.data.images.new("_wstk_bevel_mask", width=bw, height=bh)
    mask.colorspace_settings.name = "Non-Color"
    _write_pixels(mask, np.repeat(near[:, :, None], 4, axis=2).astype(np.float32))

    dup = obj.copy()
    dup.data = obj.data.copy()
    dup.name = "_wstk_bevel_src"
    _sharpen_edges(dup, edge_indices)
    dup.data.materials.clear()
    bevel_mat, bevel_link = _make_bevel_material(
        props, mask, obj.data.uv_layers.active.name)
    dup.data.materials.append(bevel_mat)
    scene.collection.objects.link(dup)

    records = _prepare_obj_for_bake(obj, scratch)

    prev_engine  = scene.render.engine
    prev_device  = cycles.device
    prev_samples = cycles.samples
    prev_sel     = list(context.selected_objects)
    prev_active  = context.view_layer.objects.active
    try:
        scene.render.engine = "CYCLES"
        cycles.device       = "GPU"
        cycles.samples      = props.bevel_samples

        bpy.ops.object.select_all(action="DESELECT")
        dup.hide_set(False)
        dup.select_set(True)
        obj.select_set(True)
        context.view_layer.objects.active = obj

        passes = []
        for with_bevel in (True, False):
            if not with_bevel:
                bevel_mat.node_tree.links.remove(bevel_link)
                bevel_mat.node_tree.nodes["Mix Shader"].inputs["Fac"].default_value = 0.0
                cycles.samples = 1
                if aa > 1:
                    # The first pass left it downscaled.
                    scratch.scale(bw * aa, bh * aa)
            bpy.ops.object.bake(
                type                  = "NORMAL",
                normal_space          = "TANGENT",
                use_selected_to_active= True,
                cage_extrusion        = props.bevel_cage_extrusion,
                max_ray_distance      = props.bevel_ray_distance,
                margin                = props.bake_padding,
                use_clear             = True,
            )
            if props.swizzle_y == "MINUS":
                _flip_green(scratch)
            if aa > 1:
                scratch.scale(bw, bh)
            passes.append(_read_pixels(scratch))
        return passes
    finally:
        _cleanup_obj(obj, records)
        mesh = dup.data
        bpy.data.objects.remove(dup, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        bpy.data.materials.remove(bevel_mat, do_unlink=True)
        bpy.data.images.remove(scratch)
        bpy.data.images.remove(mask)
        scene.render.engine = prev_engine
        cycles.device       = prev_device
        cycles.samples      = prev_samples
        bpy.ops.object.select_all(action="DESELECT")
        for o in prev_sel:
            try: o.select_set(True)
            except Exception: pass
        context.view_layer.objects.active = prev_active


def _active_base_image(context):
    return bpy.data.images.get(_tangent_name_from_context(context))


class BAKE_OT_BakeSelectedBevels(Operator):
    """Bake the selected edges (face mode: the boundary of the selected faces) with the Bevel shader and stamp them onto {material}_normal_bevels. The main normal map is not changed"""
    bl_idname  = "bake.selected_bevels"
    bl_label   = "Bake Selected Bevels"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not (obj and obj.type == "MESH" and obj.mode == "EDIT"):
            cls.poll_message_set("Enter Edit Mode and select edges or a face loop")
            return False
        if _active_base_image(context) is None:
            cls.poll_message_set("Bake the main normal map first")
            return False
        return True

    def execute(self, context):
        import numpy as np
        props    = context.scene.bake_props
        obj      = context.active_object
        base_img = _active_base_image(context)

        # Full strength up to a bit past the bevel, then ease out.
        radius = max(props.bevel_radius, 1e-6)
        cover  = radius * props.bevel_cover
        full   = max(radius * 1.25, cover)
        reach  = full + radius * props.bevel_blend
        area, edge_indices, err = _collect_bevel_area(context, obj, reach)
        if err:
            self.report({"ERROR"}, err)
            return {"CANCELLED"}

        bw, bh = base_img.size
        dist = _edge_distance_map(area, bw, bh, reach, props.bake_padding)

        bpy.ops.object.mode_set(mode="OBJECT")
        try:
            bevel_px, ref_px = _bake_bevel_pass(
                context, obj, base_img, props, edge_indices, dist < radius * 1.25)
        except Exception as e:
            self.report({"ERROR"}, f"Bevel bake failed: {e}")
            return {"CANCELLED"}
        finally:
            bpy.ops.object.mode_set(mode="EDIT")

        bevel = bevel_px[:, :, :3] * 2.0 - 1.0
        hard  = ref_px[:, :, :3] * 2.0 - 1.0
        # Pixels whose rays hit nothing don't hold a usable normal.
        valid = ((np.abs(np.linalg.norm(bevel, axis=2) - 1.0) < 0.3)
                 & (np.abs(np.linalg.norm(hard, axis=2) - 1.0) < 0.3))
        bevel, hard = _unit(bevel), _unit(hard)
        if not (valid & (dist < radius)
                & (np.linalg.norm(bevel - hard, axis=2) > _BEVEL_MIN_CHANGE)).any():
            self.report({"WARNING"},
                        "No bevel detail along the selected edges. Try a larger "
                        "Radius, or check the bevel Cage.")
            return {"CANCELLED"}

        def ease_out(start, end):
            t = np.clip((dist - start) / max(end - start, 1e-9), 0.0, 1.0)
            # Rounding can land just below zero, which must not reach the merge.
            return np.clip(1.0 - t * t * t * (t * (t * 6.0 - 15.0) + 10.0), 0.0, 1.0)

        # Leave out bevels of other sharp edges that weren't selected.
        bevel = _unit(hard + (bevel - hard) * ease_out(radius, radius * 1.25)[:, :, None])
        blend = np.where(valid, ease_out(full, reach), 0.0)
        new_lay = np.dstack((bevel * 0.5 + 0.5, blend)).astype(np.float32)
        # Closer edges win where stamps overlap.
        closeness = blend * (cover / (cover + np.where(blend > 0, dist, 0.0)))
        new_ref = np.dstack((hard * 0.5 + 0.5, closeness)).astype(np.float32)

        layer_name = _bevel_names(base_img.name)[0]
        ref_name   = _bevel_ref_name(base_img.name)
        if bpy.data.images.get(layer_name) and not bpy.data.images.get(ref_name):
            bpy.data.images.remove(bpy.data.images[layer_name])
            self.report({"WARNING"}, "Bevels stamped by an older version were "
                                     "replaced; stamp those edges again.")
        layer = _get_bevel_image(base_img, layer_name, create=True)
        ref   = _get_bevel_image(base_img, ref_name, create=True)
        lay, old_ref = _read_pixels(layer), _read_pixels(ref)
        _bevel_undo[layer.session_uid] = (lay, old_ref)

        new3, old3 = closeness ** 3, old_ref[:, :, 3] ** 3
        k = np.clip(new3 / np.maximum(new3 + old3 * (1.0 - closeness), 1e-30), 0.0, 1.0)[:, :, None]
        for img, old, new in ((layer, lay, new_lay), (ref, old_ref, new_ref)):
            _write_pixels(img, (old + (new - old) * k).astype(np.float32))
            _persist_layer(img)

        result = _rebuild_bevels(base_img)
        saved = ""
        if props.bevel_auto_save and bpy.data.is_saved:
            _save_image(result, result.name)
            saved = " and saved"
        self.report({"INFO"},
                    f"Stamped {len(edge_indices)} edge(s) onto '{result.name}'{saved} "
                    f"({int((blend > 0).sum())} px)")
        return {"FINISHED"}


class BAKE_OT_UndoBevelStamp(Operator):
    """Undo the last Bake Selected Bevels press for this normal map"""
    bl_idname  = "bake.undo_bevel_stamp"
    bl_label   = "Undo Last Bevel"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        base = _active_base_image(context)
        layer = base and bpy.data.images.get(_bevel_names(base.name)[0])
        return layer is not None and layer.session_uid in _bevel_undo

    def execute(self, context):
        base  = _active_base_image(context)
        layer = _get_bevel_image(base, _bevel_names(base.name)[0])
        ref   = _get_bevel_image(base, _bevel_ref_name(base.name), create=True)
        prev, prev_ref = _bevel_undo.pop(layer.session_uid)
        if (layer.size[1], layer.size[0]) != prev.shape[:2]:
            self.report({"ERROR"}, "Resolution changed since the last stamp; cannot undo.")
            return {"CANCELLED"}
        for img, px in ((layer, prev), (ref, prev_ref)):
            _write_pixels(img, px)
            _persist_layer(img)
        _rebuild_bevels(base)
        self.report({"INFO"}, "Last bevel stamp undone")
        return {"FINISHED"}


class BAKE_OT_RebuildBevels(Operator):
    """Rebuild {material}_normal_bevels from the current main normal map and the stamped bevels"""
    bl_idname  = "bake.rebuild_bevels"
    bl_label   = "Rebuild Bevels"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        base = _active_base_image(context)
        return base is not None and bpy.data.images.get(
            _bevel_names(base.name)[0]) is not None

    def execute(self, context):
        result = _rebuild_bevels(_active_base_image(context))
        self.report({"INFO"}, f"Rebuilt '{result.name}'")
        return {"FINISHED"}


class BAKE_OT_ClearBevelLayer(Operator):
    """Remove all stamped bevels for this normal map (files on disk are kept)"""
    bl_idname  = "bake.clear_bevel_layer"
    bl_label   = "Clear Bevels"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return BAKE_OT_RebuildBevels.poll(context)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        base = _active_base_image(context)
        result = bpy.data.images.get(_bevel_names(base.name)[1])
        if result is not None:
            # Materials and editors previewing _bevels go back to the main map.
            result.user_remap(base)
        for name in (*_bevel_names(base.name), _bevel_ref_name(base.name)):
            img = bpy.data.images.get(name)
            if img is not None:
                _bevel_undo.pop(img.session_uid, None)
                bpy.data.images.remove(img)
        self.report({"INFO"}, f"Cleared bevels for '{base.name}'")
        return {"FINISHED"}


class BAKE_OT_SaveBevels(Operator):
    """Save {material}_normal_bevels to /bakes/ next to the main normal map"""
    bl_idname  = "bake.save_bevels"
    bl_label   = "Save Bevels"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        if not bpy.data.is_saved:
            cls.poll_message_set("Save the .blend first")
            return False
        base = _active_base_image(context)
        return base is not None and bpy.data.images.get(
            _bevel_names(base.name)[1]) is not None

    def execute(self, context):
        base   = _active_base_image(context)
        result = bpy.data.images.get(_bevel_names(base.name)[1])
        _save_image(result, result.name)
        self.report({"INFO"}, f"Saved '{result.name}.tga' to /bakes/")
        return {"FINISHED"}


# ------------------------------------------------------------------ #

def _swap_viewport_normal(context, img):
    """
    Point the normal map texture node of every material on the active and
    selected meshes that uses {mat}_normal or {mat}_normal_bevels at img,
    so the 3D viewport shows the chosen map.  Returns the number of
    materials changed.
    """
    from .reproject import normal_texture

    base = img.name
    for suffix in (BEVEL_RESULT_SUFFIX, LIVE_SUFFIX):
        base = base.removesuffix(suffix)
    pair = {base, _bevel_names(base)[1], base + LIVE_SUFFIX}

    objs = list(context.selected_objects)
    if context.active_object and context.active_object not in objs:
        objs.append(context.active_object)

    seen, swapped = set(), 0
    for ob in objs:
        if ob.type != "MESH":
            continue
        for mat in ob.data.materials:
            if mat is None or mat.name in seen:
                continue
            seen.add(mat.name)
            tex = normal_texture(mat)
            if tex is None and mat.use_nodes:
                # The node may have lost its image, e.g. if it was deleted.
                tex = next((n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"
                            and n.label == "_asset_normal_tex" and n.image is None), None)
            if tex is None:
                continue
            uses_pair = (f"{mat.name}_normal" == base
                         or (tex.image is not None and tex.image.name in pair))
            if uses_pair and tex.image != img:
                tex.image = img
                swapped += 1
    return swapped


class BAKE_OT_ViewNormalMap(Operator):
    """Show this normal map in an Image Editor and swap it into the material's normal map node so the 3D viewport shows it"""
    bl_idname  = "bake.view_normal_map"
    bl_label   = "View"
    bl_options = {"REGISTER"}

    image_name: StringProperty(default="")

    @classmethod
    def poll(cls, context):
        return True   # poll checked per-button via row.enabled

    def execute(self, context):
        img = bpy.data.images.get(self.image_name)
        if img is None:
            self.report({"ERROR"}, f"Image '{self.image_name}' not found.")
            return {"CANCELLED"}
        if _swap_viewport_normal(context, img):
            self.report({"INFO"}, f"Viewport normal map: {img.name}")
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "IMAGE_EDITOR":
                    area.spaces.active.image = img
                    return {"FINISHED"}
        bpy.ops.screen.area_split(direction="VERTICAL", factor=0.4)
        new_area = context.screen.areas[-1]
        new_area.type = "IMAGE_EDITOR"
        new_area.spaces.active.image = img
        return {"FINISHED"}


# ============================================================ #
#                            PANEL                             #
# ============================================================ #

class BAKE_PT_Main(bpy.types.Panel):
    bl_label       = "Bake Tools"
    bl_idname      = "BAKE_PT_Main"
    bl_space_type  = "VIEW_3D"
    bl_region_type = "UI"
    bl_category    = "WS Toolkit"

    def draw_header(self, context):
        self.layout.operator("tf2.workflow_help", text="", icon="QUESTION", emboss=False).topic = "BAKE"

    def draw(self, context):
        layout = self.layout
        props  = context.scene.bake_props
        obj    = context.active_object

        # ── Shared settings ───────────────────────────────────────────── #
        box = layout.box()

        # Row 1: size (+ custom field if needed) / depth / padding
        row = box.row(align=True)
        row.prop(props, "bake_size", text="")
        if props.bake_size == "CUSTOM":
            row.prop(props, "bake_size_custom", text="px")
        row.prop(props, "bake_depth", text="")
        row.prop(props, "bake_padding", text="Pad")

        # Row 2: AA / swizzle all on one line
        row = box.row(align=True)
        row.prop(props, "bake_aa", text="")
        row.separator()
        row.prop(props, "swizzle_y", expand=True)

        # ── Tangent Normal ────────────────────────────────────────────── #
        box = layout.box()
        box.label(text="Tangent Normal", icon="NORMALS_FACE")

        # Cage + ray on one row
        row = box.row(align=True)
        row.prop(props, "cage_extrusion", text="Cage")
        row.prop(props, "ray_distance",   text="Ray")

        # Output name preview + view icon
        preview_name = _tangent_name_from_context(context)
        row = box.row(align=True)
        row.scale_y = 0.8
        row.label(text=preview_name, icon="IMAGE_DATA")
        if bpy.data.images.get(preview_name):
            op = row.operator(BAKE_OT_ViewNormalMap.bl_idname, text="", icon="HIDE_OFF")
            op.image_name = preview_name

        # Bake button + save icon flush right
        row = box.row(align=True)
        row.scale_y = 1.3
        row.operator(BAKE_OT_TangentNormal.bl_idname,
                     text="Bake Tangent Normal", icon="RENDER_RESULT")
        row.prop(props, "save_external", text="", icon="DISK_DRIVE")

        # Live bake-set preview (compact, only when selection has meshes)
        sel_meshes = [o for o in context.selected_objects if o.type == "MESH"]
        if sel_meshes:
            sets, orphans = _build_bake_sets(sel_meshes)
            col = box.column(align=True)
            col.scale_y = 0.7
            for s in sets:
                h_names = (", ".join(h.name for h in s["highs"])
                           if s["highs"] else "self")
                col.label(text=f"  {s['low'].name}  ←  {h_names}",
                          icon="OUTLINER_OB_MESH")
            for base in orphans:
                col.label(text=f"  No LOW: {base}", icon="ERROR")

        # ── Bevel Normal ──────────────────────────────────────────────── #
        box = layout.box()
        box.label(text="Bevel Normal", icon="MOD_BEVEL")

        row = box.row(align=True)
        row.prop(props, "bevel_samples", text="Samples")
        row.prop(props, "bevel_radius",  text="Radius")
        row = box.row(align=True)
        row.prop(props, "bevel_cage_extrusion", text="Cage")
        row.prop(props, "bevel_ray_distance",   text="Ray")
        row = box.row(align=True)
        row.prop(props, "bevel_cover", text="Cover")
        row.prop(props, "bevel_blend", text="Blend")

        base_name = _tangent_name_from_context(context)
        base_img  = bpy.data.images.get(base_name)
        result_name = _bevel_names(base_name)[1]
        result_img  = bpy.data.images.get(result_name)

        col = box.column(align=True)
        col.scale_y = 0.8
        row = col.row(align=True)
        row.label(text=base_name, icon="IMAGE_DATA" if base_img else "ERROR")
        if base_img:
            op = row.operator(BAKE_OT_ViewNormalMap.bl_idname, text="", icon="HIDE_OFF")
            op.image_name = base_name
        row = col.row(align=True)
        row.enabled = result_img is not None
        row.label(text=result_name, icon="MOD_BEVEL")
        if result_img:
            op = row.operator(BAKE_OT_ViewNormalMap.bl_idname, text="", icon="HIDE_OFF")
            op.image_name = result_name

        row = box.row(align=True)
        row.scale_y = 1.3
        row.operator(BAKE_OT_BakeSelectedBevels.bl_idname,
                     text="Bake Selected Bevels", icon="RENDER_RESULT")
        if base_img is None or not (obj and obj.mode == "EDIT"):
            hint = box.row()
            hint.scale_y = 0.7
            hint.label(text=("Bake the main normal map first" if base_img is None
                             else "Edit Mode: select an edge or face loop"),
                       icon="INFO")

        row = box.row(align=True)
        row.operator(BAKE_OT_UndoBevelStamp.bl_idname,  text="", icon="LOOP_BACK")
        row.operator(BAKE_OT_RebuildBevels.bl_idname,   text="", icon="FILE_REFRESH")
        row.operator(BAKE_OT_ClearBevelLayer.bl_idname, text="", icon="TRASH")
        row.separator()
        row.operator(BAKE_OT_SaveBevels.bl_idname, text="Save _bevels", icon="FILE_TICK")
        row.prop(props, "bevel_auto_save", text="", icon="DISK_DRIVE")


# ============================================================ #
#                       REGISTRATION                           #
# ============================================================ #

classes = (
    BAKE_Props,
    BAKE_OT_TangentNormal,
    BAKE_OT_BakeSelectedBevels,
    BAKE_OT_UndoBevelStamp,
    BAKE_OT_RebuildBevels,
    BAKE_OT_ClearBevelLayer,
    BAKE_OT_SaveBevels,
    BAKE_OT_ViewNormalMap,
    BAKE_PT_Main,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bake_props = bpy.props.PointerProperty(type=BAKE_Props)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    del bpy.types.Scene.bake_props
