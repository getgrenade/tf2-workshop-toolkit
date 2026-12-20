"""Check that source edits reach a running Blender without reinstalling.

Run on its own (NOT after load_dev_addon.py) in a disposable session:
    blender -b --factory-startup --python-exit-code 1 --python tools/test_dev_reload.py

Relaunches Blender with a temporary user folder holding a copy of the add-on,
so neither the repository nor the real Blender configuration is touched.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import addon_utils
import bpy

NAME = "tf2-workshop-toolkit"
repo = Path(__file__).resolve().parents[1]
MARKER = "TF2_RELOAD_TEST"
if MARKER not in os.environ:
    with tempfile.TemporaryDirectory(prefix="tf2_reload_test_") as directory:
        shutil.copytree(repo / NAME, Path(directory, "scripts", "addons", NAME),
                        ignore=shutil.ignore_patterns("__pycache__"))
        result = subprocess.run(
            [bpy.app.binary_path, "-b", "--factory-startup", "--python-exit-code", "1",
             "--python", __file__],
            env={**os.environ, MARKER: "1", "BLENDER_USER_RESOURCES": directory})
    sys.exit(result.returncode)

addon = Path(os.environ["BLENDER_USER_RESOURCES"], "scripts", "addons", NAME)
failures = []


def label():
    cls = getattr(bpy.types, "BAKE_PT_Main", None)
    return cls.bl_label if cls else None


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name, detail)
    if not ok:
        failures.append(name)


def write_bake(source):
    (addon / "bake_tools.py").write_text(source, encoding="utf-8")


def relabel(text):
    # Labels differ in length, so a cached .pyc can never look current.
    write_bake(original.replace('"Bake Tools"', f'"{text}"'))


def reload_scripts():
    """What F3 > Reload Scripts runs."""
    try:
        bpy.utils.load_scripts(reload_scripts=True)
    except Exception as error:
        print("Reload Scripts itself raised:", repr(error))
        return False
    return True


def keymap_count():
    keyconfig = bpy.context.window_manager.keyconfigs.addon
    km = keyconfig.keymaps.get("3D View") if keyconfig else None
    return sum(i.idname in {"utility.toggle_pose_state", "wm.call_menu_pie"}
               for i in km.keymap_items) if km else 0


original = (addon / "bake_tools.py").read_text(encoding="utf-8")
module = addon_utils.enable(NAME, default_set=True)
assert module and Path(module.__file__).parent == addon, module
scene = bpy.context.scene
scene.bake_props.bevel_radius = 0.25
item = scene.tf2_assets.add()
item.name = "keep_me"
keys = keymap_count()

bpy.context.window_manager.keyconfigs.update()
user_item = next(i for i in bpy.context.window_manager.keyconfigs.user.keymaps["3D View"].keymap_items
                 if i.idname == "utility.toggle_pose_state")
user_item.type = "F7"
bpy.context.window_manager.keyconfigs.update()  # the UI loop does this after an edit

relabel("Edit 1")
check("Reload Scripts runs", reload_scripts())
check("Reload Scripts picks up a submodule edit", label() == "Edit 1", label())
check("scene settings survive", abs(scene.bake_props.bevel_radius - 0.25) < 1e-6
      and scene.tf2_assets[0].name == "keep_me")
bpy.context.window_manager.keyconfigs.update()
remapped = [i.type for i in bpy.context.window_manager.keyconfigs.user.keymaps["3D View"].keymap_items
            if i.idname == "utility.toggle_pose_state"]
check("a remapped hotkey survives", remapped == ["F7"], remapped)
check("hotkeys are not duplicated", keymap_count() == keys, (keys, keymap_count()))

relabel("Edit 2 tick")
addon_utils.disable(NAME)
addon_utils.enable(NAME)
check("unticking and ticking picks up a submodule edit", label() == "Edit 2 tick", label())

write_bake(original + "\ndef broken(:\n")
check("a syntax error does not abort Reload Scripts", reload_scripts())
relabel("Edit 3 after syntax")
reload_scripts()
check("recovers once a syntax error is fixed", label() == "Edit 3 after syntax", label())

write_bake(original.replace("def register():", "def register():\n    raise RuntimeError('intentional')"))
reload_scripts()
check("a failed register leaves nothing half-registered",
      getattr(bpy.types, "TF2_PT_MainPanel", None) is None
      and not hasattr(bpy.types.Scene, "weight_soft_radius"))
relabel("Edit 4 after register")
reload_scripts()
check("recovers once a register error is fixed", label() == "Edit 4 after register", label())
check("hotkeys still not duplicated", keymap_count() == keys, (keys, keymap_count()))

addon_utils.disable(NAME)
check("disabling removes everything", label() is None and keymap_count() == 0
      and not hasattr(bpy.types.Scene, "tf2_assets"))

if failures:
    raise SystemExit("FAILED: " + "; ".join(failures))
print("PASS: submodule edits via Reload Scripts and re-ticking, kept scene data, "
      "recovery from syntax and register errors, no leftovers")
