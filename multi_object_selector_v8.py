bl_info = {
    "name": "Multi Object Selector",
    "author": "OpenAI",
    "version": (1, 3, 1),
    "blender": (4, 5, 0),
    "location": "3D Viewport > Sidebar > Multi Select",
    "description": "Save multiple named object-selection lists and recall them with one click",
    "category": "Object",
}

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup, UIList


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def ensure_object_mode(context):
    """Return to Object Mode when possible."""
    obj = context.object
    if obj is not None and obj.mode != 'OBJECT':
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except RuntimeError:
            return False
    return True


def object_is_in_view_layer(context, obj):
    """Check whether an object belongs to the current View Layer."""
    return obj is not None and context.view_layer.objects.get(obj.name) is obj


def get_active_selection_list(scene):
    """Return the currently highlighted saved list, if one exists."""
    index = scene.mos_active_list_index
    if 0 <= index < len(scene.mos_lists):
        return scene.mos_lists[index]
    return None


def make_unique_list_name(scene, base="List"):
    """Create a readable name that does not duplicate another list name."""
    existing = {item.name for item in scene.mos_lists}

    number = 1
    while f"{base} {number}" in existing:
        number += 1

    return f"{base} {number}"


def ensure_default_list(scene):
    """Make sure each Scene always has at least one saved selection list."""
    if len(scene.mos_lists) == 0:
        item = scene.mos_lists.add()
        item.name = "List 1"
        scene.mos_active_list_index = 0


def get_selected_view_layer_objects(context):
    """Return objects selected in the current View Layer / 3D Viewport."""
    result = []
    seen = set()

    def append_object(obj):
        if obj is None or obj in seen:
            return
        if not object_is_in_view_layer(context, obj):
            return
        seen.add(obj)
        result.append(obj)

    # Normal Object Mode selection.
    for obj in getattr(context, "selected_objects", ()) or ():
        append_object(obj)

    # Direct scan is more reliable for operators launched from an N panel.
    for obj in context.view_layer.objects:
        try:
            if obj.select_get(view_layer=context.view_layer):
                append_object(obj)
        except (RuntimeError, TypeError):
            try:
                if obj.select_get():
                    append_object(obj)
            except RuntimeError:
                pass

    # Multi-object Edit/Pose Mode participants.
    for attr_name in ("objects_in_mode", "objects_in_mode_unique_data"):
        for obj in getattr(context, attr_name, ()) or ():
            append_object(obj)

    append_object(context.active_object)
    return result


def get_selected_outliner_objects(context):
    """Return Object rows highlighted in any visible Outliner.

    Outliner row selection may be independent from Viewport selection when
    Sync Selection is disabled. ``selected_ids`` is only available while the
    active context is an Outliner, so each visible Outliner is inspected with
    a temporary context override.
    """
    result = []
    seen = set()

    for window in context.window_manager.windows:
        screen = window.screen
        if screen is None:
            continue

        for area in screen.areas:
            if area.type != 'OUTLINER':
                continue

            region = next(
                (region for region in area.regions if region.type == 'WINDOW'),
                None,
            )
            if region is None:
                continue

            try:
                with context.temp_override(window=window, area=area, region=region):
                    selected_ids = tuple(
                        getattr(bpy.context, "selected_ids", ()) or ()
                    )
            except (AttributeError, RuntimeError, TypeError):
                continue

            for data_block in selected_ids:
                if not isinstance(data_block, bpy.types.Object):
                    continue
                if data_block in seen:
                    continue
                if not object_is_in_view_layer(context, data_block):
                    continue

                seen.add(data_block)
                result.append(data_block)

    return result


def get_all_selected_objects(context):
    """Combine Viewport object selection and Outliner blue-row selection."""
    result = []
    seen = set()

    for obj in (
        get_selected_view_layer_objects(context)
        + get_selected_outliner_objects(context)
    ):
        if obj is None or obj in seen:
            continue
        seen.add(obj)
        result.append(obj)

    return result


