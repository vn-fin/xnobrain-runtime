import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from xnobrain.services.base import ServiceError
from xnobrain.services.organization_artifacts import (
    OrganizationArtifactsServiceMixin,
    completed_room_upload,
    upload_command_artifact,
)


class Agents:
    def __init__(self, root):
        self.root = Path(root)

    def workspace_dir(self, _):
        return self.root

    _workspace_dir = workspace_dir

    def _require_profile(self, _):
        pass

    def _agent_name(self, x):
        return x

    def _workspace_path(self, _, value, require_file=True):
        p = (self.root / str(value)).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError
        return p


class Checkpoints:
    def mutation(self, *_):
        from contextlib import nullcontext

        return nullcontext()


class Service(OrganizationArtifactsServiceMixin):
    def __init__(self, root):
        self.agents = Agents(root)
        self.checkpoints = Checkpoints()

    workspace_file = lambda self, a, p: self.agents._workspace_path(a, p)


class Response:
    status = 200

    def __init__(self, data=b"", headers=None):
        self.data = data
        self.headers = headers or {}

    def read(self, n=-1):
        x = self.data[:n]
        self.data = self.data[n:]
        return x

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class TestArtifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Service(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_inspect_rejects_traversal_and_hashes(self):
        Path(self.tmp.name, "a.txt").write_bytes(b"abc")
        out = self.s.inspect_organization_artifact("a", {"path": "a.txt"})
        self.assertEqual(out["sha256"], hashlib.sha256(b"abc").hexdigest())
        with self.assertRaises(Exception):
            self.s.inspect_organization_artifact("a", {"path": "../x"})

    def test_publish_requires_explicit_approval(self):
        Path(self.tmp.name, "a").write_bytes(b"x")
        with self.assertRaises(ServiceError):
            self.s.publish_organization_artifact("a", {"path": "a", "approved": False})

    def test_multipart_part_requires_etag(self):
        transfer = {
            "url": "https://store/part",
            "method": "PUT",
            "expires_at": "2999-01-01T00:00:00Z",
        }
        with patch(
            "xnobrain.services.organization_artifacts._open",
            return_value=Response(headers={"ETag": '"part-1"'}),
        ):
            self.assertEqual(
                self.s.publish_organization_artifact_part(transfer, b"chunk"), '"part-1"'
            )
        with patch("xnobrain.services.organization_artifacts._open", return_value=Response()):
            with self.assertRaises(ServiceError):
                self.s.publish_organization_artifact_part(transfer, b"chunk")

    def test_import_is_atomic_and_checksum_verified(self):
        data = b"payload"
        body = {
            "file_id": "f",
            "version_id": "v",
            "name": "x",
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "media_type": "text/plain",
            "destination": "runs/input.txt",
            "collision": "cancel",
            "transfer": {
                "url": "https://store/get",
                "method": "GET",
                "expires_at": "2999-01-01T00:00:00Z",
            },
        }
        with patch("xnobrain.services.organization_artifacts._open", return_value=Response(data)):
            out = self.s.import_organization_artifact("a", body)
        self.assertEqual(Path(self.tmp.name, out["path"]).read_bytes(), data)
        self.assertFalse(list(Path(self.tmp.name, "runs").glob(".org-import-*")))

    def test_import_rejects_protected_and_mismatch(self):
        body = {
            "file_id": "f",
            "version_id": "v",
            "name": "x",
            "size_bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "media_type": "x",
            "destination": "skills/x",
            "collision": "cancel",
            "transfer": {
                "url": "https://store/get",
                "method": "GET",
                "expires_at": "2999-01-01T00:00:00Z",
            },
        }
        with self.assertRaises(ServiceError):
            self.s.import_organization_artifact("a", body)


class TestRoomOutputReplay(unittest.IsolatedAsyncioTestCase):
    async def test_restart_after_complete_replays_single_and_multipart_without_uploading(self):
        class ProcessStopped(BaseException):
            pass

        output = b"approved quote"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "quote.txt"
            path.write_bytes(output)
            platform = Service(root)
            artifact = {"artifact_id": "fil_quote", "version_id": "fver_new", "purpose": "output"}
            committed = {
                "upload_id": "upload_quote",
                "file": {"id": "fil_quote"},
                "version": {"id": "fver_new", "scan_state": "ready"},
                "completed_artifact": artifact,
            }
            expiry = "2099-01-01T00:00:00Z"
            for multipart in (False, True):
                with self.subTest(multipart=multipart):
                    partial = {
                        key: value
                        for key, value in committed.items()
                        if key != "completed_artifact"
                    }
                    if multipart:
                        partial["part_size_bytes"] = 7
                        partial["multipart_parts"] = [
                            {
                                "part_number": number,
                                "url": f"https://storage.invalid/part_{number}",
                                "expires_at": expiry,
                            }
                            for number in (1, 2)
                        ]
                    else:
                        partial["transfer"] = {
                            "method": "PUT",
                            "url": "https://storage.invalid/single",
                            "expires_at": expiry,
                        }
                    authorize = AsyncMock(return_value=partial)
                    complete = AsyncMock(side_effect=ProcessStopped)
                    with patch(
                        "xnobrain.services.organization_artifacts._open",
                        return_value=Response(headers={"ETag": "part-receipt"}),
                    ) as put:
                        with self.assertRaises(ProcessStopped):
                            await upload_command_artifact(
                                platform, "big-brother", path, authorize, complete, workspace=root
                            )
                        self.assertEqual(put.call_count, 2 if multipart else 1)
                        self.assertEqual(
                            len(complete.await_args.args[1]["parts"]), 2 if multipart else 0
                        )

                        replay_authorize = AsyncMock(return_value=committed)
                        replay_complete = AsyncMock()
                        replay = await upload_command_artifact(
                            platform,
                            "big-brother",
                            path,
                            replay_authorize,
                            replay_complete,
                            workspace=root,
                        )
                        self.assertEqual(put.call_count, 2 if multipart else 1)
                    self.assertEqual(replay, artifact)
                    replay_authorize.assert_awaited_once_with(authorize.await_args.args[0])
                    replay_complete.assert_not_awaited()

    def test_ready_receipt_must_match_authorized_artifact_version(self):
        receipt = {"artifact_id": "fil_quote", "version_id": "fver_new", "purpose": "output"}
        upload = {
            "file": {"id": "fil_quote"},
            "version": {"id": "fver_new", "scan_state": "ready"},
            "completed_artifact": receipt,
        }
        self.assertEqual(completed_room_upload(upload), receipt)
        for changed in (
            {"artifact_id": "fil_other"},
            {"version_id": "fver_old"},
            {"purpose": "input"},
        ):
            with self.assertRaises(ValueError):
                completed_room_upload({**upload, "completed_artifact": {**receipt, **changed}})
        with self.assertRaises(ValueError):
            completed_room_upload(
                {**upload, "version": {"id": "fver_new", "scan_state": "pending"}}
            )


class TestTransferOrigins(unittest.TestCase):
    transfer = {"method": "PUT", "expires_at": "2999-01-01T00:00:00Z"}

    def test_plain_http_requires_a_configured_local_origin(self):
        from xnobrain.services import organization_artifacts

        url = "http://app.dev.xnobrain:5173/xnobrain/storage/object"
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ServiceError) as raised:
                organization_artifacts._open({**self.transfer, "url": url})
        self.assertEqual(raised.exception.code, "invalid_transfer_authorization")
        origins = {"RUNTIME_ORGANIZATION_TRANSFER_HTTP_ORIGINS": "http://app.dev.xnobrain:5173"}
        with (
            patch.dict("os.environ", origins, clear=True),
            patch.object(organization_artifacts, "urlopen", return_value="opened") as opened,
        ):
            self.assertEqual(organization_artifacts._open({**self.transfer, "url": url}), "opened")
            # A configured origin never admits a look-alike host.
            with self.assertRaises(ServiceError):
                organization_artifacts._open(
                    {**self.transfer, "url": "http://app.dev.xnobrain:5173.evil/x"}
                )
        opened.assert_called_once()
