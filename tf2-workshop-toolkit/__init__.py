bl_info = {
    "name": "Workshop Toolkit",
    "author": "GetGrenade",
    "version": (1, 4, 0),
    "blender": (5, 0, 0),
    "location": "View3D > Sidebar > WS Toolkit",
    "description": "Shortcuts and panels for easier tf2 cosmetic pipeline",
    "category": "Workflow",
}

import importlib
import sys
import traceback

import bpy

# Registration order; unregistered in reverse.
_MODULE_NAMES = (
    "asset_manager",
    "material_manager",
    "utility",
    "weight_experimental",
    "weight_radius",
    "weight_tools",
    "bake_tools",
    "live_bevel",
    "preferences",
    "workflow_ui",
)
_registered = []


def _import_modules():
    """Import every submodule from disk, discarding copies loaded earlier.

    Blender only notices changes to this file, so without this, edits to the
    other files would be missed when the add-on is re-ticked or recovers from
    an error. Doing it inside register() also means a broken submodule only
    fails this add-on instead of aborting Reload Scripts for all of them.
    """
    prefix = __name__ + "."
    for full_name in [name for name in sys.modules if name.startswith(prefix)]:
        del sys.modules[full_name]
        globals().pop(full_name[len(prefix):], None)
    importlib.invalidate_caches()
    return [importlib.import_module(prefix + name) for name in _MODULE_NAMES]

# ============================================================ #
#                   CORE REGISTRATION                          #
# ============================================================ #

addon_keymaps = []

def register():
    modules = _import_modules()
    try:
        for module in modules:
            try:
                module.register()
            except Exception:
                _unregister_classes(module)
                raise
            _registered.append(module)
        _register_properties()
        _register_keymaps()
    except Exception:
        # Blender never calls unregister() after a failed register().
        unregister()
        raise


def _register_properties():
    asset_manager = sys.modules[__name__ + ".asset_manager"]
    material_manager = sys.modules[__name__ + ".material_manager"]

    # --- Scene Properties ---
    bpy.types.Scene.tf2_assets = bpy.props.CollectionProperty(
        type=asset_manager.TF2AssetItem
    )
    bpy.types.Scene.tf2_pose_state = bpy.props.BoolProperty(default=True)
    bpy.types.Scene.pro_mat_props = bpy.props.PointerProperty(
        type=material_manager.PRO_MAT_Props
    )
    bpy.types.Scene.weight_smooth_iterations = bpy.props.IntProperty(
        name="Smooths",
        description="Number of times to loop the smooth algorithm before limiting/normalizing",
        default=5,
        min=1,
        max=50,
    )
    bpy.types.Scene.weight_target_bone = bpy.props.StringProperty(
        name="Target Bone",
        description="Target bone for Assign Selected Weight and Assign All to Target Bone",
        default="bip_head",
    )


def _register_keymaps():
    wm = bpy.context.window_manager
    if wm.keyconfigs.addon:
        km = wm.keyconfigs.addon.keymaps.new(name="3D View", space_type="VIEW_3D")

        kmi = km.keymap_items.new("utility.toggle_pose_state", type="F4", value="PRESS")
        addon_keymaps.append((km, kmi))

        kmi_pie = km.keymap_items.new("wm.call_menu_pie", type="Q", value="PRESS", shift=True)
        kmi_pie.properties.name = "WEIGHT_MT_pie_menu"
        addon_keymaps.append((km, kmi_pie))

        print("Workshop Toolkit: Keymaps registered.")


def _unregister_classes(module):
    """Remove whichever of a module's classes did get registered."""
    for cls in reversed(getattr(module, "classes", ())):
        if cls.is_registered:
            bpy.utils.unregister_class(cls)


def unregister():
    for km, kmi in addon_keymaps:
        km.keymap_items.remove(kmi)
    addon_keymaps.clear()

    for name in (
        "tf2_assets",
        "tf2_pose_state",
        "pro_mat_props",
        "weight_smooth_iterations",
        "weight_target_bone",
    ):
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)

    while _registered:
        module = _registered.pop()
        try:
            module.unregister()
        except Exception:
            traceback.print_exc()
            _unregister_classes(module)


if __name__ == "__main__":
    register()
