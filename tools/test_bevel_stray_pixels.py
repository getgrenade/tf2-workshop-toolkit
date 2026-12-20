"""Run after load_dev_addon.py in a disposable Blender background session.

A loop on a flat surface next to a real edge: everything away from the real
edge must stay flat, without stray pixels where the stamp fades out.
"""
import importlib

import bmesh
import bpy
import numpy as np

bake = importlib.import_module("tf2-workshop-toolkit.bake_tools")
scene, props = bpy.context.scene, bpy.context.scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 1024
props.save_external, props.bevel_samples = False, 4

# A plate with an inner square loop; its outer border is folded down
mesh = bpy.data.meshes.new("plate")
bm = bmesh.new()
rings = []
for half, z in ((2.0, -0.5), (2.0, 0.0), (0.5, 0.0)):
    rings.append([bm.verts.new((x * half, y * half, z))
                  for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1))])
for a, b in zip(rings, rings[1:]):
    for i in range(4):
        bm.faces.new((a[i], a[(i + 1) % 4], b[(i + 1) % 4], b[i]))
bm.faces.new(rings[-1])
bm.to_mesh(mesh)
bm.free()
low = bpy.data.objects.new("plate", mesh)
scene.collection.objects.link(low)
mesh.materials.append(bpy.data.materials.new("P"))
bpy.ops.object.select_all(action="DESELECT")
low.select_set(True)
bpy.context.view_layer.objects.active = low
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.02)
bpy.ops.object.mode_set(mode="OBJECT")
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}

bpy.ops.object.mode_set(mode="EDIT")
scene.tool_settings.mesh_select_mode = (False, True, False)
total = 0
for radius in (0.03, 0.05, 0.07, 0.1):
    props.bevel_radius = radius
    bpy.ops.bake.clear_bevel_layer("EXEC_DEFAULT") if bpy.ops.bake.clear_bevel_layer.poll() else None
    bm = bmesh.from_edit_mesh(mesh)
    for item in (*bm.faces, *bm.edges, *bm.verts):
        item.select = False
    for e in bm.edges:
        inner = all(abs(v.co.x) < 0.6 for v in e.verts)
        outer = all(abs(v.co.x) > 1.9 and v.co.z == 0 for v in e.verts)
        if inner or (outer and e.calc_length() > 3.9):
            e.select_set(True)
    bmesh.update_edit_mesh(mesh)
    assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
    for suffix in ("_bevel_layer", "_bevel_ref"):
        px = bake._read_pixels(bpy.data.images["P_normal" + suffix])
        assert np.isfinite(px).all()
        outside = int(((px < -1e-3) | (px > 1.001)).any(axis=2).sum())
        print(f"radius {radius} {suffix}: {outside} pixels out of range")
        total += outside
    # Flat-shaded plate: past the real edge's bevel every pixel stays flat
    px = bake._read_pixels(bpy.data.images["P_normal_bevels"])
    backwards = int((px[:, :, 2] < 0.6).sum())
    print(f"radius {radius}: {backwards} stray pixels")
    total += backwards
assert total == 0, f"{total} stray pixels"
print("PASS: no stray pixels where bevels fade out")