def select_objects_from_list(context, selection_list, armatures_only=False):
    """Select objects in one saved list.

    Returns ``(selected_objects, skipped_count)``.
    """
    scene = context.scene

    if selection_list is None:
        return [], 0

    if not ensure_object_mode(context):
        return [], 0

    bpy.ops.object.select_all(action='DESELECT')

    selected = []
    skipped = 0

    for item in selection_list.objects:
        obj = item.obj

        if obj is None:
            skipped += 1
            continue

        if armatures_only and obj.type != 'ARMATURE':
            skipped += 1
            continue

        if not object_is_in_view_layer(context, obj):
            skipped += 1
            continue

        if obj.hide_select:
            skipped += 1
            continue

        try:
            hidden = obj.hide_get(view_layer=context.view_layer)
        except TypeError:
            hidden = obj.hide_get()

        if hidden:
            if scene.mos_unhide_on_select:
                try:
                    obj.hide_set(False, view_layer=context.view_layer)
                except TypeError:
                    obj.hide_set(False)
            else:
                skipped += 1
                continue

        try:
            obj.select_set(True, view_layer=context.view_layer)
        except TypeError:
            try:
                obj.select_set(True)
            except RuntimeError:
                skipped += 1
                continue
        except RuntimeError:
            skipped += 1
            continue

        selected.append(obj)

    if selected:
        active_obj = None
        index = selection_list.active_object_index

        if 0 <= index < len(selection_list.objects):
            candidate = selection_list.objects[index].obj
            if candidate in selected:
                active_obj = candidate

        context.view_layer.objects.active = active_obj or selected[0]

    return selected, skipped


# -----------------------------------------------------------------------------
# Stored data
# -----------------------------------------------------------------------------

class MOS_PG_ObjectItem(PropertyGroup):
    obj: PointerProperty(
        name="Object",
        type=bpy.types.Object,
    )


class MOS_PG_SelectionList(PropertyGroup):
    name: StringProperty(
        name="List Name",
        default="List",
    )

    objects: CollectionProperty(type=MOS_PG_ObjectItem)

    active_object_index: IntProperty(
        name="Active Object Index",
        default=0,
        min=0,
    )


# -----------------------------------------------------------------------------
# List operators
# -----------------------------------------------------------------------------

class MOS_OT_AddSelectionList(Operator):
    bl_idname = "mos.add_selection_list"
    bl_label = "Add Selection List"
    bl_description = "Create a new independent object-selection list"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        item = scene.mos_lists.add()
        item.name = make_unique_list_name(scene)
        scene.mos_active_list_index = len(scene.mos_lists) - 1

        self.report({'INFO'}, f'Created "{item.name}"')
        return {'FINISHED'}


class MOS_OT_RemoveSelectionList(Operator):
    bl_idname = "mos.remove_selection_list"
    bl_label = "Remove Selection List"
    bl_description = "Delete the highlighted selection list"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return len(context.scene.mos_lists) > 0

    def execute(self, context):
        scene = context.scene
        index = scene.mos_active_list_index

        if not (0 <= index < len(scene.mos_lists)):
            return {'CANCELLED'}

        old_name = scene.mos_lists[index].name
        scene.mos_lists.remove(index)

        # Keep one usable list available at all times.
        if len(scene.mos_lists) == 0:
            ensure_default_list(scene)
        else:
            scene.mos_active_list_index = min(index, len(scene.mos_lists) - 1)

        self.report({'INFO'}, f'Removed "{old_name}"')
        return {'FINISHED'}


class MOS_OT_DuplicateSelectionList(Operator):
    bl_idname = "mos.duplicate_selection_list"
    bl_label = "Duplicate Selection List"
    bl_description = "Duplicate the highlighted list and all of its saved objects"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return get_active_selection_list(context.scene) is not None

    def execute(self, context):
        scene = context.scene
        source = get_active_selection_list(scene)

        if source is None:
            return {'CANCELLED'}

        duplicate = scene.mos_lists.add()
        duplicate.name = make_unique_list_name(scene, base=source.name)

        for source_item in source.objects:
            new_item = duplicate.objects.add()
            new_item.obj = source_item.obj

        duplicate.active_object_index = min(
            source.active_object_index,
            max(0, len(duplicate.objects) - 1),
        )
        scene.mos_active_list_index = len(scene.mos_lists) - 1

        self.report({'INFO'}, f'Duplicated as "{duplicate.name}"')
        return {'FINISHED'}


