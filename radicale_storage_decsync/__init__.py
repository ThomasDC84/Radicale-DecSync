#!/usr/bin/env python3

import contextlib
import json
import os
import vobject

from radicale import log
from radicale import pathutils
from radicale import item as radicale_item
import radicale.storage.multifilesystem as storage
from libdecsync import Decsync

def _get_attributes_from_path(path):
    attributes = pathutils.strip_path(path).split("/")
    if not attributes[0]:
        attributes.pop()
    return attributes

class CollectionHrefMappingsMixin:
    def load_hrefs(self, sync_type):
        if sync_type == "contacts":
            self._suffix = ".vcf"
        else:
            self._suffix = ".ics"

        self._hrefs_path = os.path.join(
            self._filesystem_path, ".Radicale.hrefs"
        )

        try:
            with open(self._hrefs_path, encoding="utf-8") as f:
                self._hrefs = json.load(f)
        except FileNotFoundError:
            self._hrefs = {}
        except json.JSONDecodeError:
            log.logger.error(
                "radicale_storage_decsync: invalid JSON in %s",
                self._hrefs_path,
                exc_info=True,
            )
            raise
        except OSError:
            log.logger.error(
                "radicale_storage_decsync: cannot read %s",
                self._hrefs_path,
                exc_info=True,
            )
            raise

        # Validazione del contenuto caricato
        if not isinstance(self._hrefs, dict):
            raise ValueError(
                "Invalid href mapping format in " + self._hrefs_path
            )

        for uid, href in self._hrefs.items():
            if not isinstance(uid, str) or not isinstance(href, str):
                raise ValueError(
                    "Invalid UID/href entry in " + self._hrefs_path
                )
            if not uid or not href:
                raise ValueError(
                    "Empty UID/href entry in " + self._hrefs_path
                )

        self._uids = {href: uid for uid, href in self._hrefs.items()}


    def get_href(self, uid):
        return self._hrefs.get(uid, uid + self._suffix)

    def set_href(self, uid, href):
        old_href = self._hrefs.get(uid)
        if href == old_href:
            return

        updated_hrefs = self._hrefs.copy()
        updated_hrefs[uid] = href
        with self._atomic_write(self._hrefs_path, "w") as f:
            json.dump(updated_hrefs, f)

        self._hrefs = updated_hrefs
        self._uids = {mapped_href: mapped_uid
                      for mapped_uid, mapped_href in updated_hrefs.items()}

    def get_uid(self, href):
        return self._uids.get(href, href[:-len(self._suffix)])

