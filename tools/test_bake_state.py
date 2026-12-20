"""Run after load_dev_addon.py in a disposable Blender background session.

Checks that baking leaves the scene as it found it: Edit Mode, hidden objects,
render engine after a failure, and material nodes when the image is replaced.
"""
import importlib

import bpy

bake_tools = importlib.import_module("tf2-workshop-toolkit.bake_tools")
scene = bpy.context.scene
props = scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 64
props.bake_aa = "2X"
props.save_external = False

bpy.ops.tf2.initialize_asset(asset_name="state")
bpy.ops.mesh.primitive_cube_add()
low = bpy.context.object
low.name = "state_low"
low.data.materials.append(bpy.data.materials["A_state"])
lod0 = bpy.data.collections["state_lod0"]
for coll in list(low.users_collection):
    coll.objects.unlink(low)
lod0.objects.link(low)
bpy.context.view_layer.objects.active = low
low.select_set(True)
engine = scene.render.engine

# Baking from Edit Mode works and returns there
bpy.ops.object.mode_set(mode="EDIT")
assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
assert low.mode == "EDIT" and scene.render.engine == engine
assert bpy.ops.tf2.bake_asset_normal(asset_name="state") == {"FINISHED"}
assert low.mode == "EDIT"
bpy.ops.object.mode_set(mode="OBJECT")

# Re-baking replaces the image (AA, bit depth) but materials keep showing it
node = next(n for n in low.data.materials[0].node_tree.nodes if n.label == "_asset_normal_tex")
for depth in ("8", "32", "8"):
    props.bake_depth = depth
    assert bpy.ops.bake.tangent_normal() == {"FINISHED"}
    image = bpy.data.images["A_state_normal"]
    assert node.image == image, (depth, node.image)
    assert image.is_float == (depth == "32") and tuple(image.size) == (64, 64)
    assert bpy.data.images.get("A_state_normal.001") is None

# Objects hidden with H stay hidden, also inside a hidden collection
low.hide_set(True)
for hidden in (False, True):
    lod0.hide_viewport = hidden
    assert bpy.ops.tf2.bake_asset_normal(asset_name="state") == {"FINISHED"}
    assert lod0.hide_viewport == hidden
    lod0.hide_viewport = False
    bpy.context.view_layer.update()
    assert low.hide_get(), hidden
low.hide_set(False)
low.select_set(True)
bpy.context.view_layer.objects.active = low

# A failing bake restores the engine and removes its temporary nodes
original = bake_tools._flip_green
bake_tools._flip_green = lambda image: 1 / 0
try:
    bpy.ops.bake.tangent_normal()
    raise AssertionError("expected the bake to fail")
except RuntimeError as error:
    assert "ZeroDivisionError" in str(error), error
finally:
    bake_tools._flip_green = original
assert scene.render.engine == engine
assert not any(n.label == bake_tools.BAKE_NODE_LABEL
               for n in low.data.materials[0].node_tree.nodes)

print("PASS: Edit Mode, replaced images, hidden objects and failure cleanup")
