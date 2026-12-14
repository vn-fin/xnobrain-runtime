"""Team Room HTTP contracts exercised through native run admission and storage."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from xnobrain.integrations import kanban
from xnobrain.integrations.team_room_isolation import constrain_tools
from xnobrain.repositories.base import StoreError
from xnobrain.services.team_rooms import TeamRoomService
from xnobrain.services.workspace_upload import WORKSPACE_UPLOAD_CHUNK_BYTES
from xnobrain.tests.test_conversation_runs import sse
from xnobrain.tests.test_team_runs import _TeamRunBase
from xnobrain.trusted_context import TrustedRequestContext

BASE = "/xnobrain/api/runtime/v1/teams"


class TeamRoomTests(_TeamRunBase):
    async def asyncSetUp(self):
        self.room_environment = patch.dict(
            os.environ,
            {
                "RUNTIME_WORKSPACE_ID": "",
                "FT_ENABLE_TEAM_ROOM_CONVERSATIONS": "on",
                "HERMES_KANBAN_HOME": str(self.root),
            },
        )
        self.room_environment.start()
        self.service = self.composition.service
        seed_skills = patch.object(self.service.agents, "_seed_bundled_skills")
        seed_skills.start()
        self.addCleanup(seed_skills.stop)
        self.budget = AsyncMock(return_value={"remaining_usd": 10})
        self.service.analytics.require_execution_budget = self.budget
        self.calls = []
        self.hold = {}
        self.cancelled = []
        self.service.agents.chat_stream = self.inference

    async def asyncTearDown(self):
        await self.service.team_rooms.shutdown()
        await self.service.team_runs.shutdown()
        await self.service.conversation_runs.shutdown()
        self.room_environment.stop()

    async def inference(self, agent_id, request):
        prompt = request["input"]
        run_id = request["run_id"]
        self.calls.append((agent_id, prompt, request["conversation_id"]))
        history = json.loads(
            prompt.split("Room history (JSON): ", 1)[1].split("\nSelected source", 1)[0]
        )
        task = prompt.split("Current room request:\n", 1)[1]
        yield sse({"event": "run.started", "run_id": run_id, "timestamp": 100})
        try:
            for phrase, gate in self.hold.items():
                if phrase in task:
                    await gate.wait()
            if "Generate marker" in task:
                output = "stock-report: mango 173\nwarehouse east\nwarehouse west"
            elif "Recall marker" in task:
                output = (
                    "stock-report: mango 173"
                    if any("mango 173" in row["text"] for row in history)
                    else "no saved marker"
                )
            else:
                output = "Completed by " + agent_id
            yield sse(
                {"event": "run.completed", "run_id": run_id, "output": output, "timestamp": 101}
            )
        except asyncio.CancelledError:
            self.cancelled.append(run_id)
            raise

    async def make_rooms(self, client):
        members = []
        for name in ("Join", "Scout", "Sale"):
            response = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"display_name": name}
            )
            self.assertEqual(response.status_code, 201, response.text)
            members.append(response.json()["data"]["id"])
        paths = []
        for name in ("Old Team", "New Team"):
            response = await client.post(
                BASE,
                json={
                    "name": name,
                    "orchestrator_id": members[0],
                    "members": [
                        {"agent_id": members[1], "role": "scout"},
                        {"agent_id": members[2], "role": "sales"},
                    ],
                },
            )
            self.assertEqual(response.status_code, 201, response.text)
            paths.append(f"{BASE}/{response.json()['data']['id']}/room")
        return paths, members

    async def send(self, client, room, key, text, **params):
        return await client.post(
            room + "/messages",
            json={"client_message_id": key, "text": text, **params},
            headers={"Idempotency-Key": key},
        )

    async def data(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    async def wait_for_turn(self, client, room, turn_id, expected):
        async with asyncio.timeout(45):
            while True:
                snapshot = await self.data(await client.get(room))
                turn = next(value for value in snapshot["turns"] if value["id"] == turn_id)
                if turn["status"] == expected:
                    return snapshot, turn
                if turn["status"] in {"failed", "completed", "cancelled"}:
                    self.fail(f"Expected {expected}, got {turn}")
                await asyncio.sleep(0.03)

    async def test_unassigned_brain_mentions_do_not_fall_back_to_the_lead(self):
        async with self.client() as client:
            agent = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"display_name": "Big"}
            )
            self.assertEqual(agent.status_code, 201, agent.text)
            leader = agent.json()["data"]["id"]
            created = await client.post(
                BASE, json={"name": "Member-led team", "orchestrator_id": leader}
            )
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(
                created.json()["data"]["description"],
                "A coordinated team of 1 agent for multi-stage work.",
            )
            team_path = f"{BASE}/{created.json()['data']['id']}"
            room = f"{team_path}/room"

            for index, (text, options) in enumerate(
                [
                    ("@BigBrother hi", {}),
                    ("@Brain hi", {}),
                    ("@big-brother hi", {}),
                    ("Hi", {"mention_agent_id": "big-brother"}),
                ]
            ):
                blocked = await self.send(client, room, f"blocked-{index}", text, **options)
                self.assertEqual(blocked.status_code, 403, blocked.text)
                self.assertEqual(blocked.json()["data"]["code"], "room_agent_not_runnable")
            snapshot = await self.data(await client.get(room))
            self.assertEqual(snapshot["messages"], [])
            self.assertEqual(snapshot["turns"], [])
            self.assertEqual(
                [member["agent_id"] for member in snapshot["room"]["members"]], [leader]
            )
            self.assertEqual(self.calls, [])

            accepted = await self.data(await self.send(client, room, "hello", "Hi"))
            snapshot, turn = await self.wait_for_turn(
                client, room, accepted["turns"][0]["id"], "completed"
            )
            self.assertEqual(turn["agent_id"], leader)
            self.assertEqual(snapshot["messages"][-1]["agent_id"], leader)
            self.assertEqual([agent_id for agent_id, *_ in self.calls], [leader])

            await self.data(
                await client.put(
                    team_path,
                    json={
                        "name": "Member-led team",
                        "orchestrator_id": leader,
                        "members": [{"agent_id": "big-brother", "role": "reviewer"}],
                    },
                )
            )
            accepted = await self.data(await self.send(client, room, "native", "@Brain hi"))
            snapshot, turn = await self.wait_for_turn(
                client, room, accepted["turns"][-1]["id"], "completed"
            )
            self.assertEqual(turn["agent_id"], "big-brother")
            self.assertEqual(snapshot["messages"][-1]["agent_id"], "big-brother")
            self.assertEqual([agent_id for agent_id, *_ in self.calls], [leader, "big-brother"])

    async def test_disabling_a_new_role_is_rejected_but_legacy_teams_can_be_renamed(self):
        body = {
            "name": "Legacy Team",
            "orchestrator_id": "big-brother",
            "members": [{"agent_id": "big-brother", "role": "reviewer", "enabled": False}],
        }
        async with self.client() as client:
            denied = await client.post(BASE, json=body)
            self.assertEqual(denied.status_code, 400, denied.text)
            self.assertEqual(denied.json()["error"]["code"], "invalid_team_role")

            created = await client.post(
                BASE, json={"name": body["name"], "orchestrator_id": body["orchestrator_id"]}
            )
            self.assertEqual(created.status_code, 201, created.text)
            team_id = created.json()["data"]["id"]
            path = f"{BASE}/{team_id}"
            denied = await client.put(path, json=body)
            self.assertEqual(denied.status_code, 400, denied.text)

            legacy = self.service.repository.get_team(team_id)
            self.service.repository.put_team({**legacy, "members": body["members"]})
            renamed = await self.data(await client.put(path, json={**body, "name": "Renamed"}))
            self.assertEqual(renamed["name"], "Renamed")
            self.assertEqual(renamed["orchestrator_id"], "big-brother")
            self.assertFalse(renamed["members"][0]["enabled"])

    async def test_workspace_upload_and_two_agents_share_only_their_room(self):
        marker = "Bản gốc 137"
        edited = "Bản đã kiểm tra 137"
        stages = []

        async def inference(agent_id, body):
            self.assertTrue(body["_room_isolated"])
            agent = SimpleNamespace(
                tools=[{"function": {"name": name}} for name in ("read_file", "write_file")],
                _invoke_tool=lambda *_: self.fail("Agent fallback tools must not read room files"),
            )
            constrain_tools(
                agent,
                body["toolsets"],
                body["_room_file_workspace"],
                body["_room_file_root"],
                guard=body["_room_workspace_guard"],
            )

            def call(name, **parameters):
                return json.loads(agent._invoke_tool(name, parameters))

            stages.append(agent_id)
            yield sse({"event": "run.started", "run_id": body["run_id"]})
            entries = call("list_files", path="notes")
            result = call("read_file", path="notes/upload.txt")
            task = body["input"].split("Current room request:\n", 1)[1]
            if task.startswith("Edit uploaded sheet"):
                self.assertEqual(entries["entries"][0]["path"], "notes/upload.txt")
                self.assertEqual(result["content"], f"1|{marker}\n")
                output = call("write_file", path="notes/upload.txt", content=edited)
                self.assertEqual(output["bytes_written"], len(edited.encode()))
            response = result.get("content") or result["code"]
            yield sse({"event": "run.completed", "run_id": body["run_id"], "output": response})

        self.service.agents.chat_stream = inference
        async with self.client() as client:
            (first, second), (leader, scout, _) = await self.make_rooms(client)
            workspace = first + "/workspace"
            initial = await self.data(await client.get(workspace))
            self.assertEqual(initial["entries"], [])
            raw = marker.encode()
            upload = await client.post(
                workspace + "/upload/chunk",
                data={
                    "path": "notes",
                    "file_name": "upload.txt",
                    "upload_id": "ui-one",
                    "chunk_index": "0",
                    "total_chunks": "1",
                    "total_size": str(len(raw)),
                },
                files={"chunk": ("upload.txt", raw, "text/plain")},
            )
            self.assertEqual(upload.status_code, 201, upload.text)
            receipt = upload.json()["data"]
            self.assertEqual(
                (receipt["team_id"], receipt["path"], receipt["size_bytes"]),
                (initial["team_id"], "notes/upload.txt", len(raw)),
            )
            self.assertIs(receipt["complete"], True)

            async def turn(room, key, text, **parameters):
                sent = await self.data(await self.send(client, room, key, text, **parameters))
                snapshot, _ = await self.wait_for_turn(
                    client, room, sent["turns"][-1]["id"], "completed"
                )
                return snapshot["messages"][-1]["text"].strip()

            self.assertEqual(await turn(first, "edit", "Edit uploaded sheet"), f"1|{marker}")
            self.assertEqual(
                await turn(first, "scout", "Read the latest file", mention_agent_id=scout),
                f"1|{edited}",
            )
            self.assertEqual(
                await turn(second, "other", "Read the latest file", mention_agent_id=scout),
                "workspace_path_not_found",
            )
            self.assertEqual(stages, [leader, scout, scout])
            downloaded = await client.get(workspace + "/file", params={"path": "notes/upload.txt"})
            self.assertEqual(downloaded.content, edited.encode())
            self.assertEqual(downloaded.headers["cache-control"], "private, no-store")
            self.assertEqual(
                await self.data(await client.get(second + "/workspace")),
                {**initial, "team_id": second.split("/")[-2]},
            )
            actual = self.data_dir / "team-rooms" / initial["team_id"] / "notes" / "upload.txt"
            self.assertEqual(actual.read_bytes(), downloaded.content)

    async def test_workspace_mutations_boundaries_and_resumable_upload_namespace(self):
        async with self.client() as client:
            (room_a, room_b), _ = await self.make_rooms(client)
            first, second = (room + "/workspace" for room in (room_a, room_b))

            async def post(target, action, path, **fields):
                return await client.post(target + "/" + action, json={"path": path, **fields})

            self.assertEqual(
                (await post(first, "create", "folder", type="directory")).status_code, 201
            )
            self.assertEqual(
                (
                    await post(first, "create", "folder/text.txt", type="file", content="old")
                ).status_code,
                201,
            )
            self.assertEqual(
                (await post(first, "create", "folder/text.txt", type="file")).status_code, 409
            )
            self.assertEqual(
                (await post(first, "write", "folder/text.txt", content="new")).status_code, 200
            )
            self.assertEqual(
                (await post(first, "rename", "folder/text.txt", new_name="word.txt")).status_code,
                200,
            )
            moved = await client.get(first + "/file", params={"path": "folder/word.txt"})
            self.assertEqual((moved.status_code, moved.content), (200, b"new"))
            preview = await client.get(first + "/preview", params={"path": "folder/word.txt"})
            self.assertEqual(preview.status_code, 415)
            self.assertEqual(preview.json()["data"]["code"], "workspace_preview_unsupported")

            team = room_a.split("/")[-2]
            current = self.data_dir / "team-rooms" / team
            outside = self.data_dir / "unrelated.txt"
            outside.write_text("test fixture only", encoding="utf-8")
            (current / "symbolic").symlink_to(outside)
            os.link(outside, current / "hardlink")
            listing = await self.data(await client.get(first))
            self.assertEqual([entry["name"] for entry in listing["entries"]], ["folder"])
            for path in (
                "symbolic",
                "hardlink",
                "../unrelated.txt",
                "%2e%2e/unrelated.txt",
                str(outside),
            ):
                with self.subTest(path=path):
                    self.assertIn(
                        (await client.get(first + "/file", params={"path": path})).status_code,
                        {400, 403, 404},
                    )
                    self.assertIn(
                        (await post(first, "write", path, content="fail")).status_code,
                        {400, 403, 404},
                    )
            self.assertEqual(outside.read_text(encoding="utf-8"), "test fixture only")
            self.assertEqual((await post(first, "delete", ".")).status_code, 400)
            self.assertEqual((await post(first, "delete", "folder")).status_code, 200)
            self.assertEqual((await client.get(first, params={"path": "folder"})).status_code, 404)

            chunk_size = WORKSPACE_UPLOAD_CHUNK_BYTES

            async def chunk(target, index, content):
                return await client.post(
                    target + "/upload/chunk",
                    data={
                        "path": "",
                        "file_name": "binary.bin",
                        "upload_id": "same-key",
                        "chunk_index": str(index),
                        "total_chunks": "2",
                        "total_size": str(chunk_size + 1),
                    },
                    files={"chunk": ("part", content, "application/octet-stream")},
                )

            self.assertFalse(
                (await self.data(await chunk(first, 0, b"a" * chunk_size)))["complete"]
            )
            self.assertFalse(
                (await self.data(await chunk(second, 0, b"b" * chunk_size)))["complete"]
            )
            self.assertEqual((await chunk(first, 0, b"oversize" * chunk_size)).status_code, 413)
            self.assertFalse(
                (await self.data(await chunk(first, 0, b"a" * chunk_size)))["complete"]
            )
            for target, byte in ((first, b"a"), (second, b"b")):
                self.assertEqual((await chunk(target, 1, byte)).status_code, 201)
                downloaded = await client.get(target + "/file", params={"path": "binary.bin"})
                self.assertEqual(downloaded.content, byte * (chunk_size + 1))

            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.service.team_room_workspace.list(
                    team, TrustedRequestContext(organization_id="org_other"), ""
                )
            with patch.dict(os.environ, {"FT_ENABLE_TEAM_ROOM_CONVERSATIONS": "invalid"}):
                self.assertEqual((await client.get(first)).status_code, 404)
                self.assertEqual(
                    (await client.get(first + "/file", params={"path": "binary.bin"})).status_code,
                    404,
                )
            self.assertEqual((await client.get(BASE + "/missing/room/workspace")).status_code, 404)

    async def test_workspace_tools_respect_role_workflow_and_live_revocation(self):
        release = asyncio.Event()
        invocations = []

        async def inference(agent_id, body):
            agent = SimpleNamespace(
                tools=[],
                _invoke_tool=lambda *_: self.fail("Room file tools must stay scoped"),
            )
            constrain_tools(
                agent,
                body["toolsets"],
                body.get("_room_file_workspace"),
                body.get("_room_file_root"),
                guard=body.get("_room_workspace_guard"),
            )
            yield sse({"event": "run.started", "run_id": body["run_id"]})
            if "Hold access" in body["input"]:
                await release.wait()
            result = json.loads(agent._invoke_tool("read_file", {"path": "report.txt"}))
            invocations.append((agent_id, "read_file" in agent.valid_tool_names, result))
            yield sse(
                {"event": "run.completed", "run_id": body["run_id"], "output": "Report checked"}
            )

        self.service.agents.chat_stream = inference
        async with self.client() as client:
            (room, _), (leader, scout, _) = await self.make_rooms(client)
            definition = room.removesuffix("/room")
            team = await self.data(await client.get(definition))
            team["coordinator_allowed_tools"] = ["file"]
            team["synthesis_allowed_tools"] = ["todo"]
            team["members"][0]["allowed_tools"] = ["file", "todo"]
            team["workflow"] = [
                {
                    "id": "review",
                    "agent_id": scout,
                    "task": "Check the report",
                    "allowed_tools": ["todo"],
                }
            ]
            await self.data(await client.put(definition, json=team))
            created = await client.post(
                room + "/workspace/create",
                json={"path": "report.txt", "type": "file", "content": "Team report"},
            )
            self.assertEqual(created.status_code, 201, created.text)

            accepted = await self.data(await self.send(client, room, "hold", "Hold access"))
            turn = accepted["turns"][-1]["id"]
            await self.wait_for_turn(client, room, turn, "running")
            team["coordinator_allowed_tools"] = ["todo"]
            await self.data(await client.put(definition, json=team))
            release.set()
            await self.wait_for_turn(client, room, turn, "completed")
            self.assertEqual(invocations[0][:2], (leader, True))
            self.assertEqual(invocations[0][2]["code"], "room_agent_not_runnable")

            for key, message in (
                ("leader", "Read report.txt"),
                ("scout", "@Scout Read report.txt"),
                ("workflow", "Check stock then report"),
            ):
                accepted = await self.data(await self.send(client, room, key, message))
                await self.wait_for_turn(client, room, accepted["turns"][-1]["id"], "completed")
            self.assertEqual(
                [(agent_id, can_read) for agent_id, can_read, _ in invocations[1:]],
                [(leader, False), (scout, True), (leader, False), (scout, False), (leader, False)],
            )
            self.assertEqual(invocations[2][2]["content"], "1|Team report\n")
            for index in (1, 3, 4, 5):
                self.assertNotIn("content", invocations[index][2])

    async def test_team_crud_keeps_room_history_and_emits_definition_revisions(self):
        async with self.client() as reader, self.client() as editor:
            (room, other_room), (join, scout, sale) = await self.make_rooms(editor)
            team_path = room.removesuffix("/room")
            team = await self.data(await reader.get(team_path))
            empty = await self.data(await reader.get(room))
            other = await self.data(await reader.get(other_room))
            self.assertEqual(team["workflow"], [])
            self.assertEqual(empty["messages"], [])

            request = SimpleNamespace(
                path_params={"team_id": team["id"]},
                headers={},
                query_params={"after": str(empty["revision"])},
                is_disconnected=AsyncMock(return_value=False),
            )
            stream = await self.composition.handlers.team_room_event_stream(request)
            events = stream.body_iterator
            next_event = asyncio.create_task(anext(events))
            try:
                await asyncio.sleep(0)
                edited = await self.data(
                    await editor.put(
                        team_path,
                        json={**team, "name": "Renamed Team", "members": team["members"][:1]},
                    )
                )
                frame = await asyncio.wait_for(next_event, timeout=2)
                self.assertIn("event: room.updated", frame)
                self.assertEqual(
                    json.loads(frame.split("data: ", 1)[1]),
                    {"room_id": empty["room"]["room_id"], "revision": empty["revision"] + 1},
                )
            finally:
                if not next_event.done():
                    next_event.cancel()
                    await asyncio.gather(next_event, return_exceptions=True)
                await events.aclose()

            changed = await self.data(await reader.get(room))
            self.assertEqual(changed["revision"], empty["revision"] + 1)
            self.assertEqual(changed["room"]["name"], "Renamed Team")
            self.assertEqual(
                [member["agent_id"] for member in changed["room"]["members"]], [join, scout]
            )
            self.assertEqual(changed["messages"], [])

            sent = await self.data(await self.send(editor, room, "hi", "hi"))
            saved, _ = await self.wait_for_turn(reader, room, sent["turns"][0]["id"], "completed")
            message_id = saved["messages"][-1]["id"]
            pinned = await self.data(await editor.put(f"{room}/pins/{message_id}"))
            workflow = [{"id": "inspect", "task": "Inspect the sample", "agent_id": scout}]
            payload = {**edited, "members": team["members"], "workflow": workflow}
            defined = await self.data(await editor.put(team_path, json=payload))
            self.assertEqual(defined["id"], team["id"])
            self.assertEqual(defined["created_at"], team["created_at"])
            self.assertEqual([row["agent_id"] for row in defined["members"]], [scout, sale])
            self.assertEqual(defined["workflow"][0]["agent_id"], scout)

            self.service.team_rooms = TeamRoomService(self.service)
            reloaded = await self.data(await reader.get(room))
            self.assertEqual(await self.data(await reader.get(team_path)), defined)
            self.assertEqual(reloaded["revision"], pinned["revision"] + 1)
            self.assertEqual(reloaded["room"]["room_id"], pinned["room"]["room_id"])
            self.assertEqual(reloaded["room"]["last_message"], pinned["room"]["last_message"])
            self.assertEqual(reloaded["messages"], pinned["messages"])
            self.assertEqual(reloaded["pinned_message_ids"], [message_id])

            await self.data(await editor.put(team_path, json=payload))
            invalid = await editor.put(team_path, json={**payload, "members": []})
            self.assertEqual(invalid.status_code, 400, invalid.text)
            with patch.object(
                self.service.repository,
                "atomic_yaml",
                side_effect=StoreError("write failed", status=500),
            ):
                failed = await editor.put(team_path, json={**payload, "name": "Unsaved Team"})
            self.assertEqual(failed.status_code, 500, failed.text)
            self.assertEqual(await self.data(await reader.get(room)), reloaded)
            self.assertEqual(await self.data(await reader.get(other_room)), other)

            await self.data(await editor.delete(team_path))
            missing = await reader.get(room)
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(missing.json()["data"]["code"], "room_not_found")
            self.assertEqual(await self.data(await reader.get(other_room)), other)

    async def test_unpinned_memory_reload_and_team_isolation(self):
        async with self.client() as client:
            (room_a, room_b), (join, scout, _) = await self.make_rooms(client)
            before = await self.data(await client.get(BASE + "/rooms"))
            self.assertEqual(len(before), 2)
            self.assertTrue(all(row["last_message"] is None for row in before))
            sent = await self.data(await self.send(client, room_a, "hi", "hi"))
            self.assertEqual(sent["turns"][0]["agent_id"], join)
            await self.wait_for_turn(client, room_a, sent["turns"][0]["id"], "completed")
            sent = await self.data(
                await self.send(client, room_a, "stock", "@Scout Generate marker")
            )
            done, _ = await self.wait_for_turn(client, room_a, sent["turns"][-1]["id"], "completed")
            self.assertEqual(done["messages"][-1]["agent_id"], scout)
            self.assertIn("mango 173", done["messages"][-1]["text"])
            self.assertEqual(done["pinned_message_ids"], [])
            self.service.team_rooms = TeamRoomService(self.service)
            self.assertEqual(await self.data(await client.get(room_a)), done)

            for path, expected in (
                (room_a, "stock-report: mango 173"),
                (room_b, "no saved marker"),
            ):
                sent = await self.data(await self.send(client, path, "recall", "Recall marker"))
                snapshot, _ = await self.wait_for_turn(
                    client, path, sent["turns"][-1]["id"], "completed"
                )
                self.assertEqual(snapshot["messages"][-1]["text"], expected)
                self.assertEqual(snapshot["room"]["last_message"]["text"], expected)
            self.assertEqual([row[0] for row in self.calls], [join, scout, join, join])
            self.assertEqual(len({row[2] for row in self.calls}), 4)
            for row in self.calls:
                self.assertTrue(row[2].startswith("room-session-"))
            leaked = await client.get(
                f"/xnobrain/api/runtime/v1/conversations/{self.calls[0][2]}/detail",
                params={"agent": join},
            )
            self.assertEqual(leaked.status_code, 404)
            sessions = await self.data(
                await client.get("/xnobrain/api/runtime/v1/conversations", params={"agent": join})
            )
            self.assertNotIn(self.calls[0][2], json.dumps(sessions))
            self.assertEqual(self.service.repository.list_team_runs(before[0]["team_id"]), [])

    async def test_idempotency_budget_and_cancellation_target_exact_turn(self):
        async with self.client() as client:
            (room_a, room_b), (_, scout, _) = await self.make_rooms(client)
            self.hold.update({"Hold A": asyncio.Event(), "Hold B": asyncio.Event()})
            same = await asyncio.gather(
                self.send(client, room_a, "same", "@Scout Hold A"),
                self.send(client, room_a, "same", "@Scout Hold A"),
            )
            left = [await self.data(response) for response in same]
            self.assertEqual(left[0]["turns"], left[1]["turns"])
            first = left[0]["turns"][0]["id"]
            _, active = await self.wait_for_turn(client, room_a, first, "running")
            self.assertEqual(active["active_agent_ids"], [scout])
            self.budget.return_value = {"remaining_usd": 0.01}
            denied = await self.send(client, room_b, "same", "@Scout Hold B")
            self.assertEqual(denied.status_code, 429, denied.text)
            self.assertEqual(denied.json()["data"]["code"], "room_budget_exhausted")
            self.assertEqual((await self.data(await client.get(room_b)))["messages"], [])
            self.budget.return_value = {"remaining_usd": 10}
            right = await self.data(await self.send(client, room_b, "same", "@Scout Hold B"))
            second = right["turns"][0]["id"]
            await self.wait_for_turn(client, room_b, second, "running")

            mismatch = await self.send(client, room_a, "same", "changed")
            self.assertEqual(mismatch.status_code, 409, mismatch.text)
            self.assertEqual(mismatch.json()["data"]["code"], "room_idempotency_conflict")
            cross = await client.post(room_b + f"/turns/{first}/cancel")
            self.assertEqual(cross.status_code, 404)
            await self.data(await client.post(room_a + f"/turns/{first}/cancel"))
            stopped, _ = await self.wait_for_turn(client, room_a, first, "cancelled")
            self.assertTrue(stopped["turns"][0]["cancel_requested"])
            retry = await self.data(await self.send(client, room_a, "same", "@Scout Hold A"))
            self.assertEqual(retry, stopped)
            self.assertEqual(len(self.cancelled), 1)
            self.hold["Hold B"].set()
            await self.wait_for_turn(client, room_b, second, "completed")
            self.assertEqual(len(self.calls), 2)

    async def test_reply_versions_pins_and_sse_replay(self):
        async with self.client() as client:
            (room, _), _ = await self.make_rooms(client)
            for key, text in (("one", "Create quote for An"), ("two", "Create quote for Binh")):
                accepted = await self.data(await self.send(client, room, key, text))
                saved, _ = await self.wait_for_turn(
                    client, room, accepted["turns"][-1]["id"], "completed"
                )
            replies = [row for row in saved["messages"] if row["role"] == "agent"]
            ambiguous = await self.send(client, room, "choose", "Edit the quote")
            self.assertEqual(ambiguous.status_code, 409)
            self.assertEqual(ambiguous.json()["data"]["code"], "room_target_ambiguous")
            self.assertEqual(len(ambiguous.json()["data"]["candidates"]), 2)
            pinned = await self.data(await client.put(room + "/pins/" + replies[0]["id"]))
            repeated = await self.data(await client.put(room + "/pins/" + replies[0]["id"]))
            self.assertEqual(pinned, repeated)
            unpinned = await self.data(await client.delete(room + "/pins/" + replies[0]["id"]))
            self.assertEqual(unpinned["revision"], pinned["revision"] + 1)
            draft = await self.data(
                await self.send(
                    client,
                    room,
                    "picked",
                    "Edit the quote",
                    reply_to_message_id=replies[0]["id"],
                    artifact_ref=replies[0]["artifact_ref"],
                )
            )
            revised, _ = await self.wait_for_turn(
                client, room, draft["turns"][-1]["id"], "completed"
            )
            self.assertEqual(revised["messages"][-2]["reply_to_message_id"], replies[0]["id"])
            self.assertEqual(
                revised["messages"][-1]["artifact_ref"]["id"], replies[0]["artifact_ref"]["id"]
            )
            self.assertNotEqual(
                revised["messages"][-1]["artifact_ref"]["version"],
                replies[0]["artifact_ref"]["version"],
            )
            self.assertIn(replies[0]["artifact_ref"]["version"], self.calls[-1][1])

            last = revised["revision"]
            team_id = revised["room"]["team_id"]
            request = SimpleNamespace(
                path_params={"team_id": team_id},
                headers={},
                query_params={"after": str(last - 2)},
                is_disconnected=AsyncMock(return_value=False),
            )
            stream = await self.composition.handlers.team_room_event_stream(request)
            reader = stream.body_iterator
            try:
                for revision in (last - 1, last):
                    frame = await anext(reader)
                    self.assertIn("event: room.updated", frame)
                    self.assertIn(f"id: {revision}\n", frame)
                    data = json.loads(frame.split("data: ", 1)[1])
                    self.assertEqual(
                        data, {"room_id": revised["room"]["room_id"], "revision": revision}
                    )
            finally:
                await reader.aclose()

    async def test_revision_prefers_one_verified_workspace_file_over_prior_results(self):
        async with self.client() as client:
            (room, other_room), _ = await self.make_rooms(client)
            for key, text in (
                ("first", "Create quote for An"),
                ("second", "Create quote for Binh"),
            ):
                accepted = await self.data(await self.send(client, room, key, text))
                saved, _ = await self.wait_for_turn(
                    client, room, accepted["turns"][-1]["id"], "completed"
                )
            prior = saved["messages"][1]
            for path, location in (
                ("báo-cáo/giá.txt", room),
                ("báo cáo/giá mới.txt", room),
                ("private/sales.txt", other_room),
            ):
                response = await client.post(
                    location + "/workspace/create", json={"path": path, "type": "file"}
                )
                self.assertEqual(response.status_code, 201, response.text)

            for index, text in enumerate(
                ("sửa bản trước", "Edit private/sales.txt", 'Edit "../private/sales.txt"'),
            ):
                ambiguous = await self.send(client, room, f"ambiguous-{index}", text)
                self.assertEqual(ambiguous.status_code, 409, ambiguous.text)
                self.assertEqual(ambiguous.json()["data"]["code"], "room_target_ambiguous")
            self.assertEqual(await self.data(await client.get(room)), saved)

            with patch(
                "xnobrain.repositories.team_room_workspace.TeamRoomWorkspace.list",
                side_effect=AssertionError("Room admission must not enumerate the workspace"),
            ):
                for index, (text, path) in enumerate(
                    (
                        ("sửa báo-cáo/giá.txt", "báo-cáo/giá.txt"),
                        ("Edit `workspace/báo cáo/giá mới.txt`", "báo cáo/giá mới.txt"),
                        ('Edit "báo cáo/giá mới.txt"', "báo cáo/giá mới.txt"),
                    ),
                ):
                    accepted = await self.data(await self.send(client, room, f"file-{index}", text))
                    await self.wait_for_turn(client, room, accepted["turns"][-1]["id"], "completed")
                    self.assertNotIn("reply_to_message_id", accepted["messages"][-1])
                    self.assertIn(
                        f'Selected source (JSON): {{"workspace_path": "{path}"}}', self.calls[-1][1]
                    )

            with patch.object(
                self.service.team_room_workspace,
                "resolve_file",
                side_effect=AssertionError("Explicit reply takes precedence"),
            ):
                accepted = await self.data(
                    await self.send(
                        client,
                        room,
                        "reply",
                        "sửa báo-cáo/giá.txt",
                        reply_to_message_id=prior["id"],
                        artifact_ref=prior["artifact_ref"],
                    )
                )
            self.assertEqual(accepted["messages"][-1]["reply_to_message_id"], prior["id"])
            self.assertEqual(accepted["messages"][-1]["artifact_ref"], prior["artifact_ref"])

    async def test_real_team_dag_and_status_path(self):
        async with self.client() as client:
            (room, other_room), (join, scout, sale) = await self.make_rooms(client)
            state = await self.data(await client.get(room))
            team_id = state["room"]["team_id"]
            work_path = "/xnobrain/api/runtime/v1/kanban/boards/default/tasks"
            review_tasks = []
            for path, title in ((room, "Approve sample quote"), (other_room, "Other Team quote")):
                detail = await self.data(await client.get(path))
                created = await client.post(
                    work_path,
                    json={
                        "title": title,
                        "description": title,
                        "status": "todo",
                        "team_id": detail["room"]["team_id"],
                    },
                )
                self.assertEqual(created.status_code, 201, created.text)
                review_tasks.append(created.json()["data"]["team"]["synthesis_task_id"])
            with kanban.connection("default") as connection:
                connection.executemany(
                    "UPDATE tasks SET status = 'review' WHERE id = ?",
                    ((task_id,) for task_id in review_tasks),
                )
                connection.commit()
            result = await self.data(await self.send(client, room, "status", "Còn gì chờ duyệt?"))
            answer = result["messages"][-1]["text"]
            self.assertIn(f"/kanban/boards/default/tasks/{review_tasks[0]}", answer)
            self.assertNotIn(review_tasks[1], answer)
            self.assertEqual(len(self.calls), 0)
            sent = await self.data(
                await self.send(client, room, "team", "Check stock then make a quote")
            )
            turn = sent["turns"][-1]
            snapshot, completed = await self.wait_for_turn(client, room, turn["id"], "completed")
            self.assertEqual([row[0] for row in self.calls], [join, scout, sale, join])
            self.assertIn("Upstream results:", self.calls[2][1])
            self.assertEqual(completed["active_agent_ids"], [])
            # Main stream renders only the final synthesized answer; intermediate
            # step outputs remain on the Team Run record.
            self.assertEqual(
                [row["agent_id"] for row in snapshot["messages"] if row["role"] == "agent"],
                [join],
            )
            run = await self.data(await client.get(f"{BASE}/{team_id}/runs/{turn['run_id']}"))
            self.assertEqual(run["status"], "completed")
            self.assertEqual([step["agent_id"] for step in run["steps"]], [scout, sale])

    async def test_org_context_and_unavailable_member_are_denied_before_write(self):
        async with self.client() as client:
            (room, _), _ = await self.make_rooms(client)
            state = await self.data(await client.get(room))
            denied = await self.send(client, room, "unknown", "@Unknown check this")
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["data"]["code"], "room_agent_not_runnable")
            self.assertEqual(await self.data(await client.get(room)), state)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.service.team_rooms.snapshot(
                    state["room"]["team_id"], TrustedRequestContext(organization_id="org_other")
                )

    async def test_organization_vm_runtime_authorizes_only_matching_org(self):
        async with self.client() as client:
            (room, _), _ = await self.make_rooms(client)
            state = await self.data(await client.get(room))
            team_id = state["room"]["team_id"]
            with patch.dict(
                os.environ,
                {
                    "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
                    "RUNTIME_WORKSPACE_ORGANIZATION_ID": "org_match",
                },
            ):
                TeamRoomService.authorize(
                    TrustedRequestContext(subject="u1", organization_id="org_match")
                )
                TeamRoomService.authorize(
                    TrustedRequestContext(
                        subject="u1",
                        organization_id="org_match",
                        ownership_context={"owner_kind": "organization"},
                    )
                )
                for bad in (
                    TrustedRequestContext(subject="u1", organization_id="org_other"),
                    TrustedRequestContext(subject="u1"),
                    TrustedRequestContext(
                        subject="u1",
                        organization_id="org_match",
                        ownership_context={"owner_kind": "personal"},
                    ),
                ):
                    with self.assertRaisesRegex(ValueError, "unavailable"):
                        TeamRoomService.authorize(bad)
                snap = self.service.team_rooms.snapshot(
                    team_id, TrustedRequestContext(subject="u1", organization_id="org_match")
                )
                self.assertEqual(snap["room"]["team_id"], team_id)

    async def test_defined_multi_stage_workflow_runs_by_default_without_keywords(self):
        async with self.client() as client:
            (room, _), (_leader, scout, sale) = await self.make_rooms(client)
            definition = room.removesuffix("/room")
            team = await self.data(await client.get(definition))
            team["workflow"] = [
                {"id": "fetch", "agent_id": scout, "task": "Fetch market price", "needs": []},
                {
                    "id": "report",
                    "agent_id": sale,
                    "task": "Write final report",
                    "needs": ["fetch"],
                },
            ]
            await self.data(await client.put(definition, json=team))

            # Plain message without multi-step keywords must run the fixed multi-stage workflow.
            accepted = await self.data(await self.send(client, room, "plain-wf", "Phan tich FPT"))
            turn = accepted["turns"][-1]
            await self.wait_for_turn(client, room, turn["id"], "completed")
            called_agents = [agent_id for agent_id, _, _ in self.calls]
            self.assertIn(scout, called_agents)
            self.assertIn(sale, called_agents)

            # Explicit @mention must still route directly to the mentioned agent only.
            self.calls.clear()
            direct = await self.data(
                await self.send(client, room, "direct-mention", "@Scout lay gia FPT")
            )
            direct_turn = direct["turns"][-1]
            await self.wait_for_turn(client, room, direct_turn["id"], "completed")
            self.assertEqual([agent_id for agent_id, _, _ in self.calls], [scout])

    async def test_multi_conversation_attachment_isolation_and_failed_run_hides_intermediate(self):
        async with self.client() as client:
            (room, _), (join, scout, sale) = await self.make_rooms(client)
            state = await self.data(await client.get(room))
            team_id = state["room"]["team_id"]

            # Create two distinct conversations in the same Team.
            r_a = await client.post(f"{room}/conversations", json={})
            self.assertEqual(r_a.status_code, 201, r_a.text)
            conv_a = r_a.json()["data"]
            r_b = await client.post(f"{room}/conversations", json={})
            self.assertEqual(r_b.status_code, 201, r_b.text)
            conv_b = r_b.json()["data"]
            self.assertNotEqual(conv_a["id"], conv_b["id"])

            # Upload an attachment to conv_a only.
            up = await client.post(
                f"{room}/conversations/{conv_a['id']}/attachments",
                files={"file": ("report.txt", b"secret-conv-a-data", "text/plain")},
            )
            self.assertEqual(up.status_code, 201, up.text)
            att = up.json()["data"]
            self.assertEqual(att["name"], "report.txt")

            # Cross-conversation download & send reference must be blocked.
            cross_dl = await client.get(
                f"{room}/conversations/{conv_b['id']}/attachments/{att['id']}"
            )
            self.assertEqual(cross_dl.status_code, 403)
            cross_send = await client.post(
                f"{room}/messages",
                headers={"Idempotency-Key": "cross-att"},
                json={
                    "client_message_id": "cross-att",
                    "conversation_id": conv_b["id"],
                    "text": "Read conv_a attachment",
                    "attachment_ids": [att["id"]],
                },
            )
            self.assertEqual(cross_send.status_code, 403)

            # Send in conv_a with attachment -> auto-titles conv_a and succeeds.
            sent_a = await self.data(
                await client.post(
                    f"{room}/messages",
                    headers={"Idempotency-Key": "send-a-1"},
                    json={
                        "client_message_id": "send-a-1",
                        "conversation_id": conv_a["id"],
                        "text": "Review attached Q4 report",
                        "mention_agent_id": scout,
                        "attachment_ids": [att["id"]],
                    },
                )
            )
            self.assertEqual(sent_a["conversation"]["title"], "Review attached Q4 report")
            turn_a = sent_a["turns"][-1]
            snap_a, _ = await self.wait_for_turn(
                client, f"{room}?conversation_id={conv_a['id']}", turn_a["id"], "completed"
            )
            self.assertEqual(len(snap_a["attachments"]), 1)
            self.assertEqual(snap_a["attachments"][0]["id"], att["id"])
            # Follow-up in conv_a sees the attachment without re-uploading.
            sent_a2 = await self.data(
                await client.post(
                    f"{room}/messages",
                    headers={"Idempotency-Key": "send-a-2"},
                    json={
                        "client_message_id": "send-a-2",
                        "conversation_id": conv_a["id"],
                        "text": "Follow up on report",
                        "mention_agent_id": scout,
                    },
                )
            )
            await self.wait_for_turn(
                client,
                f"{room}?conversation_id={conv_a['id']}",
                sent_a2["turns"][-1]["id"],
                "completed",
            )
            self.assertIn("report.txt", self.calls[-1][1])

            # Rename conv_a and verify persistence in conversation list.
            renamed = await self.data(
                await client.patch(
                    f"{room}/conversations/{conv_a['id']}",
                    json={"title": "Q4 Board Review"},
                )
            )
            self.assertEqual(renamed["title"], "Q4 Board Review")
            convs = await self.data(await client.get(f"{room}/conversations"))
            by_id = {c["id"]: c for c in convs}
            self.assertEqual(by_id[conv_a["id"]]["title"], "Q4 Board Review")

            # Verify failed intermediate step does NOT leak as final answer in conv_b.
            original_stream = self.service.agents.chat_stream

            async def failing_sale_stream(agent_id, request):
                if agent_id == sale:
                    run_id = request["run_id"]
                    yield sse({"event": "run.started", "run_id": run_id, "timestamp": 100})
                    yield sse(
                        {
                            "event": "run.failed",
                            "run_id": run_id,
                            "error": "sale_step_failed",
                            "timestamp": 101,
                        }
                    )
                    return
                async for item in original_stream(agent_id, request):
                    yield item

            self.service.agents.chat_stream = failing_sale_stream
            try:
                failed_send = await self.data(
                    await client.post(
                        f"{room}/messages",
                        headers={"Idempotency-Key": "fail-b-1"},
                        json={
                            "client_message_id": "fail-b-1",
                            "conversation_id": conv_b["id"],
                            "text": "Check stock then make a quote",
                        },
                    )
                )
                snap_b, failed_turn = await self.wait_for_turn(
                    client,
                    f"{room}?conversation_id={conv_b['id']}",
                    failed_send["turns"][-1]["id"],
                    "failed",
                )
                self.assertEqual(failed_turn["status"], "failed")
                # Scout succeeded before sale failed, yet zero intermediate agent messages appear.
                self.assertEqual(
                    [m for m in snap_b["messages"] if m["role"] == "agent"],
                    [],
                )
            finally:
                self.service.agents.chat_stream = original_stream

            # Team run sessions must never appear in any agent's private conversation list.
            for agent_id in (join, scout, sale):
                private_list = await self.data(
                    await client.get(f"/xnobrain/api/runtime/v1/sessions?agent={agent_id}")
                )
                for conv in private_list.get("conversations") or []:
                    self.assertFalse(
                        str(conv.get("id") or "").startswith(("room-session-", "team-exec-")),
                        conv,
                    )
