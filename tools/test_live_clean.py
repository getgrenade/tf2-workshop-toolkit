"""Run after load_dev_addon.py in a disposable Blender background session.

Needs a graphics card. Clean Inside must drop the main normal map in areas
surrounded by marked edges and leave everything else alone.
"""
import importlib

import bmesh
import bpy
import gpu
import numpy as np
from mathutils import Vector

gpu.init()
bake = importlib.import_module("tf2-workshop-toolkit.bake_tools")
live = importlib.import_module("tf2-workshop-toolkit.live_bevel")
scene, props = bpy.context.scene, bpy.context.scene.bake_props
SIZE = 512

# A 10 x 10 plate, UV = position, with a recess in the middle
bpy.ops.mesh.primitive_grid_add(x_subdivisions=10, y_subdivisions=10, size=10, calc_uvs=True)
low = bpy.context.object
mesh, material = low.data, bpy.data.materials.new("C")
mesh.materials.append(material)
material.use_nodes = True
bpy.ops.object.shade_smooth()
for vert in mesh.vertices:
    if max(abs(vert.co.x), abs(vert.co.y)) < 1.5:
        vert.co.z = -0.5

# A main map with strong noise everywhere
main = bake._ensure_image("C_normal", SIZE, SIZE)
noise = np.random.default_rng(0).normal(0, 0.25, (SIZE, SIZE, 3))
noise[:, :, 2] = 1
noisy = np.ones((SIZE, SIZE, 4), dtype=np.float32)
noisy[:, :, :3] = bake._unit(noise) * 0.5 + 0.5
bake._write_pixels(main, noisy)
noisy = bake._read_pixels(main)

y, x = np.mgrid[0:SIZE, 0:SIZE]
ring = np.maximum(abs((x + 0.5) / SIZE - 0.5), abs((y + 0.5) / SIZE - 0.5)) * 10
floor, slope, outside = ring < 0.95, (ring > 1.05) & (ring < 1.95), ring > 2.05


def mark(*radii):
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(mesh)
    for edge in bm.edges:
        for r in radii:
            if (all(abs(max(abs(v.co.x), abs(v.co.y)) - r) < 0.01 for v in edge.verts)):
                edge.select_set(True)
    bmesh.update_edit_mesh(mesh)
    assert bpy.ops.livebevel.mark() == {"FINISHED"}


def select_face(x, y):
    bpy.context.tool_settings.mesh_select_mode = (False, False, True)
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(mesh)
    target = Vector((x, y))
    min(bm.faces, key=lambda f: (f.calc_center_median().xy - target).length).select_set(True)
    bmesh.update_edit_mesh(mesh)


def show():
    bpy.context.view_layer.update()
    live._tick()
    assert settings.enabled, settings.error
    return bake._read_pixels(bpy.data.images["C_normal_live"])


def rough(px, area):
    """How much the map's noise shows: difference between neighbors."""
    step = np.abs(np.diff(px[:, :, :2], axis=1)).max(axis=2)
    return np.percentile(step[area[:, 1:] & area[:, :-1]], 95)


settings = scene.live_bevel
settings.radius, settings.blend = 0.1, 3.0
bpy.context.tool_settings.mesh_select_mode = (False, True, False)
bpy.ops.object.mode_set(mode="EDIT")
mark(1.0, 2.0)
off = show()
assert rough(off, floor) > 0.1 and rough(off, slope) > 0.1

# --- On: both enclosed areas are clean, the rest is untouched
settings.clean = True
on = show()
assert rough(on, floor) < 0.02, "the floor isn't clean"
assert rough(on, slope) < 0.03, "the slope isn't clean"
assert np.abs(on - off)[ring > 2.8].max() < 2 / 255, "changed outside the loops"
# There it shades exactly like the mesh with hard marked edges would
hard = live.compute(live._cache["geo"], live._cache["base_tex"], settings,
                    live._is_directx(material), props.bake_padding, layers=True)[2]
assert np.abs(on - hard)[ring < 0.8][:, :3].max() < 2 / 255, "the floor should be flat"
assert np.ptp(on[ring < 1.0][:, 0]) > 0.05, "the bevel is missing"
# No step across the outer loop, where the cleaned area ends
middle = on[SIZE // 2, :, :2]
assert np.abs(np.diff(middle, axis=0))[int(SIZE * .69):int(SIZE * .705)].max() < 0.15

# --- A size limit, and overrides for single areas
settings.clean_size = 0.1                                   # floor 4%, slope > 12%
assert rough(show(), floor) < 0.02 and rough(show(), slope) > 0.1, "Max Size is ignored"
select_face(0.5, 0.5)
assert bpy.ops.livebevel.area(action="KEEP") == {"FINISHED"}
assert rough(show(), floor) > 0.1, "Keep Detail is ignored"
select_face(1.5, 0.5)
assert bpy.ops.livebevel.area(action="CLEAN") == {"FINISHED"}
px = show()
assert rough(px, slope) < 0.03 and rough(px, floor) > 0.1, "Clean Area is ignored"
settings.clean = False
assert rough(show(), slope) < 0.03, "Clean Area should work by itself"
for at in ((0.5, 0.5), (1.5, 0.5)):
    select_face(*at)
    bpy.ops.livebevel.area(action="AUTO")
assert np.abs(show() - off).max() < 2 / 255, "Automatic should restore the original"

# --- A loop with a gap encloses nothing
settings.clean, settings.clean_size = True, 1.0
bpy.context.tool_settings.mesh_select_mode = (False, True, False)
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.livebevel.mark(clear=True)
mark(1.0)
bpy.ops.mesh.select_all(action="DESELECT")
bm = bmesh.from_edit_mesh(mesh)
bm.edges.ensure_lookup_table()
layer = bm.edges.layers.float[live.MARK]
next(e for e in bm.edges if e[layer] > 0).select_set(True)
bmesh.update_edit_mesh(mesh)
bpy.ops.livebevel.mark(clear=True)
assert rough(show(), floor) > 0.1, "an open loop was treated as closed"
assert np.array_equal(bake._read_pixels(main), noisy), "the main map was changed"
print("PASS: enclosed areas are cleaned, nothing else")
