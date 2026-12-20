"""Run after load_dev_addon.py in a disposable Blender background session.

While _bevels is previewed in the material: re-baking the main normal map must
not bake the previewed map back into itself, and Clear must return the preview
to the main normal map. The view button must also repair an emptied node.
"""
import importlib

import bmesh
import bpy
import numpy as np

bake_tools = importlib.import_module("tf2-workshop-toolkit.bake_tools")
failures = []


def check(name, ok, detail=""):
    print("ok  " if ok else "FAIL", name, detail)
    if not ok:
        failures.append(name)


def bevel_pixels(image):
    """How many pixels are not flat blue."""
    px = np.empty(len(image.pixels), dtype=np.float32)
    image.pixels.foreach_get(px)
    return int((px.reshape((-1, 4))[:, 2] < 0.98).sum())


scene = bpy.context.scene
props = scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 128
props.save_external = False

bpy.ops.tf2.initialize_asset(asset_name="cosmetic")
bpy.ops.mesh.primitive_cylinder_add(vertices=16, radius=0.5, depth=1.0)
low = bpy.context.object
low.name = "Cube_low"
mat = bpy.data.materials["A_cosmetic"]
low.data.materials.append(mat)
bpy.ops.object.shade_smooth()
for coll in list(low.users_collection):
    coll.objects.unlink(low)
bpy.data.collections["cosmetic_lod0"].objects.link(low)
low.select_set(True)
bpy.context.view_layer.objects.active = low
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.05)
bpy.ops.object.mode_set(mode="OBJECT")
assert bpy.ops.tf2.bake_asset_normal(asset_name="cosmetic") == {"FINISHED"}
base = bpy.data.images["A_cosmetic_normal"]
node = next(n for n in mat.node_tree.nodes if n.label == "_asset_normal_tex")


def stamp():
    bpy.ops.object.mode_set(mode="EDIT")
    scene.tool_settings.mesh_select_mode = (False, True, False)
    bm = bmesh.from_edit_mesh(low.data)
    for item in (*bm.faces, *bm.edges, *bm.verts):
        item.select = False
    for e in bm.edges:
        if all(v.co.z > 0.4 for v in e.verts):
            e.select_set(True)
    bmesh.update_edit_mesh(low.data)
    assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")


def preview(name):
    bake_tools._swap_viewport_normal(bpy.context, bpy.data.images[name])


stamp()
preview("A_cosmetic_normal_bevels")
assert node.image.name == "A_cosmetic_normal_bevels"
links = len(mat.node_tree.links)

check("main map starts flat", bevel_pixels(base) == 0, bevel_pixels(base))
bpy.ops.bake.tangent_normal()
base = bpy.data.images["A_cosmetic_normal"]
check("self bake ignores the previewed bevels", bevel_pixels(base) == 0, bevel_pixels(base))

# The high often shares the low's material
high = low.copy()
high.name = "Cube_high"
scene.collection.objects.link(high)
high.select_set(True)
low.select_set(True)
bpy.context.view_layer.objects.active = low
props.cage_extrusion = 0.02
bpy.ops.bake.tangent_normal()
base = bpy.data.images["A_cosmetic_normal"]
check("high sharing the material ignores them too", bevel_pixels(base) == 0, bevel_pixels(base))
bpy.data.objects.remove(high)
check("material links are restored", len(mat.node_tree.links) == links)
check("bevels are still previewed", node.image and node.image.name == "A_cosmetic_normal_bevels")

assert bpy.ops.bake.clear_bevel_layer("EXEC_DEFAULT") == {"FINISHED"}
check("Clear returns the preview to the main map", node.image == base, node.image)

node.image = None  # what the old Clear left behind
preview("A_cosmetic_normal")
check("the view button repairs an emptied node", node.image == base, node.image)

if failures:
    raise SystemExit("FAILED: " + "; ".join(failures))
print("PASS: previewed bevels never leak into the main map; Clear and view restore it")
