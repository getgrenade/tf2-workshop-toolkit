"""Run after load_dev_addon.py in a disposable Blender background session.

Bake Selected Bevels must work on edges that are NOT marked sharp, without
changing the low poly. The stamped map is checked end to end: applied to the
smooth low poly, it must shade the cap flat past the bevel and round at the rim.
"""
import bmesh
import bpy
import numpy as np

scene = bpy.context.scene
props = scene.bake_props
props.bake_size, props.bake_size_custom = "CUSTOM", 512
props.bake_aa, props.bake_depth, props.swizzle_y = "NONE", "32", "PLUS"
props.save_external = False
props.bevel_samples, props.bevel_radius = 16, 0.08
props.bevel_cage_extrusion = 0.01
props.bevel_blend = 10
RADIUS, SIZE = 0.5, 512


def pixels(image):
    px = np.empty(SIZE * SIZE * 4, dtype=np.float32)
    image.pixels.foreach_get(px)
    return px.reshape((SIZE, SIZE, 4))


def run(case):
    bpy.ops.mesh.primitive_cylinder_add(vertices=32, radius=RADIUS, depth=1.0)
    low = bpy.context.object
    mat = bpy.data.materials.new("M_" + case)
    mat.use_nodes = True
    low.data.materials.append(mat)
    bpy.ops.object.shade_smooth()
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(island_margin=0.05)
    bpy.ops.object.mode_set(mode="OBJECT")
    if case == "custom_normals":
        low.data.normals_split_custom_set([n.vector[:] for n in low.data.corner_normals])
        assert low.data.has_custom_normals
    elif case == "weighted":
        low.modifiers.new("WN", "WEIGHTED_NORMAL").keep_sharp = False
    assert bpy.ops.bake.tangent_normal() == {"FINISHED"}

    normals = [tuple(n.vector) for n in low.data.corner_normals]
    sharp = [e.use_edge_sharp for e in low.data.edges]
    assert not any(sharp)
    bpy.ops.object.mode_set(mode="EDIT")
    scene.tool_settings.mesh_select_mode = (False, True, False)
    bm = bmesh.from_edit_mesh(low.data)
    for item in (*bm.faces, *bm.edges, *bm.verts):
        item.select = False
    for e in bm.edges:
        if all(v.co.z > 0.4 for v in e.verts):
            e.select_set(True)
    bmesh.update_edit_mesh(low.data)
    assert bpy.ops.bake.selected_bevels() == {"FINISHED"}, case
    bpy.ops.object.mode_set(mode="OBJECT")

    assert [e.use_edge_sharp for e in low.data.edges] == sharp, "low poly was changed"
    assert np.allclose([tuple(n.vector) for n in low.data.corner_normals], normals, atol=1e-5)

    # Bake the final object-space shading normal of the low with the map applied,
    # plus object positions to know where each pixel sits on the cap.
    base = f"{mat.name}_normal"
    weight = pixels(bpy.data.images[base + "_bevel_layer"])[:, :, 3]
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next(n for n in nodes if n.type == "BSDF_PRINCIPLED")
    tex, nmap = nodes.new("ShaderNodeTexImage"), nodes.new("ShaderNodeNormalMap")
    tex.image = bpy.data.images[base + "_bevels"]
    links.new(tex.outputs["Color"], nmap.inputs["Color"])
    links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])
    target = nodes.new("ShaderNodeTexImage")
    nodes.active = target
    out = {}
    scene.render.engine = "CYCLES"
    for kind, options in (("NORMAL", {"normal_space": "OBJECT"}), ("EMIT", {})):
        if kind == "EMIT":  # object position + 1, so nothing is negative
            coords, emit = nodes.new("ShaderNodeTexCoord"), nodes.new("ShaderNodeEmission")
            offset = nodes.new("ShaderNodeVectorMath")
            offset.inputs[1].default_value = (1, 1, 1)
            links.new(coords.outputs["Object"], offset.inputs[0])
            links.new(offset.outputs["Vector"], emit.inputs["Color"])
            output = next(n for n in nodes if n.type == "OUTPUT_MATERIAL")
            links.new(emit.outputs["Emission"], output.inputs["Surface"])
            nodes.active = target
        target.image = bpy.data.images.new(kind, SIZE, SIZE, float_buffer=True)
        target.image.colorspace_settings.name = "Non-Color"
        bpy.ops.object.bake(type=kind, margin=0, use_clear=True, **options)
        out[kind] = pixels(target.image).copy()
    shading = out["NORMAL"][:, :, :3] * 2 - 1
    pos = out["EMIT"][:, :, :3] - 1
    from_rim = RADIUS - np.hypot(pos[:, :, 0], pos[:, :, 1])
    cap = (weight > 0.9) & (pos[:, :, 2] > 0.499)
    flat = cap & (from_rim > 0.1) & (from_rim < 0.14)
    rim = cap & (from_rim > 0.004) & (from_rim < 0.015)
    assert flat.sum() > 50 and rim.sum() > 50, (case, flat.sum(), rim.sum())
    flat_z, rim_z = shading[flat][:, 2].mean(), shading[rim][:, 2].mean()
    print(f"{case}: past the bevel z={flat_z:.3f}, at the rim z={rim_z:.3f}")
    assert flat_z > 0.99, f"{case}: cap should shade flat past the bevel"
    assert 0.6 < rim_z < 0.95, f"{case}: rim should be rounded"
    scene.render.engine = "BLENDER_EEVEE"
    bpy.data.objects.remove(low)


for case in ("smooth", "custom_normals", "weighted"):
    run(case)
print("PASS: smooth edges get bevels, low poly unchanged, map matches its smooth shading")
