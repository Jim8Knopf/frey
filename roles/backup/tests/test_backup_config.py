#!/usr/bin/env python3
"""Offline coherence checks for the backup module's configuration.

This module backs up whole trees and then excludes the live database files,
replacing them with consistent dumps. That trade is what makes the backup
restorable, and it has exactly one failure mode: a mismatch between the
exclude patterns and the dump list.

Both halves fail silently and in opposite directions.

  A database excluded but never dumped is in NO snapshot. The backup still
  reports success, and you discover it during a restore.

  A database dumped but never excluded is backed up TWICE - once as the
  consistent dump and once as the torn live file. That wastes space, but the
  real cost is that a restore has two files to choose between and the wrong
  one looks perfectly plausible.

`frey-backup audit` catches the first case on the Pi, against the real
filesystem. These tests catch both here, before a deploy, which is cheaper.
"""
import fnmatch
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
INVENTORY = ROOT / "inventory" / "group_vars" / "all" / "backup.yml"
DEFAULTS = ROOT / "roles" / "backup" / "defaults" / "main.yml"

# The inventory holds Jinja references that only Ansible can resolve. Only one
# of them appears in a path, and resolving it here keeps the tests readable;
# the value is asserted against main.yml below so the two cannot drift.
BASE_DIR = "/opt/frey"


def load(path):
    """Parse a vars file, leaving Jinja expressions as the strings they are."""
    return yaml.safe_load(path.read_text())


def resolve(value):
    return value.replace("{{ frey.base_dir }}", BASE_DIR)


def dump_name(database_path):
    """The staging filename frey-backup gives one SQLite database.

    Mirrors the shell: flatten the path under appdata, then strip the
    extension so the dump cannot match the exclude patterns that keep live
    databases out of the file backup.
    """
    flat = database_path.replace(f"{BASE_DIR}/appdata/", "").replace("/", "-")
    stem = flat.rsplit(".", 1)[0] if "." in flat else flat
    return f"sqlite-{stem}.dump"


def matches(pattern, path):
    """Approximate restic's --exclude-file matching, for these patterns only.

    restic's full pattern language is larger than this. The three forms used
    in backup_excludes are all that needs covering:

      *.db          no slash: matched against the basename, at any depth
      **/cache      matched against any single path component
      /opt/frey/x   absolute: matches that path and everything beneath it
    """
    pattern = resolve(pattern)
    parts = path.strip("/").split("/")

    if pattern.startswith("/"):
        return path == pattern or path.startswith(pattern.rstrip("/") + "/")
    if pattern.startswith("**/"):
        tail = pattern[3:]
        return any(fnmatch.fnmatch(part, tail) for part in parts)
    if "/" not in pattern:
        return fnmatch.fnmatch(parts[-1], pattern)
    return fnmatch.fnmatch(path, pattern)


class BackupConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inventory = load(INVENTORY)
        cls.defaults = load(DEFAULTS)
        cls.sets = cls.inventory["backup_sets"]
        cls.excludes = cls.inventory["backup_excludes"]
        cls.databases = cls.inventory["backup_databases"]
        cls.sqlite = [resolve(p) for p in cls.databases["sqlite"]]

    def test_base_dir_matches_the_registry(self):
        """The constant this test resolves paths with is the real one."""
        main = load(ROOT / "inventory" / "group_vars" / "all" / "main.yml")
        self.assertEqual(main["frey"]["base_dir"], BASE_DIR)

    def test_every_dumped_sqlite_database_is_excluded(self):
        """A dumped database must not also be backed up as a live file.

        Otherwise every snapshot holds both the consistent dump and the torn
        original, and a restore has to guess which is which.
        """
        for path in self.sqlite:
            with self.subTest(database=path):
                self.assertTrue(
                    any(matches(pattern, path) for pattern in self.excludes),
                    f"{path} is dumped but no exclude pattern covers it, so the "
                    "live file is backed up alongside its own dump",
                )

    def test_no_database_is_both_dumped_and_ignored(self):
        """The ignore list records a decision NOT to back something up.

        A path in both lists means two opposite decisions are on the record,
        and the audit would read the ignore entry and stay quiet about a
        database somebody meant to keep.
        """
        ignored = self.databases.get("ignored") or []
        for path in self.sqlite:
            for fragment in ignored:
                with self.subTest(database=path, ignored=fragment):
                    self.assertFalse(
                        path.endswith(fragment),
                        f"{path} is dumped and also ignored",
                    )

    def test_dumped_database_names_are_unique(self):
        """The dumps are flattened into one directory, with extensions dropped.

        Several services keep a `db.sqlite3`, so the staging name is derived
        from the whole path under appdata - and the extension is then stripped
        so the dump cannot match the very exclude patterns that keep live
        databases out. Both steps can collide, so this asserts on the final
        name rather than the path.
        """
        flattened = {}
        for path in self.sqlite:
            name = dump_name(path)
            self.assertNotIn(
                name,
                flattened,
                f"{path} and {flattened.get(name)} both dump to {name}",
            )
            flattened[name] = path

    def test_every_enabled_set_has_a_retention_policy(self):
        """A set with no policy keeps every snapshot forever.

        The script tolerates that deliberately - filling the drive is better
        than discarding the only copy of something - but it is never what
        anyone intends, so it must not happen by omission.
        """
        retention = self.inventory["backup_retention"]
        for entry in self.sets:
            if not entry.get("enabled"):
                continue
            with self.subTest(set=entry["name"]):
                self.assertIn(entry["name"], retention)

    def test_set_names_are_unique(self):
        names = [entry["name"] for entry in self.sets]
        self.assertEqual(len(names), len(set(names)), f"duplicate set name in {names}")

    def test_the_staging_set_exists(self):
        """The dumps are backed up as part of a named set.

        If backup.staging_set names a set that is absent or disabled, the
        dumps are written, excluded from every other set by not being listed
        in one, and never backed up - which is the whole failure this module
        is built to avoid, arriving through the back door.
        """
        staging_set = self.defaults["backup"]["staging_set"]
        enabled = [entry["name"] for entry in self.sets if entry.get("enabled")]
        self.assertIn(staging_set, enabled)

    def test_rclone_pin_is_complete(self):
        """A truncated checksum is only discovered on a link that may be gone."""
        rclone = self.defaults["backup"]["rclone"]
        self.assertRegex(rclone["sha256"], r"^[a-f0-9]{64}$")
        self.assertRegex(str(rclone["version"]), r"^\d+\.\d+\.\d+$")

    def test_rclone_pin_is_new_enough_for_the_internxt_backend(self):
        """Debian ships 1.60 and the backend arrived in 1.73.

        Pinning anything older would install a working rclone that simply has
        no `internxt` remote type, and the failure is a generic config error
        that never mentions a version.
        """
        rclone = self.defaults["backup"]["rclone"]

        def parts(text):
            return tuple(int(n) for n in str(text).split("."))

        self.assertGreaterEqual(parts(rclone["version"]), parts(rclone["min_version"]))

    def test_rclone_url_matches_the_pinned_version(self):
        """The URL is written out in full, so it can disagree with the pin."""
        rclone = self.defaults["backup"]["rclone"]
        self.assertIn(f"v{rclone['version']}", rclone["url"])
        self.assertIn(f"rclone-v{rclone['version']}-linux-arm64.deb", rclone["url"])

    def test_remote_type_is_supported(self):
        self.assertIn(
            self.inventory["backup_remote"]["type"], ("internxt", "webdav", "s3")
        )

    def test_media_library_is_not_backed_up(self):
        """390 GB of re-acquirable media must never reach a storage plan.

        It is listed in no set today. This asserts that it stays that way,
        because adding `{{ frey.base_dir }}/data` to a set looks like a
        tidy-up and would quietly try to upload the entire library.
        """
        for entry in self.sets:
            for path in entry["paths"]:
                resolved = resolve(path)
                with self.subTest(set=entry["name"], path=resolved):
                    self.assertNotEqual(resolved, f"{BASE_DIR}/data")
                    self.assertFalse(resolved.startswith(f"{BASE_DIR}/data/media"))
                    self.assertFalse(resolved.startswith(f"{BASE_DIR}/data/torrents"))
                    self.assertFalse(resolved.startswith(f"{BASE_DIR}/docker"))

    def test_exclude_patterns_do_not_swallow_the_staging_dumps(self):
        """The dumps must survive the patterns that exclude the originals.

        This is the sharpest edge in the module. The exclude list removes live
        databases with patterns like *.db and *.sqlite3; if a dump kept its
        source extension it would match them too, restic would skip every
        dump, and the repository would hold NO databases at all while every
        run reported success. The dump names therefore end in .dump.
        """
        staging = resolve(self.defaults["backup"]["staging_dir"])
        candidates = [f"{staging}/{dump_name(path)}" for path in self.sqlite]
        candidates += [
            f"{staging}/postgres-{entry['container']}.sql"
            for entry in self.databases["postgres"]
        ]
        for path in candidates:
            with self.subTest(dump=path):
                hit = [p for p in self.excludes if matches(p, path)]
                self.assertEqual(
                    hit,
                    [],
                    f"{path} is excluded by {hit}, so the dump never reaches the "
                    "repository and the backup holds no copy of that database",
                )

    def test_the_repository_is_not_inside_a_backed_up_tree(self):
        """A repository that backs itself up grows without bound.

        Each run would add the previous run's packs as new data, and the next
        run would add those, and the drive fills in a week. Nothing in the
        sets covers /opt/frey wholesale today; this keeps it that way.
        """
        repo = resolve(self.defaults["backup"]["repo_dir"])
        for entry in self.sets:
            for path in entry["paths"]:
                resolved = resolve(path).rstrip("/")
                with self.subTest(set=entry["name"], path=resolved):
                    self.assertFalse(
                        repo == resolved or repo.startswith(resolved + "/"),
                        f"{repo} lies inside backed-up path {resolved}",
                    )


if __name__ == "__main__":
    unittest.main()
