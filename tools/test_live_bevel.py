"""Run after load_dev_addon.py in a disposable Blender background session.

Needs a graphics card. Live bevels must match the Cycles Bevel shader and the
CPU blending, leave the mesh and main map alone, and survive save and reopen.
"""
import importlib
import os
import tempfile

import bmesh
import bpy
import gpu
import numpy as np

gpu.init()
bake = importlib.import_module("tf2-workshop-toolkit.bake_tools")
live = importlib.import_module("tf2-workshop-toolkit.live_bevel")


def normals(px):
    return bake._unit(px[..., :3] * 2 - 1)


def angle(a, b):
    return np.degrees(2 * np.arcsin(np.clip(np.linalg.norm(a - b, axis=-1) / 2, 0, 1)))


def select(mesh, rule):
    bpy.context.tool_settings.mesh_select_mode = (False, True, False)
    bm = bmesh.from_edit_mesh(mesh)
    for item in (*bm.faces, *bm.edges, *bm.verts):
        item.select = False
    for edge in bm.edges:
        if rule(edge):
            edge.select_set(True)
    bmesh.update_edit_mesh(mesh)


def pixels(name):
    return bake._read_pixels(bpy.data.images[name])


# A smooth-shaded, stretched cube: edges meet in corners, none are sharp.
scene, props = bpy.context.scene, bpy.context.scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 512
props.save_external = False
bpy.ops.mesh.primitive_cube_add(size=1)
low = bpy.context.object
low.scale = (1.5, 1.0, 1.0)
low.rotation_euler = (0.3, 0.2, 0.5)
mesh, material = low.data, bpy.data.materials.new("L")
mesh.materials.append(material)
material.use_nodes = True
bpy.ops.object.shade_smooth()
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(island_margin=0.05)
select(mesh, lambda edge: True)
settings = scene.live_bevel
settings.radius = 0.15
nodes = len(material.node_tree.nodes)

# --- Without a normal map: start, and leave no trace when stopped
assert bpy.ops.livebevel.mark() == {"FINISHED"}
assert settings.enabled and not settings.error
image = bpy.data.images["L_normal_live"]
assert live.normal_texture(material).image == image
assert pixels("L_normal_live").std() > 0.05, "nothing was beveled"
assert not any(edge.use_edge_sharp for edge in low.data.edges), "the mesh was changed"
bpy.ops.livebevel.toggle()
assert len(material.node_tree.nodes) == nodes, "preview nodes were left behind"

# --- With a normal map: compare against Cycles and the CPU blending
bpy.ops.object.mode_set(mode="OBJECT")
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
before = pixels("L_normal")
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.livebevel.toggle()
scene.view_layers[0].update()
out, bevel, hard = live.compute(
    live._cache["geo"], live._cache["base_tex"], settings,
    live._is_directx(material), props.bake_padding, layers=True)
assert np.abs(bake._compose_bevels(before, bevel, hard) - out).max() < 2 / 255, "GPU blending is off"
assert np.abs(out - pixels("L_normal_live")).max() < 2 / 255

props.bevel_radius, props.bevel_samples = settings.radius, 32
props.bevel_cover, props.bevel_blend = settings.cover, settings.blend
# On a stretched object, rays from a larger cage land beside their target.
props.bevel_cage_extrusion = 0.0005
assert bpy.ops.livebevel.select() == {"FINISHED"}
assert bpy.ops.bake.selected_bevels() == {"FINISHED"}
cycles, flat = pixels("L_normal_bevel_layer"), pixels("L_normal_bevel_ref")
both = (cycles[..., 3] > 0.01) & (bevel[..., 3] > 0.01)
core = both & (angle(normals(cycles), normals(flat)) > 2)
error = angle(normals(cycles), normals(bevel))[core]
print(f"against Cycles: mean {error.mean():.2f}, 95% {np.percentile(error, 95):.2f} degrees")
assert core.sum() > 5000 and error.mean() < 1.5 and np.percentile(error, 95) < 4
assert np.array_equal(before, pixels("L_normal")), "the main map was changed"

# --- Settings, marks and mesh edits reach the preview
def changed(action):
    old = pixels("L_normal_live")
    action()
    bpy.context.view_layer.update()
    live._tick()
    assert settings.enabled, settings.error
    return np.abs(pixels("L_normal_live") - old).max() > 0.05


assert changed(lambda: setattr(settings, "radius", 0.05)), "Radius had no effect"
assert changed(lambda: setattr(settings, "strength", 0.3)), "Strength had no effect"
settings.strength = 1.0
live._tick()
select(mesh, lambda edge: edge.index < 3)
assert changed(lambda: bpy.ops.livebevel.mark(size=3.0)), "Size had no effect"
assert sorted(live._cache["geo"]["marks"])[-4:] == [1, 3, 3, 3]
assert changed(lambda: bpy.ops.livebevel.mark(clear=True)), "Clear had no effect"
assert len(live._cache["geo"]["marks"]) == 9
assert not changed(lambda: live.request("geometry")), "nothing should have changed"

# --- A new main bake neither contains the preview nor ends it
settings.radius = 0.15
live._tick()
bpy.ops.object.mode_set(mode="OBJECT")
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
live._tick()
assert np.abs(pixels("L_normal") - before).max() < 2 / 255, "the preview was baked in"
assert live.normal_texture(material).image.name == "L_normal_live"

# --- Save to disk, reopen
with tempfile.TemporaryDirectory() as directory:
    path = os.path.join(directory, "live.blend")
    props.save_external = True
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.bake.tangent_normal()
    live._tick()
    assert bpy.ops.livebevel.bake() == {"FINISHED"}
    assert os.path.isfile(os.path.join(directory, "bakes", "L_normal_live.tga"))
    shown = pixels("L_normal_live")
    bpy.ops.wm.save_mainfile()
    bpy.ops.wm.open_mainfile(filepath=path)
    assert "L_normal" in bpy.data.images, "the main map was lost on save"
    settings, material = bpy.context.scene.live_bevel, bpy.data.materials["L"]
    assert np.abs(pixels("L_normal_live") - shown).max() < 2 / 255, "preview lost on reopen"
    assert settings.enabled
    live._tick()
    assert np.abs(pixels("L_normal_live") - shown).max() < 2 / 255
    assert bpy.ops.livebevel.toggle() == {"FINISHED"}
    assert live.normal_texture(material).image.name == "L_normal"
    bpy.ops.wm.read_homefile(use_empty=True)
print("PASS: live bevels match Cycles, update, save and reopen")