class Collection(storage.Collection, CollectionHrefMappingsMixin):
    def __init__(self, storage_, path, filesystem_path=None):
        super().__init__(storage_, path, filesystem_path=filesystem_path)
        attributes = _get_attributes_from_path(path)
        if len(attributes) == 2:
            decsync_dir = self._storage.decsync_dir
            sync_type = attributes[1].split("-")[0]
            if sync_type not in ["contacts", "calendars", "tasks", "memos"]:
                raise RuntimeError("Unknown sync type " + sync_type)
            collection = attributes[1][len(sync_type)+1:]
            own_app_id = Decsync.get_app_id("Radicale")
            self.decsync = Decsync(decsync_dir, sync_type, collection, own_app_id)

            def info_listener(path, datetime, key, value, extra):
                try:
                    if key == "name":
                        extra._set_meta_key("D:displayname", value, update_decsync=False)
                    elif key == "deleted":
                        if value:
                            extra.delete(update_decsync=False)
                    elif key == "color":
                        extra._set_meta_key("ICAL:calendar-color", value, update_decsync=False)
                    else:
                        raise ValueError("Unknown info key " + key)
                except Exception:
                    # Exceptions raised here cross back into the native
                    # libdecsync callback and are swallowed silently there,
                    # so log loudly before re-raising or this failure is
                    # invisible and the info entry is retried forever.
                    log.logger.error(
                        "radicale_storage_decsync: failed to process info "
                        "entry (sync_type=%r, path=%r, key=%r)",
                        sync_type, path, key, exc_info=True)
                    raise
            self.decsync.add_listener(["info"], info_listener)

            def resources_listener(path, datetime, key, value, extra):
                try:
                    if len(path) != 1:
                        raise ValueError("Invalid path " + str(path))
                    uid = path[0]
                    href = extra.get_href(uid)
                    if value is None:
                        if extra._get(href) is not None:
                            extra.delete(href, update_decsync=False)
                    else:
                        vobject_item = vobject.readOne(value)
                        if sync_type == "contacts":
                            tag = "VADDRESSBOOK"
                        else:
                            tag = "VCALENDAR"
                        max_vevent_rrule_occurrence = extra._storage.configuration.get(
                            "server", "max_vevent_rrule_occurrence")
                        radicale_item.check_and_sanitize_items(
                            [vobject_item], max_vevent_rrule_occurrence, tag=tag)
                        item = radicale_item.Item(collection=extra, vobject_item=vobject_item, uid=uid)
                        expected_component = {
                            "calendars": "VEVENT",
                            "tasks": "VTODO",
                            "memos": "VJOURNAL",
                        }.get(sync_type)
                        if (expected_component is not None
                                and item.component_name != expected_component):
                            raise ValueError(
                                "Component %s is not supported by %s collection" %
                                (item.component_name, sync_type))
                        item.prepare()
                        extra.upload(href, item, update_decsync=False)
                except Exception:
                    # Same reasoning as info_listener above: without this,
                    # a failed import (e.g. an incompatible Radicale/plugin
                    # version) never shows up in any log and just silently
                    # keeps missing from storage on every retry.
                    log.logger.error(
                        "radicale_storage_decsync: failed to import resource "
                        "entry (sync_type=%r, path=%r)",
                        sync_type, path, exc_info=True)
                    raise
            self.decsync.add_listener(["resources"], resources_listener)

            self.load_hrefs(sync_type)


    def upload(self, href, orig_item, update_decsync=True):
        update_decsync = update_decsync and hasattr(self, "decsync")

        if self.get_meta("tag") == "VCALENDAR":
            supported = (
                self.get_meta("C:supported-calendar-component-set")
                or "VEVENT,VTODO,VJOURNAL"
            )
            supported = [component.strip() for component in supported.split(",")]
            if orig_item.component_name not in supported:
                raise RuntimeError(
                    "Component %s is not supported by this collection." %
                    orig_item.component_name)

        if update_decsync:
            # Normalize before saving, so that the same version
            # of the object is used by Radicale and DecSync.
            for component in orig_item.vobject_item.getChildren():
                component_value = getattr(component, "value", None)
                if isinstance(component_value, (list, tuple)):
                    component.value = ";".join(str(x) for x in component_value)

        try:
            result = super().upload(href, orig_item)
        except Exception:
            log.logger.error(
                "radicale_storage_decsync: failed to store resource "
                "(path=%r, href=%r)",
                self.path, href, exc_info=True)
            raise

        if isinstance(result, tuple):
            item = next((x for x in result if hasattr(x, "uid")), result[1])
            old_item = result[1]
        else:
            item = result
            old_item = None

        if update_decsync:
            old_href = self._hrefs.get(item.uid)
            try:
                self.set_href(item.uid, href)
                self.decsync.set_entry(
                    ["resources", item.uid],
                    None,
                    item.serialize()
                )
            except Exception:
                log.logger.error(
                    "radicale_storage_decsync: failed to export resource "
                    "(path=%r, href=%r, uid=%r)",
                    self.path, href, item.uid, exc_info=True)
                try:
                    if old_href is None:
                        if item.uid in self._hrefs:
                            updated_hrefs = self._hrefs.copy()
                            del updated_hrefs[item.uid]
                            with self._atomic_write(self._hrefs_path, "w") as f:
                                json.dump(updated_hrefs, f)
                            self._hrefs = updated_hrefs
                            self._uids = {
                                mapped_href: mapped_uid
                                for mapped_uid, mapped_href in updated_hrefs.items()
                            }
                    elif self._hrefs.get(item.uid) != old_href:
                        self.set_href(item.uid, old_href)
                except Exception:
                    log.logger.error(
                        "radicale_storage_decsync: failed to restore href "
                        "mapping after export failure (path=%r, uid=%r)",
                        self.path, item.uid, exc_info=True)
                try:
                    if old_item is None:
                        super().delete(href)
                    else:
                        super().upload(href, old_item)
                except Exception:
                    log.logger.error(
                        "radicale_storage_decsync: failed to restore local "
                        "resource after export failure (path=%r, href=%r)",
                        self.path, href, exc_info=True)
                raise

        return result

    def delete(self, href=None, update_decsync=True):
        has_decsync = hasattr(self, "decsync")

        try:
            uid = self.get_uid(href) if href is not None else None
            if href is None:
                if update_decsync and has_decsync:
                    self.decsync.set_entry(["info"], "deleted", True)
            elif update_decsync and has_decsync:
                self.decsync.set_entry(["resources", uid], None, None)

            super().delete(href)

            if href is not None and uid in self._hrefs:
                updated_hrefs = self._hrefs.copy()
                del updated_hrefs[uid]
                with self._atomic_write(self._hrefs_path, "w") as f:
                    json.dump(updated_hrefs, f)
                self._hrefs = updated_hrefs
                self._uids = {
                    mapped_href: mapped_uid
                    for mapped_uid, mapped_href in updated_hrefs.items()
                }
        except Exception:
            log.logger.error(
                "radicale_storage_decsync: failed to delete resource "
                "(path=%r, href=%r)",
                self.path, href, exc_info=True)
            raise

    def set_meta(self, props, update_decsync=True):
        props = props.copy()

        old_components = self.get_meta("C:supported-calendar-component-set")
        if (
            "C:supported-calendar-component-set" in props
            and old_components is not None
        ):
            props["C:supported-calendar-component-set"] = old_components

        for key, value in props.items():
            old_value = self.get_meta(key)
            if old_value == value:
                continue

            if key == "D:displayname":
                if update_decsync and hasattr(self, "decsync"):
                    self.decsync.set_entry(["info"], "name", value)

            elif key == "ICAL:calendar-color":
                if update_decsync and hasattr(self, "decsync"):
                    self.decsync.set_entry(["info"], "color", value)

        super().set_meta(props)

    def _set_meta_key(self, key, value, update_decsync=True):
        props = self.get_meta()
        props[key] = value
        self.set_meta(props, update_decsync)

    @property
    def etag(self):
        if hasattr(self, "decsync"):
            self.decsync.execute_all_new_entries(self)
        return super().etag

    def sync(self, old_token=None):
        if hasattr(self, "decsync"):
            self.decsync.execute_all_new_entries(self)
        return super().sync(old_token)

