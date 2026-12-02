# -*- coding: utf-8 -*-
"""Create the safe room model from SAFE_ROOM.rte (runs safe_room.py next to this button).

The template is looked for in a "templates" folder beside the extension, then in the
last location you picked. Shift-click to pick a different template.
"""
__title__ = "Create\nSafe Room"
__context__ = "zero-doc"   # available even when no model is open

import os

from pyrevit import forms, script

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "safe_room.py")
TEMPLATE_NAME = "SAFE_ROOM.rte"
SHIFT = globals().get("__shiftclick__", False)

cfg = script.get_config("AMA_SafeRoom")


def find_extension_dir(path):
    while path and not path.lower().endswith(".extension"):
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    return path


def default_template():
    ext_dir = find_extension_dir(HERE)
    if ext_dir:
        candidate = os.path.join(os.path.dirname(ext_dir), "templates", TEMPLATE_NAME)
        if os.path.exists(candidate):
            return candidate
    return None


# --- template ---------------------------------------------------------------
template = cfg.get_option("template", "")
if SHIFT or not (template and os.path.exists(template)):
    template = None if SHIFT else default_template()
    if not template:
        template = forms.pick_file(file_ext="rte",
                                   title="Pick the {} template".format(TEMPLATE_NAME))
        if not template:
            script.exit()
    cfg.set_option("template", template)
    script.save_config()

# --- where to save the new model --------------------------------------------
out_dir = cfg.get_option("output_dir", "")
if not (out_dir and os.path.isdir(out_dir)):
    out_dir = os.path.join(os.path.expanduser("~"), "Documents")
output = forms.save_file(file_ext="rvt", default_name="Safe Room", init_dir=out_dir,
                         title="Save the new safe room model as")
if not output:
    script.exit()
cfg.set_option("output_dir", os.path.dirname(output))
script.save_config()

# --- run the generator ------------------------------------------------------
exec(open(SCRIPT).read(), {
    "__file__": SCRIPT,
    "__revit__": __revit__,  # noqa: F821
    "__name__": "__main__",
    "SAFE_ROOM_TEMPLATE": template,
    "SAFE_ROOM_OUTPUT": output,
})
