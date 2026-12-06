import json
import logging
import os
import tempfile
import unittest
from unittest import mock

import vobject
from radicale import config as radicale_config
from radicale import item as radicale_item

import radicale_storage_decsync as plugin


VEVENT = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale-DecSync tests//EN
BEGIN:VEVENT
UID:event-uid
DTSTART:20260601T100000Z
DTEND:20260601T110000Z
SUMMARY:Expected event
END:VEVENT
END:VCALENDAR
"""

VTODO = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale-DecSync tests//EN
BEGIN:VTODO
UID:todo-uid
DTSTART:20260602T100000Z
SUMMARY:Expected task
END:VTODO
END:VCALENDAR
"""


class FakeDecsync:
    instances = []

    @classmethod
    def get_app_id(cls, _name):
        return "radicale-test"

    def __init__(self, _directory, sync_type, collection, _app_id):
        self.sync_type = sync_type
        self.collection = collection
        self.listeners = {}
        self.entries = []
        self.fail_on_set = False
        self.instances.append(self)

    def add_listener(self, path, callback):
        self.listeners[tuple(path)] = callback

    def set_entry(self, path, key, value):
        if self.fail_on_set:
            raise RuntimeError("DecSync write failed")
        self.entries.append((path, key, value))

    def execute_all_new_entries(self, _collection):
        return None


class DecsyncIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        FakeDecsync.instances = []
        self.decsync_patch = mock.patch.object(plugin, "Decsync", FakeDecsync)
        self.decsync_patch.start()
        self.addCleanup(self.decsync_patch.stop)

        configuration = radicale_config.load([])
        configuration.update({
            "storage": {
                "type": "radicale_storage_decsync",
                "filesystem_folder": os.path.join(self.tempdir.name, "storage"),
                "decsync_dir": os.path.join(self.tempdir.name, "decsync"),
            }
        })
        self.storage = plugin.Storage(configuration)
        result = self.storage.create_collection(
            "/alice/calendars-work/",
            props={
                "tag": "VCALENDAR",
                "C:supported-calendar-component-set": "VEVENT",
            },
        )
        self.collection = result[0]
        self.decsync = self.collection.decsync

    def make_item(self, contents=VEVENT, uid="event-uid"):
        item = radicale_item.Item(
            collection=self.collection,
            vobject_item=vobject.readOne(contents),
            uid=uid,
        )
        item.prepare()
        return item

    def call_resource_listener(self, uid, value, collection=None):
        if collection is None:
            collection = self.collection
        callback = collection.decsync.listeners[("resources",)]
        callback([uid], None, None, value, collection)

    def test_imports_decsync_resource_into_correct_collection(self):
        self.call_resource_listener("event-uid", VEVENT)

        imported = self.collection._get("event-uid.ics")
        self.assertIsNotNone(imported)
        self.assertEqual(imported.uid, "event-uid")
        self.assertEqual(imported.component_name, "VEVENT")
        self.assertIn("SUMMARY:Expected event", imported.serialize())
        self.assertEqual(self.collection.path, "alice/calendars-work")

    def test_deletes_decsync_resource_and_href_mapping(self):
        self.collection.upload("custom-event.ics", self.make_item())
        self.assertEqual(self.collection.get_href("event-uid"), "custom-event.ics")

        self.call_resource_listener("event-uid", None)

        self.assertIsNone(self.collection._get("custom-event.ics"))
        self.assertNotIn("event-uid", self.collection._hrefs)
        self.assertNotIn("event-uid.ics", self.collection._uids)
        with open(self.collection._hrefs_path, encoding="utf-8") as mapping_file:
            self.assertEqual(json.load(mapping_file), {})

    def test_custom_href_mapping_is_persisted_and_reloaded(self):
        self.collection.upload("custom-event.ics", self.make_item())

        self.assertEqual(self.collection.get_href("event-uid"), "custom-event.ics")
        self.assertEqual(self.collection.get_uid("custom-event.ics"), "event-uid")
        with open(self.collection._hrefs_path, encoding="utf-8") as mapping_file:
            self.assertEqual(json.load(mapping_file), {"event-uid": "custom-event.ics"})

        reopened = plugin.Collection(
            self.storage,
            "/" + self.collection.path + "/",
            filesystem_path=self.collection._filesystem_path,
        )
        self.assertEqual(reopened.get_href("event-uid"), "custom-event.ics")
        self.assertEqual(reopened.get_uid("custom-event.ics"), "event-uid")

    def test_missing_href_file_is_an_empty_mapping(self):
        self.assertFalse(os.path.exists(self.collection._hrefs_path))
        self.collection.load_hrefs("calendars")
        self.assertEqual(self.collection._hrefs, {})
        self.assertEqual(self.collection._uids, {})

    def test_malformed_href_file_raises_json_decode_error(self):
        with open(self.collection._hrefs_path, "w", encoding="utf-8") as mapping_file:
            mapping_file.write("{malformed")

        with self.assertLogs(plugin.log.logger, level=logging.ERROR):
            with self.assertRaises(json.JSONDecodeError):
                self.collection.load_hrefs("calendars")

    def test_unsupported_component_is_rejected_before_local_save(self):
        task = self.make_item(VTODO, "todo-uid")

        with self.assertRaisesRegex(RuntimeError, "not supported"):
            self.collection.upload("todo-uid.ics", task)

        self.assertIsNone(self.collection._get("todo-uid.ics"))

    def test_multiple_components_are_split_without_duplicate_items(self):
        event = mock.Mock(uid="event-uid", component_name="VEVENT")
        task = mock.Mock(uid="todo-uid", component_name="VTODO")
        created = {}

        class FakeCollection:
            def __init__(self, path):
                self.path = path
                self.uploaded = []

            def get_href(self, uid):
                return uid + ".ics"

            def upload(self, href, item):
                self.uploaded.append((href, item))

        def create_base_collection(_storage, path, _items=None, props=None):
            collection = FakeCollection(path)
            created[path] = collection
            return collection, {}, []

        with mock.patch.object(
            plugin.storage.Storage,
            "create_collection",
            create_base_collection,
        ):
            self.storage.create_collection(
                "/alice/calendars-meeting/",
                items=[event, task],
                props={
                    "tag": "VCALENDAR",
                    "C:supported-calendar-component-set": "VEVENT,VTODO",
                },
            )

        self.assertEqual(
            set(created),
            {"/alice/calendars-meeting/", "/alice/tasks-meeting/"},
        )
        self.assertEqual(created["/alice/calendars-meeting/"].uploaded, [
            ("event-uid.ics", event),
        ])
        self.assertEqual(created["/alice/tasks-meeting/"].uploaded, [
            ("todo-uid.ics", task),
        ])

    def test_local_write_error_is_logged_and_propagated(self):
        item = self.make_item()
        error = OSError("disk write failed")

        with mock.patch.object(plugin.storage.Collection, "upload", side_effect=error):
            with self.assertLogs(plugin.log.logger, level=logging.ERROR) as logs:
                with self.assertRaisesRegex(OSError, "disk write failed"):
                    self.collection.upload("event-uid.ics", item)

        self.assertTrue(any("failed to store resource" in line for line in logs.output))
        self.assertIsNone(self.collection._get("event-uid.ics"))

    def test_decsync_write_error_is_logged_propagated_and_local_upload_rolled_back(self):
        item = self.make_item()
        self.decsync.fail_on_set = True

        with self.assertLogs(plugin.log.logger, level=logging.ERROR) as logs:
            with self.assertRaisesRegex(RuntimeError, "DecSync write failed"):
                self.collection.upload("event-uid.ics", item)

        self.assertTrue(any("failed to export resource" in line for line in logs.output))
        self.assertIsNone(self.collection._get("event-uid.ics"))
        self.assertNotIn("event-uid", self.collection._hrefs)


if __name__ == "__main__":
    unittest.main()
