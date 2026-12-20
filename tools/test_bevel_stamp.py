"""Run after load_dev_addon.py in a disposable Blender background session.

Checks Bake Selected Bevels: edge-loop and face-loop selections, the separate
bevel cage, non-destructive stamping onto {base}_bevels, undo, rebuild after
a re-bake, clear, and saving {base}_bevels.tga next to the main normal map.
"""
from pathlib import Path
import tempfile

import bmesh
import bpy
import numpy as np


def pixels(name):
    img = bpy.data.images[name]
    px = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    return px.reshape((img.size[1], img.size[0], 4))


scene = bpy.context.scene
props = scene.bake_props
props.bake_size = "CUSTOM"
props.bake_size_custom = 256
props.bake_aa = "NONE"
props.save_external = False
props.bevel_samples = 8
props.bevel_radius = 0.08
props.bevel_cage_extrusion = 0.01
props.bevel_blend = 2
scene.cycles.device = "CPU"

bpy.ops.mesh.primitive_cylinder_add(vertices=8, radius=0.5, depth=1.0)
low = bpy.context.object
low.name = "cyl_low"
low.data.materials.append(bpy.data.materials.new("A_cyl"))
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.05)
bpy.ops.object.mode_set(mode="OBJECT")

# Main bake (self bake, no high) gives the untouched base
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
base_name = "A_cyl_normal"
base_before = pixels(base_name).copy()
props.cage_extrusion = 5.0   # a huge main cage must not affect bevels

# Bevel bake is unavailable outside Edit Mode
assert not bpy.ops.bake.selected_bevels.poll()

# --- Edge loop: top cap rim ------------------------------------------- #
bpy.ops.object.mode_set(mode="EDIT")
scene.tool_settings.mesh_select_mode = (False, True, False)
bm = bmesh.from_edit_mesh(low.data)
for f in bm.faces:
    f.select = False
for e in bm.edges:
    e.select = all(v.co.z > 0.4 for v in e.verts)
bmesh.update_edit_mesh(low.data)
assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
assert low.mode == "EDIT"
assert bpy.context.view_layer.objects.active == low
assert not any(o.name.startswith("_wstk_") for o in bpy.data.objects)
assert not any(m.name.startswith("_wstk_") for m in bpy.data.materials)

layer = pixels(base_name + "_bevel_layer")
result = pixels(base_name + "_bevels")
alpha = layer[:, :, 3]
stamped_edge = int((alpha > 0).sum())
assert stamped_edge > 0, "edge loop stamped nothing"
assert np.array_equal(pixels(base_name), base_before), "base normal was modified"
untouched = alpha == 0
assert np.allclose(result[untouched, :3], base_before[untouched, :3], atol=1 / 255)
assert not np.allclose(result[~untouched, :3], base_before[~untouched, :3], atol=1 / 255)

# --- Undo restores an empty layer ------------------------------------- #
assert bpy.ops.bake.undo_bevel_stamp() == {"FINISHED"}
assert pixels(base_name + "_bevel_layer")[:, :, 3].max() == 0.0
assert not bpy.ops.bake.undo_bevel_stamp.poll()

# --- Face loop: side faces, boundary = both cap rims ------------------ #
scene.tool_settings.mesh_select_mode = (False, False, True)
bm = bmesh.from_edit_mesh(low.data)
for e in bm.edges:
    e.select = False
for f in bm.faces:
    f.select = len(f.verts) == 4
bmesh.update_edit_mesh(low.data)
assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
stamped_faces = int((pixels(base_name + "_bevel_layer")[:, :, 3] > 0).sum())
assert stamped_faces > stamped_edge, (stamped_faces, stamped_edge)

# --- Nothing selected reports an error -------------------------------- #
bm = bmesh.from_edit_mesh(low.data)
for f in bm.faces:
    f.select = False
bmesh.update_edit_mesh(low.data)
try:
    bpy.ops.bake.selected_bevels()
    raise AssertionError("expected an error with nothing selected")
except RuntimeError:
    pass

# --- Re-bake main normal keeps bevels in sync ------------------------- #
bpy.ops.object.mode_set(mode="OBJECT")
layer_before = pixels(base_name + "_bevel_layer").copy()
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
assert np.array_equal(pixels(base_name + "_bevel_layer"), layer_before)
assert bpy.ops.bake.rebuild_bevels() == {"FINISHED"}

# --- Save next to the original ---------------------------------------- #
with tempfile.TemporaryDirectory(prefix="tf2_bevel_test_") as directory:
    bpy.ops.wm.save_as_mainfile(filepath=str(Path(directory) / "bevel.blend"))
    assert bpy.ops.bake.save_bevels() == {"FINISHED"}
    assert (Path(directory) / "bakes" / f"{base_name}_bevels.tga").is_file()

# --- Clear ------------------------------------------------------------ #
assert bpy.ops.bake.clear_bevel_layer("EXEC_DEFAULT") == {"FINISHED"}
assert bpy.data.images.get(base_name + "_bevel_layer") is None
assert bpy.data.images.get(base_name + "_bevels") is None
assert bpy.data.images.get(base_name) is not None

print("PASS: edge and face-loop bevel stamps, separate cage, base untouched, "
      "undo, rebuild after re-bake, save _bevels, clear")