# -----------------------------------------------------------------------------
# Object-list operators
# -----------------------------------------------------------------------------

class MOS_OT_AddSelectedObjects(Operator):
    bl_idname = "mos.add_selected_objects"
    bl_label = "Add Selected Objects"
    bl_description = (
        "Add all selected Viewport objects and blue-highlighted Outliner "
        "Object rows to the active list; duplicates are skipped"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return get_active_selection_list(context.scene) is not None

    def execute(self, context):
        scene = context.scene
        selection_list = get_active_selection_list(scene)
        objects_to_add = get_all_selected_objects(context)

        if selection_list is None:
            self.report({'ERROR'}, "No active selection list")
            return {'CANCELLED'}

        if not objects_to_add:
            self.report(
                {'WARNING'},
                "No Viewport objects or Outliner Object rows are selected",
            )
            return {'CANCELLED'}

        existing_objects = {
            item.obj for item in selection_list.objects
            if item.obj is not None
        }

        added = 0
        skipped = 0

        for obj in objects_to_add:
            if obj in existing_objects:
                skipped += 1
                continue

            item = selection_list.objects.add()
            item.obj = obj
            existing_objects.add(obj)
            added += 1

        if not added:
            self.report(
                {'INFO'},
                f'All {skipped} selected object(s) already exist in "{selection_list.name}"',
            )
            return {'CANCELLED'}

        selection_list.active_object_index = len(selection_list.objects) - 1

        message = f'Added {added} object(s) to "{selection_list.name}"'
        if skipped:
            message += f"; skipped {skipped} duplicate(s)"

        self.report({'INFO'}, message)
        return {'FINISHED'}


class MOS_OT_RemoveObject(Operator):
    bl_idname = "mos.remove_object"
    bl_label = "Remove Object"
    bl_description = "Remove the highlighted object from the active list"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        selection_list = get_active_selection_list(context.scene)
        return selection_list is not None and len(selection_list.objects) > 0

    def execute(self, context):
        selection_list = get_active_selection_list(context.scene)
        if selection_list is None:
            return {'CANCELLED'}

        index = selection_list.active_object_index
        if not (0 <= index < len(selection_list.objects)):
            return {'CANCELLED'}

        obj = selection_list.objects[index].obj
        name = obj.name if obj else "Missing Object"
        selection_list.objects.remove(index)

        if selection_list.objects:
            selection_list.active_object_index = min(
                index,
                len(selection_list.objects) - 1,
            )
        else:
            selection_list.active_object_index = 0

        self.report({'INFO'}, f'Removed "{name}" from "{selection_list.name}"')
        return {'FINISHED'}


class MOS_OT_ClearObjects(Operator):
    bl_idname = "mos.clear_objects"
    bl_label = "Clear Active List"
    bl_description = "Remove every saved object from the active list"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        selection_list = get_active_selection_list(context.scene)
        return selection_list is not None and len(selection_list.objects) > 0

    def execute(self, context):
        selection_list = get_active_selection_list(context.scene)
        if selection_list is None:
            return {'CANCELLED'}

        list_name = selection_list.name
        selection_list.objects.clear()
        selection_list.active_object_index = 0
        self.report({'INFO'}, f'Cleared "{list_name}"')
        return {'FINISHED'}


class MOS_OT_SelectSavedObjects(Operator):
    bl_idname = "mos.select_saved_objects"
    bl_label = "Select Active List"
    bl_description = "Deselect other objects and select every valid object in the active list"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        selection_list = get_active_selection_list(context.scene)
        return selection_list is not None and len(selection_list.objects) > 0

    def execute(self, context):
        selection_list = get_active_selection_list(context.scene)
        selected, skipped = select_objects_from_list(context, selection_list)

        if not selected:
            self.report({'ERROR'}, "No listed objects could be selected in this View Layer")
            return {'CANCELLED'}

        message = f'Selected {len(selected)} object(s) from "{selection_list.name}"'
        if skipped:
            message += f"; skipped {skipped} unavailable/hidden/locked object(s)"

        self.report({'WARNING'} if skipped else {'INFO'}, message)
        return {'FINISHED'}


class MOS_OT_SelectRigsAndPose(Operator):
    bl_idname = "mos.select_rigs_and_pose"
    bl_label = "Active List: Rigs + Pose Mode"
    bl_description = "Select armatures in the active list and enter multi-object Pose Mode"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        selection_list = get_active_selection_list(context.scene)
        return (
            selection_list is not None
            and any(
                item.obj and item.obj.type == 'ARMATURE'
                for item in selection_list.objects
            )
        )

    def execute(self, context):
        selection_list = get_active_selection_list(context.scene)
        selected, skipped = select_objects_from_list(
            context,
            selection_list,
            armatures_only=True,
        )

        if not selected:
            self.report({'ERROR'}, "No armatures in the active list could be selected")
            return {'CANCELLED'}

        try:
            bpy.ops.object.mode_set(mode='POSE')
        except RuntimeError as exc:
            self.report({'ERROR'}, f"Could not enter Pose Mode: {exc}")
            return {'CANCELLED'}

        message = f'Pose Mode: {len(selected)} armature(s) from "{selection_list.name}"'
        if skipped:
            message += f"; skipped {skipped} other/unavailable object(s)"

        self.report({'WARNING'} if skipped else {'INFO'}, message)
        return {'FINISHED'}


# -----------------------------------------------------------------------------
# Interface lists
# -----------------------------------------------------------------------------

class MOS_UL_SelectionLists(UIList):
    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_property,
        index,
        flt_flag,
    ):
        layout.prop(
            item,
            "name",
            text="",
            emboss=False,
            icon='PRESET',
        )


