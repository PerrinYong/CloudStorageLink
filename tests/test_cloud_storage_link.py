"""Offline tests: real temporary Git repositories, fake OSS, blocked sockets."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import cloud_storage_link as c


class FakeOSS:
    crc_factory = staticmethod(c.OSS.crc_factory)

    def __init__(self):
        self.objects = {}
        self.uploads = []
        self.fail_upload = False
        self.lost_response = False
        self.corrupt_download = False
        self.on_upload = None
        self.on_download = None
        self.head_error = None

    def head(self, key, version=None):
        if self.head_error:
            raise self.head_error
        item = self.objects.get(key)
        if item is None:
            return None
        data, vid = item
        if version is not None and version != vid:
            return None
        crc = self.crc_factory()
        crc.update(data)
        return {"size": len(data), "crc64": str(crc.sum64()), "version_id": vid,
                "storage_class": "Standard", "restore": None}

    def upload(self, path, key, checkpoint):
        self.uploads.append(key)
        if self.on_upload:
            self.on_upload()
        if self.fail_upload:
            raise TimeoutError("secret must not be printed")
        if key in self.objects:
            raise AssertionError("overwriting immutable object")
        self.objects[key] = (path.read_bytes(), "v1")
        if self.lost_response:
            self.lost_response = False
            raise TimeoutError("upload succeeded but reply lost")
        return "v1"

    def download(self, key, version, path):
        if self.on_download:
            self.on_download()
        data = self.objects[key][0]
        path.write_bytes(data + b"broken" if self.corrupt_download else data)

    def url(self, key, version, expires):
        return "https://example.invalid/download?signature=temporary-test-signature"


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.block = patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden in local tests"))
        self.block.start()
        self.addCleanup(self.block.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="cloud-storage-link-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.run_git("init", "-q")
        self.config = self.base / "config.json"
        self.config.write_bytes(c.json_bytes({"endpoint": "https://oss-cn-beijing.aliyuncs.com",
            "region": "cn-beijing", "bucket": "example-bucket", "prefix": "test", "namespace": "project-a"}))
        self.cfg = c.Config.load(self.config)
        self.source = self.repo / "素材" / "demo [1] #!.mp4"
        self.source.parent.mkdir()
        self.source.write_bytes(b"test media\0\xff" * 101)
        self.refpath = Path(str(self.source) + ".txt")
        self.remote = FakeOSS()
        self.factory = Mock(return_value=self.remote)

    def run_git(self, *args, root=None):
        return subprocess.run(["git", "-C", str(root or self.repo), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def invoke(self, command, path=None, *options, network=True, expect=0):
        argv = ["--config", str(self.config)]
        if network:
            argv += ["--allow-network"]
        argv += [command, str(path or self.source), *options]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = c.main(argv, factory=self.factory)
        self.assertEqual(code, expect, stdout.getvalue() + stderr.getvalue())
        return json.loads(stdout.getvalue() or stderr.getvalue())

    def uploaded_ref(self):
        self.invoke("put")
        return c.validate_ref(self.refpath.read_bytes(), self.cfg)

    def test_dry_run_no_writes_no_sdk_or_credentials(self):
        before = sorted(str(p.relative_to(self.repo)) for p in self.repo.rglob("*"))
        with patch.object(c.OSS, "__init__", side_effect=AssertionError("must not initialize SDK")):
            result = self.invoke("put", None, "--dry-run", network=False)
        self.assertEqual(result["status"], "dry-run")
        self.factory.assert_not_called()
        self.assertEqual(before, sorted(str(p.relative_to(self.repo)) for p in self.repo.rglob("*")))

    def test_network_requires_explicit_permission(self):
        self.invoke("put", network=False, expect=1)
        self.factory.assert_not_called()
        self.assertFalse(self.refpath.exists())
        self.assertFalse(c.Workspace.find(self.source).state_dir.exists())

    def test_round_trip_exact_git_rules_and_idempotence(self):
        original = self.source.read_bytes()
        ref, key = self.uploaded_ref()
        ws = c.Workspace.find(self.source)
        self.assertTrue(ws.ignored(self.source))
        self.assertFalse(ws.ignored(self.refpath))
        sibling = self.source.parent / "demo 1 #!.mp4"
        sibling.write_bytes(b"another")
        self.assertFalse(ws.ignored(sibling))
        self.assertEqual(ref["version_id"], "v1")
        self.assertIn("%", ref["uri"])
        self.invoke("put")
        self.assertEqual(len(self.remote.uploads), 1)
        self.source.unlink()
        self.invoke("get", self.refpath)
        self.assertEqual(self.source.read_bytes(), original)
        result = self.invoke("get", self.refpath, network=False)
        self.assertEqual(result["status"], "skipped")

    def test_empty_file(self):
        self.source.write_bytes(b"")
        self.uploaded_ref()
        self.source.unlink()
        self.invoke("get", self.refpath)
        self.assertEqual(self.source.stat().st_size, 0)

    def test_different_extensions_have_distinct_references(self):
        self.uploaded_ref()
        audio = self.source.with_suffix(".wav")
        audio.write_bytes(b"audio")
        self.invoke("put", audio)
        self.assertTrue(Path(str(audio) + ".txt").exists())
        self.assertTrue(self.refpath.exists())

    def test_upload_failure_does_not_ignore_source_or_publish_ref(self):
        self.remote.fail_upload = True
        output = self.invoke("put", expect=1)
        self.assertNotIn("secret", str(output))
        self.assertFalse(self.refpath.exists())
        self.assertFalse((self.repo / ".gitignore").exists())
        key = self.remote.uploads[0]
        self.remote.fail_upload = False
        self.invoke("put")
        self.assertEqual(self.remote.uploads, [key, key])

    def test_lost_response_recovers_without_reupload(self):
        self.remote.lost_response = True
        self.invoke("put", expect=1)
        self.assertFalse(self.refpath.exists())
        self.invoke("put")
        self.assertEqual(len(self.remote.uploads), 1)
        self.assertTrue(self.refpath.exists())

    def test_failed_local_registration_is_recoverable(self):
        with patch.object(c, "append_rule", side_effect=OSError("disk full")):
            self.invoke("put", expect=1)
        self.invoke("put")
        self.assertEqual(len(self.remote.uploads), 1)
        self.assertTrue(c.Workspace.find(self.source).ignored(self.source))

    def test_update_requires_explicit_flag_and_keeps_old_object(self):
        old_ref, old_key = self.uploaded_ref()
        self.source.write_bytes(b"new version")
        self.invoke("put", expect=1)
        self.assertEqual(json.loads(self.refpath.read_bytes()), old_ref)
        self.invoke("put", None, "--update-ref")
        new_ref, new_key = c.validate_ref(self.refpath.read_bytes(), self.cfg)
        self.assertNotEqual(old_key, new_key)
        self.assertIn(old_key, self.remote.objects)
        self.assertEqual(len(self.remote.objects), 2)

    def test_regular_text_sidecar_is_never_overwritten(self):
        self.refpath.write_text("human notes", encoding="utf-8")
        self.invoke("put", None, "--update-ref", expect=1)
        self.assertEqual(self.refpath.read_text(), "human notes")
        self.factory.assert_not_called()

    def test_tracked_source_rejected_before_network(self):
        self.run_git("add", "--", str(self.source))
        self.invoke("put", expect=1)
        self.factory.assert_not_called()

    def test_ignored_reference_rejected_before_network(self):
        (self.repo / ".gitignore").write_text("*.txt\n")
        self.invoke("put", expect=1)
        self.factory.assert_not_called()

    def test_ignore_preserves_existing_bytes(self):
        original = b"# user comment\r\n/cache/"
        (self.repo / ".gitignore").write_bytes(original)
        self.uploaded_ref()
        self.assertTrue((self.repo / ".gitignore").read_bytes().startswith(original))

    def test_ignore_concurrent_edit_is_preserved(self):
        path = self.repo / ".gitignore"
        path.write_text("# original\n")
        self.remote.on_upload = lambda: path.write_text("# user edit\n")
        self.invoke("put", expect=1)
        self.assertEqual(path.read_text(), "# user edit\n")
        self.assertFalse(self.refpath.exists())

    def test_reference_concurrent_edit_is_preserved(self):
        self.remote.on_upload = lambda: self.refpath.write_text("user note")
        self.invoke("put", expect=1)
        self.assertEqual(self.refpath.read_text(), "user note")

    def test_windows_source_write_is_denied_during_upload(self):
        if os.name != "nt":
            self.skipTest("Windows mandatory file sharing lock")
        original = self.source.read_bytes()
        self.remote.on_upload = lambda: self.source.write_bytes(b"changed")
        self.invoke("put", expect=1)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(self.refpath.exists())

    def test_wrong_crc_stops_registration(self):
        original = self.remote.head
        def wrong(key, version=None):
            result = original(key, version)
            if result:
                result["crc64"] = "0"
            return result
        self.remote.head = wrong
        self.invoke("put", expect=1)
        self.assertFalse(self.refpath.exists())
        self.assertFalse((self.repo / ".gitignore").exists())

    def test_corrupt_download_not_published(self):
        self.uploaded_ref()
        self.source.unlink()
        self.remote.corrupt_download = True
        self.invoke("get", self.refpath, expect=1)
        self.assertFalse(self.source.exists())
        self.assertFalse(list(self.source.parent.glob(".csl-*")))

    def test_existing_different_file_not_overwritten(self):
        self.uploaded_ref()
        self.source.write_bytes(b"keep me")
        self.invoke("get", self.refpath, expect=1)
        self.assertEqual(self.source.read_bytes(), b"keep me")

    def test_concurrent_download_target_not_overwritten(self):
        self.uploaded_ref()
        self.source.unlink()
        self.remote.on_download = lambda: self.source.write_bytes(b"another process")
        self.invoke("get", self.refpath, expect=1)
        self.assertEqual(self.source.read_bytes(), b"another process")

    def test_disk_error_no_target(self):
        self.uploaded_ref()
        self.source.unlink()
        self.remote.on_download = Mock(side_effect=OSError("no space"))
        self.invoke("get", self.refpath, expect=1)
        self.assertFalse(self.source.exists())

    def test_changed_reference_during_download_not_published(self):
        self.uploaded_ref()
        self.source.unlink()
        self.remote.on_download = lambda: self.refpath.write_text("edited by user")
        self.invoke("get", self.refpath, expect=1)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.refpath.read_text(), "edited by user")

    def test_archived_file_does_not_trigger_automatic_restore(self):
        self.uploaded_ref()
        self.source.unlink()
        head = self.remote.head
        self.remote.head = lambda key, version=None: head(key, version) | {"storage_class": "Archive"}
        self.invoke("get", self.refpath, expect=1)
        self.assertFalse(self.source.exists())

    def test_local_check_never_initializes_remote(self):
        self.uploaded_ref()
        self.factory.reset_mock()
        result = self.invoke("check", self.refpath, "--local", network=False)
        self.factory.assert_not_called()
        self.assertEqual(result["local"], "matches")
        self.assertEqual(result["remote"], "not-checked")

    def test_check_head_does_not_claim_content_verified(self):
        self.uploaded_ref()
        result = self.invoke("check", self.refpath)
        self.assertEqual(result["remote"], "size-matches")
        self.assertFalse(result["remote_content_verified"])
        self.source.write_bytes(b"mismatch")
        self.invoke("check", self.refpath, expect=1)

    def test_missing_remote_is_not_reuploaded(self):
        self.uploaded_ref()
        self.remote.objects.clear()
        self.invoke("put", expect=1)
        self.invoke("check", self.refpath, expect=1)
        self.assertEqual(len(self.remote.uploads), 1)

    def test_url_explicit_only_never_in_reference(self):
        self.uploaded_ref()
        original = self.refpath.read_bytes()
        result = self.invoke("url", self.refpath, "--signed")
        self.assertIn("signature=", result["url"])
        self.assertEqual(self.refpath.read_bytes(), original)
        self.assertNotIn(b"signature=", original)
        self.factory.reset_mock()
        self.invoke("url", self.refpath, "--signed", network=False, expect=1)
        self.factory.assert_not_called()
        self.invoke("url", self.refpath, "--expires", "0", expect=1)

    def test_public_and_private_links_project_root_and_restore(self):
        for access, bucket in (("private", "p-cloudspace"), ("public", "p-cloudspace-pub")):
            with self.subTest(access=access):
                config = self.cfg.__dict__ | {"access": access, "bucket": bucket}
                config.pop("prefix")
                self.config.write_bytes(c.json_bytes(config))
                cfg = c.Config.load(self.config)
                self.assertEqual(cfg.base, "project-a/")
                source = self.source.parent / (access + " 视频 #!.mp4")
                source.write_bytes(b"media")
                refpath = Path(str(source) + ".txt")
                result = self.invoke("put", source)
                ref, key = c.validate_ref(refpath.read_bytes(), cfg)
                self.assertEqual(result["url"], ref["url"])
                self.assertEqual(ref["access"], access)
                self.assertTrue(key.startswith("project-a/"))
                self.assertEqual(ref["url"], cfg.url(key, "v1"))
                self.assertIn("%23%21.mp4", ref["url"])
                self.assertNotIn("signature", ref["url"])
                self.factory.reset_mock()
                self.assertEqual(self.invoke("url", refpath, network=False)["url"], ref["url"])
                self.factory.assert_not_called()
                source.unlink()
                self.assertEqual(self.invoke("restore", source.parent, "--dry-run", network=False,
                                             expect=0 if access == "private" else 1)["summary"]["pending"], 1)
                # Single-reference recovery uses exactly the selected bucket's configuration.
                self.invoke("get", refpath)
                self.assertEqual(source.read_bytes(), b"media")
                self.assertTrue(c.Workspace.find(source).ignored(source))

    def test_legacy_private_reference_and_empty_prefix(self):
        ref, key = self.uploaded_ref()
        ref.pop("url")
        ref.pop("access")
        self.refpath.write_bytes(c.json_bytes(ref))
        self.assertEqual(self.invoke("url", self.refpath, network=False)["url"], self.cfg.url(key, "v1"))
        self.source.unlink()
        self.invoke("get", self.refpath)
        self.config.write_bytes(c.json_bytes(self.cfg.__dict__ | {"prefix": ""}))
        self.assertEqual(c.Config.load(self.config).base, "project-a/")

    def test_links_cannot_override_bucket_access_or_contain_credentials(self):
        ref, _ = self.uploaded_ref()
        for update in ({"access": "public"}, {"access": None},
                       {"url": ref["url"] + "&signature=secret"},
                       {"url": "https://evil.example/asset"}):
            with self.subTest(update=update), self.assertRaises(c.Error):
                c.validate_ref(c.json_bytes(ref | update), self.cfg)
        for access in ("PUBLIC", "", None, "anonymous"):
            self.config.write_bytes(c.json_bytes(self.cfg.__dict__ | {"access": access}))
            with self.assertRaises(c.Error):
                c.Config.load(self.config)

    def test_credentials_paths_rejected(self):
        for name in (".env", ".env.local", ".local/token.json", ".local-config/key.csv", ".ssh/id_rsa"):
            with self.subTest(name=name):
                path = self.repo / name
                path.parent.mkdir(exist_ok=True)
                path.write_text("test only")
                self.invoke("put", path, expect=1)
        self.factory.assert_not_called()

    def test_config_and_reference_validation(self):
        ref, key = self.uploaded_ref()
        for update in ({"format": "unknown"}, {"size": True}, {"sha256": "bad"},
                       {"uri": ref["uri"].replace("example-bucket", "other-bucket")},
                       {"uri": ref["uri"].replace("project-a", "project-b")},
                       {"uri": ref["uri"] + "?secret=x"},
                       {"uri": "oss://example-bucket/test/project-a/%2e%2e/file"}):
            with self.subTest(update=update), self.assertRaises(c.Error):
                c.validate_ref(c.json_bytes(ref | update), self.cfg)
        with self.assertRaises(c.Error):
            c.parse_json(b'{"format":1,"format":2}')
        for endpoint in ("http://oss-cn-beijing.aliyuncs.com", "https://evil.example", "https://oss-cn-beijing.aliyuncs.com@evil.example"):
            self.config.write_bytes(c.json_bytes(self.cfg.__dict__ | {"endpoint": endpoint}))
            with self.assertRaises(c.Error):
                c.Config.load(self.config)

    def test_outside_repository_rejected(self):
        file = self.base / "outside.mp4"
        file.write_bytes(b"outside")
        self.invoke("put", file, expect=1)
        self.factory.assert_not_called()

    def test_parent_traversal_and_windows_special_paths_rejected(self):
        for path in (str(self.repo / ".." / "other"), str(self.repo / "file:stream"), str(self.repo / "NUL")):
            with self.subTest(path=path), self.assertRaises(c.Error):
                c.safe_path(path)

    def test_symbolic_link_rejected(self):
        link = self.repo / "linked.mp4"
        try:
            link.symlink_to(self.source)
        except OSError:
            self.skipTest("symlink privilege unavailable")
        self.invoke("put", link, expect=1)
        self.factory.assert_not_called()

    def test_reparse_attribute_is_rejected_without_symlink_privilege(self):
        original = Path.lstat
        source = self.source
        def lstat(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == source:
                return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
            return result
        with patch.object(Path, "lstat", lstat), self.assertRaises(c.Error):
            c.safe_path(source)

    def test_cli_subprocess_utf8_dry_run(self):
        import sys
        result = subprocess.run([sys.executable, str(Path(c.__file__)), "--config", str(self.config),
                                 "put", str(self.source), "--dry-run"], capture_output=True, check=True,
                                 env=os.environ | {"PYTHONIOENCODING": "utf-8"})
        self.assertEqual(json.loads(result.stdout)["status"], "dry-run")
        self.assertFalse(self.refpath.exists())

    def test_clean_clone_restore(self):
        self.uploaded_ref()
        self.run_git("add", "--", ".gitignore", str(self.refpath))
        self.run_git("-c", "user.name=Local Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "local fixture")
        clone = self.base / "clone"
        self.run_git("clone", "--no-hardlinks", "-q", str(self.repo), str(clone))
        ref = clone / self.refpath.relative_to(self.repo)
        target = Path(str(ref)[:-4])
        self.assertFalse(target.exists())
        self.invoke("get", ref)
        self.assertEqual(target.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.run_git("status", "--porcelain", root=clone).stdout, b"")

    def test_repository_lock_blocks_second_writer(self):
        ws = c.Workspace.find(self.source)
        with c.workspace_lock(ws):
            self.invoke("put", expect=1)
        self.factory.assert_not_called()

    def test_no_clobber_atomic_write(self):
        target = self.repo / "notes.txt"
        target.write_bytes(b"keep")
        with self.assertRaises(c.Error):
            c.atomic_write(target, b"replace")
        self.assertEqual(target.read_bytes(), b"keep")

    def second_asset(self):
        source = self.repo / "other" / "音频.wav"
        source.parent.mkdir(exist_ok=True)
        source.write_bytes(b"audio content")
        self.invoke("put", source)
        return source

    def test_restore_dry_run_is_completely_local_and_read_only(self):
        self.uploaded_ref()
        other = self.second_asset()
        expected_size = self.source.stat().st_size
        self.source.unlink()
        before = {str(p): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, "--dry-run", network=False)
        self.assertEqual(result["summary"], {"references": 2, "pending": 1, "downloaded": 0,
            "skipped": 1, "failed": 0, "estimated_download_bytes": expected_size, "downloaded_bytes": 0})
        self.factory.assert_not_called()
        self.assertFalse(self.source.exists())
        self.assertTrue(other.exists())
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.repo.rglob("*") if p.is_file()})

    def test_restore_repository_and_repeat_skip_without_network(self):
        self.uploaded_ref()
        other = self.second_asset()
        self.source.unlink()
        other.unlink()
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo)
        self.assertEqual(result["summary"]["downloaded"], 2)
        self.factory.assert_called_once()
        self.assertTrue(c.Workspace.find(self.source).ignored(self.source))
        self.assertTrue(c.Workspace.find(other).ignored(other))
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, network=False)
        self.assertEqual(result["summary"]["skipped"], 2)
        self.factory.assert_not_called()

    def test_restore_subdirectory_is_bounded(self):
        self.uploaded_ref()
        other = self.second_asset()
        self.source.unlink()
        other.unlink()
        result = self.invoke("restore", self.source.parent)
        self.assertEqual(result["summary"]["references"], 1)
        self.assertTrue(self.source.exists())
        self.assertFalse(other.exists())

    def test_restore_ignores_ordinary_text_and_ignored_trees(self):
        (self.repo / "plain.txt").write_text("ordinary text")
        (self.repo / "config.txt").write_text('{"format": "something-else"}')
        hidden = self.repo / "cache"
        hidden.mkdir()
        (hidden / "fake.mp4.txt").write_text('{"format": "cloud-storage-link/v1"}')
        (self.repo / ".gitignore").write_text("/cache/\n")
        result = self.invoke("restore", self.repo, "--dry-run", network=False)
        self.assertEqual(result["summary"]["references"], 0)
        self.factory.assert_not_called()

    def test_restore_bad_refs_fail_but_valid_files_continue(self):
        self.uploaded_ref()
        self.source.unlink()
        (self.repo / "bad.mp4.txt").write_text('{"format": "cloud-storage-link/v1",')
        (self.repo / "future.mp4.txt").write_text('{"format": "cloud-storage-link/v2"}')
        result = self.invoke("restore", self.repo, expect=1)
        self.assertEqual(result["summary"]["failed"], 2)
        self.assertEqual(result["summary"]["downloaded"], 1)
        self.assertTrue(self.source.exists())

    def test_restore_conflict_never_overwrites_and_continues(self):
        self.uploaded_ref()
        other = self.second_asset()
        self.source.write_bytes(b"do not overwrite")
        other.unlink()
        result = self.invoke("restore", self.repo, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(result["summary"]["downloaded"], 1)
        self.assertEqual(self.source.read_bytes(), b"do not overwrite")

    def test_restore_failure_continues_and_retry_only_downloads_missing(self):
        ref, key = self.uploaded_ref()
        other = self.second_asset()
        saved = self.remote.objects.pop(key)
        self.source.unlink()
        other.unlink()
        result = self.invoke("restore", self.repo, expect=1)
        self.assertEqual(result["summary"]["downloaded"], 1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.remote.objects[key] = saved
        result = self.invoke("restore", self.repo)
        self.assertEqual(result["summary"]["downloaded"], 1)
        self.assertEqual(result["summary"]["skipped"], 1)

    def test_restore_missing_ignore_rules_fail_even_for_existing_file(self):
        self.uploaded_ref()
        (self.repo / ".gitignore").write_text("# no rule\n")
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, "--dry-run", network=False, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.factory.assert_not_called()
        self.assertEqual((self.repo / ".gitignore").read_text(), "# no rule\n")

    def test_restore_wrong_namespace_rejected_offline(self):
        ref, _ = self.uploaded_ref()
        self.refpath.write_bytes(c.json_bytes(ref | {"uri": ref["uri"].replace("project-a", "project-b")}))
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, "--dry-run", network=False, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.factory.assert_not_called()

    def test_restore_requires_directory_and_network_permission_for_missing(self):
        self.uploaded_ref()
        self.source.unlink()
        self.factory.reset_mock()
        self.invoke("restore", self.refpath, "--dry-run", network=False, expect=1)
        self.invoke("restore", self.repo, network=False, expect=1)
        self.assertFalse(self.source.exists())
        self.factory.assert_not_called()

    def test_restore_does_not_cross_nested_repository(self):
        nested = self.repo / "nested"
        nested.mkdir()
        self.run_git("init", "-q", root=nested)
        (nested / "bad.mp4.txt").write_text('{"format": "cloud-storage-link/v1"}')
        result = self.invoke("restore", self.repo, "--dry-run", network=False)
        self.assertEqual(result["summary"]["references"], 0)
        result = self.invoke("restore", nested, "--dry-run", network=False, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)

    def test_restore_from_clean_clone(self):
        self.uploaded_ref()
        self.second_asset()
        self.run_git("add", ".")
        self.run_git("-c", "user.name=Local Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "local fixture")
        clone = self.base / "clone"
        self.run_git("clone", "--no-hardlinks", "-q", str(self.repo), str(clone))
        result = self.invoke("restore", clone)
        self.assertEqual(result["summary"]["downloaded"], 2)
        self.assertEqual(self.run_git("status", "--porcelain", root=clone).stdout, b"")

    def test_restore_tracked_target_is_reported_not_modified(self):
        self.uploaded_ref()
        self.run_git("add", "-f", "--", str(self.source))
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, "--dry-run", network=False, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.factory.assert_not_called()

    def test_restore_interrupt_reports_pending_and_preserves_files(self):
        self.uploaded_ref()
        other = self.second_asset()
        self.source.unlink()
        other.unlink()
        self.remote.on_download = Mock(side_effect=KeyboardInterrupt())
        result = self.invoke("restore", self.repo, expect=1)
        self.assertTrue(result["interrupted"])
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(result["summary"]["pending"], 1)
        self.assertFalse(self.source.exists())
        self.assertFalse(other.exists())

    def test_restore_preview_problem_returns_summary_without_network(self):
        self.uploaded_ref()
        self.source.write_bytes(b"conflicting content")
        other = self.second_asset()
        other.unlink()
        self.factory.reset_mock()
        result = self.invoke("restore", self.repo, "--dry-run", network=False, expect=1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(result["summary"]["pending"], 1)
        self.factory.assert_not_called()
        self.assertFalse(other.exists())


class SDKTests(unittest.TestCase):
    def setUp(self):
        self.block = patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden"))
        self.block.start()
        self.addCleanup(self.block.stop)
        self.env = patch.dict(os.environ, {
            "OSS_PRIVATE_ACCESS_KEY_ID": "test-id", "OSS_PRIVATE_ACCESS_KEY_SECRET": "test-secret",
            "OSS_PRIVATE_SESSION_TOKEN": "test-token", "OSS_PUBLIC_ACCESS_KEY_ID": "public-id",
            "OSS_PUBLIC_ACCESS_KEY_SECRET": "public-secret", "OSS_PUBLIC_SESSION_TOKEN": "public-token"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = c.Config("https://oss-cn-beijing.aliyuncs.com", "cn-beijing", "example-bucket", "test", "project-a")

    def test_adapter_builds_real_sdk_requests_without_network(self):
        import alibabacloud_oss_v2 as sdk
        remote = c.OSS(self.cfg)
        head = sdk.HeadObjectResult(content_length=5, hash_crc64="123", version_id="v1")
        with patch.object(remote.client, "head_object", return_value=head) as call:
            self.assertEqual(remote.head("test/project-a/key", "v1")["size"], 5)
            self.assertEqual(call.call_args.args[0].version_id, "v1")
        uploader = Mock()
        uploader.upload_file.return_value = SimpleNamespace(version_id="v1")
        with patch.object(remote.client, "get_bucket_versioning", return_value=sdk.GetBucketVersioningResult(version_status="Enabled")), patch.object(remote.client, "uploader", return_value=uploader) as create:
            self.assertEqual(remote.upload(Path("file"), "test/project-a/key", Path("checkpoint")), "v1")
            self.assertTrue(create.call_args.kwargs["enable_checkpoint"])
            self.assertTrue(create.call_args.kwargs["leave_parts_on_error"])
            request = uploader.upload_file.call_args.args[0]
            self.assertTrue(request.forbid_overwrite)
            self.assertEqual(request.acl, "private")
        with patch.object(remote.client, "get_object_to_file") as download:
            remote.download("key", "v1", Path("target"))
            self.assertEqual(download.call_args.args[0].version_id, "v1")

    def test_signing_is_real_sdk_local_computation(self):
        remote = c.OSS(self.cfg)
        url = remote.url("test/project-a/file", "v1", 60)
        self.assertTrue(url.startswith("https://example-bucket.oss-cn-beijing.aliyuncs.com/"))
        self.assertIn("x-oss-signature=", url)
        self.assertIn("versionId=v1", url)
        self.assertNotIn("test-secret", url)

    def test_public_upload_inherits_bucket_acl(self):
        import alibabacloud_oss_v2 as sdk
        remote = c.OSS(c.Config(**(self.cfg.__dict__ | {"access": "public", "prefix": ""})))
        uploader = Mock()
        uploader.upload_file.return_value = SimpleNamespace(version_id=None)
        with patch.object(remote.client, "get_bucket_versioning", return_value=sdk.GetBucketVersioningResult()), \
                patch.object(remote.client, "uploader", return_value=uploader):
            remote.upload(Path("file"), "project-a/unique/file", Path("checkpoint"))
        request = uploader.upload_file.call_args.args[0]
        self.assertEqual(request.acl, "default")
        self.assertTrue(request.forbid_overwrite)

    def test_credentials_are_selected_without_cross_user_fallback(self):
        import alibabacloud_oss_v2 as sdk
        for access, aid, secret, token in (("private", "test-id", "test-secret", "test-token"),
                                         ("public", "public-id", "public-secret", "public-token")):
            cfg = c.Config(**(self.cfg.__dict__ | {"access": access}))
            with patch.object(sdk.credentials, "StaticCredentialsProvider", wraps=sdk.credentials.StaticCredentialsProvider) as provider:
                c.OSS(cfg)
                provider.assert_called_once_with(aid, secret, token)
            # Even if generic and the other user's credentials are available, fail closed.
            for field in ("ACCESS_KEY_ID", "ACCESS_KEY_SECRET"):
                with patch.dict(os.environ, {f"OSS_{access.upper()}_{field}": "",
                                            "OSS_ACCESS_KEY_ID": "generic-id", "OSS_ACCESS_KEY_SECRET": "generic-secret"}):
                    with self.assertRaises(c.Error) as caught:
                        c.OSS(cfg)
                    self.assertNotIn(secret, str(caught.exception))

    def test_private_download_requires_credentials_before_request(self):
        with patch.dict(os.environ, {"OSS_PRIVATE_ACCESS_KEY_ID": "", "OSS_PRIVATE_ACCESS_KEY_SECRET": ""}):
            with self.assertRaises(c.Error):
                c.OSS(self.cfg)

    def test_sdk_errors_distinguish_missing_and_forbidden(self):
        import alibabacloud_oss_v2 as sdk
        remote = c.OSS(self.cfg)
        for status, code in ((403, "AccessDenied"), (403, "SecurityTokenExpired"), (404, "NoSuchBucket"), (404, "NoSuchKey")):
            with self.subTest(code=code):
                error = sdk.exceptions.ServiceError(status_code=status, code=code, message="secret-token",
                    request_id="local-test", ec="", timestamp="", request_target="https://example.invalid/?secret=x")
                with patch.object(remote.client, "head_object", side_effect=error):
                    if code == "NoSuchKey":
                        self.assertIsNone(remote.head("key"))
                    else:
                        with self.assertRaises(sdk.exceptions.ServiceError):
                            remote.head("key")
                self.assertNotIn("secret-token", c.safe_error(error))
                self.assertIn(code, c.safe_error(error))

    def test_wrapped_sdk_head_errors_distinguish_missing_and_forbidden(self):
        import alibabacloud_oss_v2 as sdk
        remote = c.OSS(self.cfg)
        for status, code in ((404, "NoSuchKey"), (404, "NoSuchVersion"),
                             (404, "NoSuchBucket"), (403, "AccessDenied")):
            with self.subTest(code=code):
                detail = sdk.exceptions.ServiceError(status_code=status, code=code,
                    message="secret-token", request_id="local-test", ec="", timestamp="", request_target="")
                wrapped = sdk.exceptions.OperationError(name="HeadObject", error=detail)
                with patch.object(remote.client, "head_object", side_effect=wrapped):
                    if code in ("NoSuchKey", "NoSuchVersion"):
                        self.assertIsNone(remote.head("key"))
                    else:
                        with self.assertRaises(sdk.exceptions.OperationError):
                            remote.head("key")
                self.assertNotIn("secret-token", c.safe_error(wrapped))

    def test_real_sdk_multipart_resume_without_network(self):
        """Actual SDK uploader/checkpoint/CRC algorithm, simulated OSS API responses."""
        import alibabacloud_oss_v2 as sdk
        with tempfile.TemporaryDirectory(prefix="csl-multipart-") as directory:
            root = Path(directory)
            source, checkpoint = root / "large.mp4", root / "checkpoints"
            checkpoint.mkdir()
            with source.open("wb") as stream:
                for i in range(20):
                    stream.write(bytes([i]) * c.CHUNK)
            expected = c.fingerprint(source, c.OSS.crc_factory)
            remote = c.OSS(self.cfg)
            parts, requests = {}, []
            fail = [True]

            def upload_part(request):
                requests.append(request.part_number)
                if fail[0] and request.part_number == 2:
                    raise TimeoutError("simulated interruption")
                data = request.body.read()
                crc = c.OSS.crc_factory()
                crc.update(data)
                parts[request.part_number] = (data, str(crc.sum64()))
                return sdk.UploadPartResult(etag=str(request.part_number), hash_crc64=str(crc.sum64()))

            def list_parts(request):
                return sdk.ListPartsResult(bucket=self.cfg.bucket, key=request.key, upload_id="upload-test",
                    is_truncated=False, parts=[sdk.Part(part_number=n, etag=str(n), size=len(data), hash_crc64=crc)
                                               for n, (data, crc) in sorted(parts.items())])

            def complete(request):
                self.assertTrue(request.forbid_overwrite)
                self.assertEqual(b"".join(parts[n][0] for n in sorted(parts)), source.read_bytes())
                result = sdk.CompleteMultipartUploadResult(hash_crc64=expected["crc64"], version_id="v1")
                result.headers = {"x-oss-hash-crc64ecma": expected["crc64"]}
                return result

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(remote.client, "get_bucket_versioning", return_value=sdk.GetBucketVersioningResult(version_status="Enabled")))
                initialize = stack.enter_context(patch.object(remote.client, "initiate_multipart_upload", return_value=sdk.InitiateMultipartUploadResult(upload_id="upload-test")))
                stack.enter_context(patch.object(remote.client, "upload_part", side_effect=upload_part))
                stack.enter_context(patch.object(remote.client, "list_parts", side_effect=list_parts))
                stack.enter_context(patch.object(remote.client, "complete_multipart_upload", side_effect=complete))
                with self.assertRaises(Exception):
                    remote.upload(source, "test/project-a/unique/large.mp4", checkpoint)
                self.assertTrue(list(checkpoint.iterdir()), "checkpoint must stay in designated directory")
                self.assertIn(1, parts)
                requests.clear()
                fail[0] = False
                self.assertEqual(remote.upload(source, "test/project-a/unique/large.mp4", checkpoint), "v1")
                self.assertNotIn(1, requests, "resume must reuse existing first part")
                self.assertEqual(initialize.call_count, 1)


if __name__ == "__main__":
    unittest.main()