class Storage(storage.Storage):
    _collection_class = Collection

    def __init__(self, configuration):
        super().__init__(configuration)
        try:
            self.decsync_dir = os.path.expanduser(configuration.get("storage", "decsync_dir"))
        except KeyError:
            self.decsync_dir = ""

    def discover(self, path, depth="0", child_context_manager=(
            lambda path, href=None: contextlib.ExitStack()),user_groups=set()):
        collections = list(super().discover(path, depth, child_context_manager, user_groups))
        for collection in collections:
            yield collection

        if depth == "0":
            return

        attributes = _get_attributes_from_path(path)

        if len(attributes) == 0:
            return
        elif len(attributes) == 1:
            username = attributes[0]
            known_paths = []
            for collection in collections:
                if isinstance(collection, tuple):
                    collection = next((x for x in collection if hasattr(x, "path")), collection[0])
                known_paths.append(collection.path)
            for sync_type in ["contacts", "calendars", "tasks", "memos"]:
                for collection in Decsync.list_collections(self.decsync_dir, sync_type):
                    child_path = "/%s/%s-%s/" % (username, sync_type, collection)
                    if pathutils.strip_path(child_path) in known_paths:
                        continue
                    if Decsync.get_static_info(self.decsync_dir, sync_type, collection, "deleted") == True:
                        continue

                    props = {}
                    if sync_type == "contacts":
                        props["tag"] = "VADDRESSBOOK"
                    else:
                        props["tag"] = "VCALENDAR"
                        if sync_type == "calendars":
                            props["C:supported-calendar-component-set"] = "VEVENT"
                        elif sync_type == "tasks":
                            props["C:supported-calendar-component-set"] = "VTODO"
                        elif sync_type == "memos":
                            props["C:supported-calendar-component-set"] = "VJOURNAL"
                        else:
                            raise RuntimeError("Unknown sync type " + sync_type)
                    result = super().create_collection(child_path, props=props)
                    if isinstance(result, tuple):
                        child = next((x for x in result if hasattr(x, "decsync")), result[0])
                    else:
                        child = result
                    child.decsync.init_stored_entries()
                    child.decsync.execute_stored_entries_for_path_exact(["info"], child)
                    child.decsync.execute_stored_entries_for_path_prefix(["resources"], child)
                    yield child
        elif len(attributes) == 2:
            return
        else:
            raise ValueError("Invalid number of attributes")

    def move(self, item, to_collection, to_href):
        raise NotImplementedError

    def create_collection(self, href, items=None, props=None):
        attributes = _get_attributes_from_path(href)

        if props is None or len(attributes) != 2:
            return super().create_collection(href, items, props)

        username, collection = attributes
        props = props.copy()
        tag = props.get("tag")

        if tag == "VADDRESSBOOK":
            sync_type = "contacts"
            collection_items = items

        elif tag == "VCALENDAR":
            components = props.get("C:supported-calendar-component-set")

            if components is None:
                if collection.startswith("calendars-"):
                    components = "VEVENT"
                elif collection.startswith("tasks-"):
                    components = "VTODO"
                elif collection.startswith("memos-"):
                    components = "VJOURNAL"
                else:
                    components = "VEVENT"

            components = [
                component.strip()
                for component in components.split(",")
                if component.strip()
            ]

            if not components:
                raise RuntimeError("No calendar components specified")

            component_to_sync_type = {
                "VEVENT": "calendars",
                "VTODO": "tasks",
                "VJOURNAL": "memos",
            }

            for component in components:
                if component not in component_to_sync_type:
                    raise RuntimeError("Unknown component " + component)

            sync_type = component_to_sync_type[components[0]]
            if items is not None:
                items = list(items)

            def items_for(component_name):
                if items is None:
                    return None
                return [
                    item for item in items
                    if item.component_name == component_name
                ]

            # Create collections for add-ons
            for extra_component in components[1:]:
                tmp_props = props.copy()
                tmp_props["C:supported-calendar-component-set"] = extra_component

                self.create_collection(
                    href,
                    items_for(extra_component),
                    tmp_props,
                )

            # The main collection manages the first component
            props["C:supported-calendar-component-set"] = components[0]
            collection_items = items_for(components[0])

        else:
            raise RuntimeError("Unknown tag " + str(tag))

        collection_name = collection
        for prefix in ("contacts", "calendars", "tasks", "memos"):
            if collection_name.startswith(prefix + "-"):
                collection_name = collection_name[len(prefix) + 1:]
                break
        path = "/%s/%s-%s/" % (username, sync_type, collection_name)

        result = super().create_collection(path, None, props)

        if isinstance(result, tuple):
            col = next((x for x in result if hasattr(x, "get_href")), result[0])
        else:
            col = result

        if collection_items is not None:
            for item in collection_items:
                item_href = col.get_href(item.uid)
                col.upload(item_href, item)

        return result