class MOS_UL_ObjectList(UIList):
    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_property,
        index,
        flt_flag,
    ):
        obj = item.obj

        if obj is None:
            layout.label(text="Missing Object", icon='ERROR')
            return

        if obj.type == 'ARMATURE':
            item_icon = 'ARMATURE_DATA'
        elif obj.type == 'MESH':
            item_icon = 'MESH_DATA'
        elif obj.type == 'CAMERA':
            item_icon = 'CAMERA_DATA'
        elif obj.type == 'LIGHT':
            item_icon = 'LIGHT_DATA'
        else:
            item_icon = 'OBJECT_DATA'

        layout.prop(
            item,
            "obj",
            text=obj.name,
            emboss=False,
            icon=item_icon,
        )


class MOS_PT_MultiObjectSelector(Panel):
    bl_label = "Multi Object Selector"
    bl_idname = "MOS_PT_multi_object_selector"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Multi Select"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        selection_list = get_active_selection_list(scene)

        # Selection-list manager.
        box = layout.box()
        box.label(text="Selection Lists", icon='PRESET')

        row = box.row()
        row.template_list(
            "MOS_UL_SelectionLists",
            "",
            scene,
            "mos_lists",
            scene,
            "mos_active_list_index",
            rows=3,
        )

        buttons = row.column(align=True)
        buttons.operator("mos.add_selection_list", text="", icon='ADD')
        buttons.operator("mos.remove_selection_list", text="", icon='REMOVE')
        buttons.separator()
        buttons.operator("mos.duplicate_selection_list", text="", icon='DUPLICATE')

        if selection_list is None:
            layout.label(text="No active list", icon='INFO')
            return

        # Objects belonging only to the active list.
        object_box = layout.box()
        object_box.label(
            text=f'Objects in: {selection_list.name}',
            icon='OBJECT_DATA',
        )

        row = object_box.row()
        row.template_list(
            "MOS_UL_ObjectList",
            "",
            selection_list,
            "objects",
            selection_list,
            "active_object_index",
            rows=5,
        )

        buttons = row.column(align=True)
        buttons.operator("mos.add_selected_objects", text="", icon='ADD')
        buttons.operator("mos.remove_object", text="", icon='REMOVE')
        buttons.separator()
        buttons.operator("mos.clear_objects", text="", icon='TRASH')

        object_box.prop(scene, "mos_unhide_on_select")

        col = object_box.column(align=True)
        col.scale_y = 1.25
        col.operator("mos.select_saved_objects", icon='RESTRICT_SELECT_OFF')
        col.operator("mos.select_rigs_and_pose", icon='POSE_HLT')

        viewport_count = len(get_selected_view_layer_objects(context))
        outliner_count = len(get_selected_outliner_objects(context))
        total_count = len(get_all_selected_objects(context))

        status = layout.box()
        status.label(text=f"Will add to this list: {total_count}", icon='ADD')
        status.label(text=f"Viewport selected: {viewport_count}")
        status.label(text=f"Outliner rows: {outliner_count}")
        status.label(text=f"Saved in active list: {len(selection_list.objects)}")

        if context.active_object is not None:
            layout.label(
                text=f"Active object: {context.active_object.name}",
                icon='OBJECT_DATA',
            )
        else:
            layout.label(text="Active object: None", icon='INFO')


