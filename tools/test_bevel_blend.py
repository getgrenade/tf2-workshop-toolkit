"""Run after load_dev_addon.py in a disposable Blender background session.

The bevel wins within its radius whatever the main normal map shows there, the
map's details return after it without a step, repeated and separate stamps get along, and the
stamps come back unchanged from a saved .blend.
"""
import importlib
from pathlib import Path
import tempfile

import bmesh
import bpy
import numpy as np

bake = importlib.import_module("tf2-workshop-toolkit.bake_tools")
rng = np.random.default_rng(0)

# --- Composition on synthetic data: edge at the left, bevel 20 px wide --- #
H, W = 128, 256
x = np.tile(np.arange(W), (H, 1)).astype(np.float32)


def tilt(angle):
    """Image of normals leaning along X by angle (radians), as colors."""
    n = np.dstack((np.sin(angle), np.zeros_like(angle), np.cos(angle)))
    return np.dstack((n * 0.5 + 0.5, np.ones_like(angle))).astype(np.float32)


hard = -0.7 * np.clip(1 - x / W, 0, 1)                  # sharp, in smooth space
beveled = hard + 0.7 * np.clip(1 - x / 20, 0, 1)
ease = np.clip((x - 25) / 180, 0, 1)
lay, ref = tilt(beveled), tilt(hard)
lay[:, :, 3] = 1 - ease * ease * (3 - 2 * ease)
ref[:, :, 3] = lay[:, :, 3] * 20 / (20 + x)
detail = 0.15 * np.sin(x * 0.5)


def angle(px):
    n = px[:, :, :3] * 2 - 1
    return np.arctan2(n[:, :, 0], n[:, :, 2])


# Whatever the main map shows near the edge, the bevel wins within its radius
bases = {
    "crisp": hard + detail,
    "self bake": detail,
    "wide rounded edge": hard + 0.7 * np.clip(1 - x / 60, 0, 1) + detail,
    "busy": hard + 4 * detail,
    "already beveled": beveled,
}
for name, base in bases.items():
    result = angle(bake._compose_bevels(tilt(base), lay, ref))
    assert np.abs(result - beveled)[:, :20].max() < 0.02, f"{name}: bevel is drowned out"
    assert np.abs(np.diff(result, axis=1)).max() < np.abs(np.diff(base, axis=1)).max() + 0.06, f"{name}: visible step"
    if name != "self bake":
        error = np.abs(result - base)[:, 90:].max()
        assert error < 0.06, f"{name}: changed far from the bevel by {error}"
smooth = angle(bake._compose_bevels(tilt(detail), lay, ref))
assert np.abs(smooth - detail)[:, -20:].max() < 0.02

# --- Real stamps --- #
scene, props = bpy.context.scene, bpy.context.scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 256
props.save_external, props.bevel_radius, props.bevel_samples = False, 0.08, 16
bpy.ops.mesh.primitive_cylinder_add(vertices=24, radius=0.5, depth=1.0)
low = bpy.context.object
low.data.materials.append(bpy.data.materials.new("M"))
bpy.ops.object.shade_smooth()
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.05)
bpy.ops.object.mode_set(mode="OBJECT")
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}


def stamp(side):
    bpy.ops.object.mode_set(mode="EDIT")
    scene.tool_settings.mesh_select_mode = (False, True, False)
    bm = bmesh.from_edit_mesh(low.data)
    for item in (*bm.faces, *bm.edges, *bm.verts):
        item.select = False
    for e in bm.edges:
        if all(v.co.z * side > 0.4 for v in e.verts):
            e.select_set(True)
    bmesh.update_edit_mesh(low.data)
    assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
    bpy.ops.object.mode_set(mode="OBJECT")
    return bake._read_pixels(bpy.data.images["M_normal_bevels"])


def normals(px):
    return bake._unit(px[:, :, :3] * 2 - 1)


top = stamp(1)
priority = bake._read_pixels(bpy.data.images["M_normal_bevel_ref"])[:, :, 3]
again = stamp(1)
error = np.linalg.norm(normals(again) - normals(top), axis=2)
assert np.percentile(error, 99) < 0.1, ("stamping twice should not add up", np.percentile(error, 99))
both = stamp(-1)
rim = priority > 0.9
error = np.linalg.norm(normals(both) - normals(again), axis=2)[rim]
assert rim.sum() > 50 and np.percentile(error, 95) < 0.1, "second stamp damaged the first"
assert bpy.ops.bake.undo_bevel_stamp() == {"FINISHED"}
assert np.allclose(bake._read_pixels(bpy.data.images["M_normal_bevels"]), again, atol=2 / 255)

props.bake_aa = "2X"
supersampled = stamp(1)
assert supersampled.shape == top.shape
error = np.linalg.norm(normals(supersampled) - normals(top), axis=2)
assert np.percentile(error, 95) < 0.15, np.percentile(error, 95)

# --- Stamps survive saving and reopening --- #
names = ("M_normal_bevel_layer", "M_normal_bevel_ref")
before = [bake._read_pixels(bpy.data.images[n]) for n in names]
with tempfile.TemporaryDirectory(prefix="tf2_bevel_blend_", ignore_cleanup_errors=True) as directory:
    path = str(Path(directory) / "blend.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    for name, old in zip(names, before):
        new = bake._read_pixels(bpy.data.images[name])
        assert np.abs(new - old).max() < 0.005, (name, np.abs(new - old).max())
    bpy.ops.wm.read_homefile(use_factory_startup=True)

print("PASS: bevel wins in its radius, details return, no step, repeat and separate stamps, AA, reopen")