# -----------------------------------------------------------------------------
# File-load support
# -----------------------------------------------------------------------------

def mos_initialize_scenes():
    """Initialize Scene properties after Blender leaves restricted add-on setup.

    Blender temporarily exposes ``bpy.data`` as ``_RestrictData`` while a
    legacy add-on is being installed/enabled. Accessing ``bpy.data.scenes``
    directly inside ``register()`` therefore raises an AttributeError. A timer
    runs on the next UI cycle, after normal data access has been restored.
    """
    try:
        scenes = bpy.data.scenes
    except (AttributeError, RuntimeError):
        # Retry shortly if Blender is still in its restricted registration
        # context.
        return 0.1

    for scene in scenes:
        ensure_default_list(scene)

    # Returning None unregisters this one-shot timer.
    return None


@persistent
def mos_load_post(_dummy):
    try:
        scenes = bpy.data.scenes
    except (AttributeError, RuntimeError):
        if not bpy.app.timers.is_registered(mos_initialize_scenes):
            bpy.app.timers.register(mos_initialize_scenes, first_interval=0.1)
        return

    for scene in scenes:
        ensure_default_list(scene)


# -----------------------------------------------------------------------------
# Registration
# -----------------------------------------------------------------------------

classes = (
    MOS_PG_ObjectItem,
    MOS_PG_SelectionList,
    MOS_OT_AddSelectionList,
    MOS_OT_RemoveSelectionList,
    MOS_OT_DuplicateSelectionList,
    MOS_OT_AddSelectedObjects,
    MOS_OT_RemoveObject,
    MOS_OT_ClearObjects,
    MOS_OT_SelectSavedObjects,
    MOS_OT_SelectRigsAndPose,
    MOS_UL_SelectionLists,
    MOS_UL_ObjectList,
    MOS_PT_MultiObjectSelector,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.mos_lists = CollectionProperty(type=MOS_PG_SelectionList)
    bpy.types.Scene.mos_active_list_index = IntProperty(default=0, min=0)
    bpy.types.Scene.mos_unhide_on_select = BoolProperty(
        name="Unhide when selecting",
        description="Unhide saved objects that are hidden in the current View Layer",
        default=False,
    )

    if mos_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(mos_load_post)

    # Do not access bpy.data.scenes here. During Install from Disk Blender can
    # expose bpy.data as _RestrictData until registration has completed.
    if not bpy.app.timers.is_registered(mos_initialize_scenes):
        bpy.app.timers.register(mos_initialize_scenes, first_interval=0.1)


def unregister():
    if bpy.app.timers.is_registered(mos_initialize_scenes):
        bpy.app.timers.unregister(mos_initialize_scenes)

    if mos_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(mos_load_post)

    if hasattr(bpy.types.Scene, "mos_unhide_on_select"):
        del bpy.types.Scene.mos_unhide_on_select
    if hasattr(bpy.types.Scene, "mos_active_list_index"):
        del bpy.types.Scene.mos_active_list_index
    if hasattr(bpy.types.Scene, "mos_lists"):
        del bpy.types.Scene.mos_lists

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
