import os
import tempfile
import unittest
from datetime import timedelta, timezone

TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["APP_ENV"] = "testing"
os.environ["SECRET_KEY"] = "test-secret-key-that-is-long-enough-for-unit-tests"
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(TEMP_DIR.name, "test.db")
os.environ.pop("REDIS_URL", None)
os.environ.pop("APP_ORIGIN", None)
os.environ.pop("TRUST_PROXY", None)

import app as pulse


class PulseBoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pulse.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, RATELIMIT_ENABLED=False)
        # Flask-Limiter snapshots the enabled flag at initialization; disabling
        # the extension directly keeps tests isolated from production limits.
        pulse.limiter.enabled = False
        with pulse.app.app_context():
            pulse.db.drop_all()
            pulse.db.create_all()

    def setUp(self):
        self.client = pulse.app.test_client()

    def register(self, username, email):
        response = self.client.post("/register", data={
            "username": username,
            "email": email,
            "password": "a-very-long-test-password-123",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        return int(response.headers["Location"].rsplit("/", 1)[-1])

    def test_landing_and_health(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"PulseBoard", response.data)
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json()["status"], "ok")
        self.assertEqual(self.client.get("/api/ready").status_code, 200)

    def test_registration_workspace_and_pages(self):
        project_id = self.register("alpha_user", "alpha@example.test")
        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        workspace = self.client.get(f"/workspace/{project_id}")
        self.assertEqual(workspace.status_code, 200)
        self.assertIn(b"Project board", workspace.data)
        self.assertIn(b"Pulse intelligence", workspace.data)
        self.assertIn(b"Team chat", workspace.data)
        self.assertIn(b"Live meeting", workspace.data)
        self.assertIn(b"Activity feed", workspace.data)
        initial_pulse = self.client.get(f"/api/workspaces/{project_id}/pulse-insights")
        self.assertEqual(initial_pulse.status_code, 200)
        self.assertEqual(initial_pulse.get_json()["risk_score"], 0)
        intelligence = self.client.get(f"/workspace/{project_id}/intelligence")
        self.assertEqual(intelligence.status_code, 200)
        self.assertIn(b"What happens if we rebalance?", intelligence.data)

    def test_login_logout_flow(self):
        self.register("login_flow", "login-flow@example.test")
        signed_out = self.client.post("/logout")
        self.assertEqual(signed_out.status_code, 302)

        invalid = self.client.post("/login", data={
            "identity": "login_flow", "password": "incorrect-password",
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertIn(b"incorrect", invalid.data.lower())

        valid = self.client.post("/login", data={
            "identity": "LOGIN_FLOW", "password": "a-very-long-test-password-123",
        })
        self.assertEqual(valid.status_code, 302)
        self.assertTrue(valid.headers["Location"].endswith("/dashboard"))
        self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_all_workspace_sections_render(self):
        project_id = self.register("sections_user", "sections@example.test")
        expected = {
            "board": b"Project board",
            "intelligence": b"Delivery intelligence",
            "chat": b"Team chat",
            "activity": b"Activity timeline",
            "meeting": b"Meet without leaving your workspace.",
        }
        for section, marker in expected.items():
            with self.subTest(section=section):
                response = self.client.get(f"/workspace/{project_id}/{section}")
                self.assertEqual(response.status_code, 200)
                self.assertIn(marker, response.data)
        meeting = self.client.get(f"/workspace/{project_id}/meeting")
        self.assertIn(b"meeting-create", meeting.data)
        self.assertIn(b"meeting-camera", meeting.data)

    def test_socket_meeting_create_join_and_leave(self):
        project_id = self.register("meeting_user", "meeting@example.test")
        socket_client = pulse.socketio.test_client(pulse.app, flask_test_client=self.client)
        self.assertTrue(socket_client.is_connected())
        joined_workspace = socket_client.emit("join_project", {"project_id": project_id}, callback=True)
        self.assertTrue(joined_workspace["ok"])

        created = socket_client.emit("meeting_create", {"title": "Sprint planning"}, callback=True)
        self.assertTrue(created["ok"])
        self.assertTrue(created["code"])

        joined_meeting = socket_client.emit("meeting_join", {"code": created["code"]}, callback=True)
        self.assertTrue(joined_meeting["ok"])
        self.assertEqual(joined_meeting["title"], "Sprint planning")
        left = socket_client.emit("meeting_leave", {}, callback=True)
        self.assertTrue(left["ok"])
        socket_client.disconnect()

    def test_task_create_update_and_invalid_json(self):
        project_id = self.register("task_owner", "task@example.test")
        invalid = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json=["not", "an", "object"],
        )
        self.assertEqual(invalid.status_code, 400)

        created = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "Ship release", "priority": "high", "status": "in_progress"},
        )
        self.assertEqual(created.status_code, 201)
        task = created.get_json()["task"]
        self.assertEqual(task["status"], "in_progress")

        updated = self.client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.get_json()["task"]["status"], "done")

        description_update = self.client.patch(
            f"/api/tasks/{task['id']}", json={"description": "Updated release notes"}
        )
        self.assertEqual(description_update.status_code, 200)
        with pulse.app.app_context():
            activities = pulse.db.session.query(pulse.Activity).filter_by(project_id=project_id).all()
            self.assertTrue(any("description" in item.message.lower() for item in activities))

        empty_patch = self.client.patch(f"/api/tasks/{task['id']}", json={})
        self.assertEqual(empty_patch.status_code, 400)

    def test_pulse_insights_detect_stalled_and_unassigned_work(self):
        project_id = self.register("pulse_owner", "pulse-owner@example.test")
        created = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "Critical API integration", "priority": "high", "status": "in_progress"},
        )
        self.assertEqual(created.status_code, 201)
        task_id = created.get_json()["task"]["id"]
        with pulse.app.app_context():
            task = pulse.db.session.get(pulse.Task, task_id)
            task.updated_at = pulse.utcnow() - timedelta(days=4)
            pulse.db.session.commit()

        response = self.client.get(f"/api/workspaces/{project_id}/pulse-insights")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["metrics"]["stalled"], 1)
        self.assertEqual(data["metrics"]["unassigned_high"], 1)
        self.assertGreaterEqual(data["risk_score"], 20)
        self.assertEqual(data["hotspots"][0]["id"], task_id)
        self.assertIn("heuristic", data["method_note"].lower())

    def test_assignment_simulation_is_non_persistent_until_applied(self):
        project_id = self.register("sim_owner", "sim-owner@example.test")
        created = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "Unowned P0 task", "priority": "high", "status": "in_progress"},
        )
        self.assertEqual(created.status_code, 201)
        task_id = created.get_json()["task"]["id"]
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="sim_owner").one()
            assignee_id = user.id

        preview = self.client.post(
            f"/api/workspaces/{project_id}/simulate-assignment",
            json={"task_id": task_id, "assignee_id": assignee_id},
        )
        self.assertEqual(preview.status_code, 200)
        result = preview.get_json()
        self.assertFalse(result["persisted"])
        self.assertEqual(result["baseline_risk"], 8)
        self.assertEqual(result["projected_risk"], 0)
        with pulse.app.app_context():
            task = pulse.db.session.get(pulse.Task, task_id)
            self.assertIsNone(task.assignee_id, "Preview must not persist the assignment.")

        bad_assignee = self.client.post(
            f"/api/workspaces/{project_id}/simulate-assignment",
            json={"task_id": task_id, "assignee_id": 999999},
        )
        self.assertEqual(bad_assignee.status_code, 400)

        applied = self.client.patch(
            f"/api/tasks/{task_id}", json={"assignee_id": assignee_id},
        )
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.get_json()["task"]["assignee_id"], assignee_id)

    def test_pulse_insights_respect_workspace_membership(self):
        project_id = self.register("pulse_private", "pulse-private@example.test")
        outsider = pulse.app.test_client()
        outsider.post("/register", data={
            "username": "pulse_outsider", "email": "pulse-outsider@example.test",
            "password": "another-long-test-password-123",
        })
        response = outsider.get(f"/api/workspaces/{project_id}/pulse-insights")
        self.assertEqual(response.status_code, 403)

    def test_project_membership_access_control(self):
        project_id = self.register("owner_user", "owner@example.test")
        with pulse.app.app_context():
            project = pulse.db.session.get(pulse.Project, project_id)
            invite = project.join_code

        other = pulse.app.test_client()
        other.post("/register", data={
            "username": "other_user",
            "email": "other@example.test",
            "password": "another-long-test-password-123",
        })
        denied = other.get(f"/workspace/{project_id}")
        self.assertEqual(denied.status_code, 403)
        joined = other.post("/workspaces/join", data={"join_code": invite}, follow_redirects=False)
        self.assertEqual(joined.status_code, 302)
        allowed = other.get(f"/workspace/{project_id}")
        self.assertEqual(allowed.status_code, 200)

    def test_invite_expiration_and_owner_rotation(self):
        project_id = self.register("invite_owner", "invite-owner@example.test")
        with pulse.app.app_context():
            project = pulse.db.session.get(pulse.Project, project_id)
            old_code = project.join_code
            project.join_code_expires_at = pulse.utcnow() - timedelta(days=1)
            pulse.db.session.commit()
        other = pulse.app.test_client()
        other.post("/register", data={
            "username": "invite_joiner", "email": "invite-joiner@example.test",
            "password": "another-long-test-password-123",
        })
        denied = other.post("/workspaces/join", data={"join_code": old_code})
        self.assertEqual(denied.status_code, 302)
        with pulse.app.app_context():
            joiner_id = pulse.db.session.execute(pulse.select(pulse.User.id).where(pulse.User.username == "invite_joiner")).scalar_one()
            self.assertIsNone(pulse.db.session.query(pulse.Membership).filter_by(
                project_id=project_id, user_id=joiner_id
            ).first())
        rotated = self.client.post(f"/workspaces/{project_id}/rotate-invite")
        self.assertEqual(rotated.status_code, 302)
        with pulse.app.app_context():
            project = pulse.db.session.get(pulse.Project, project_id)
            self.assertNotEqual(project.join_code, old_code)
            expiry = project.join_code_expires_at
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            self.assertGreater(expiry, pulse.utcnow())

    def test_socket_auth_room_chat_and_persistence(self):
        project_id = self.register("socket_user", "socket@example.test")
        socket_client = pulse.socketio.test_client(pulse.app, flask_test_client=self.client)
        self.assertTrue(socket_client.is_connected())
        joined = socket_client.emit("join_project", {"project_id": project_id}, callback=True)
        self.assertTrue(joined["ok"])
        result = socket_client.emit("send_message", {"body": "hello from socket test"}, callback=True)
        self.assertTrue(result["ok"])
        with pulse.app.app_context():
            count = pulse.db.session.query(pulse.ChatMessage).filter_by(project_id=project_id).count()
            self.assertEqual(count, 1)
        socket_client.disconnect()

    def test_socket_session_is_revalidated_after_password_reset(self):
        project_id = self.register("socket_revoke", "socket-revoke@example.test")
        socket_client = pulse.socketio.test_client(pulse.app, flask_test_client=self.client)
        self.assertTrue(socket_client.is_connected())
        joined = socket_client.emit("join_project", {"project_id": project_id}, callback=True)
        self.assertTrue(joined["ok"])
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="socket_revoke").one()
            user.token_version += 1
            pulse.db.session.commit()
        result = socket_client.emit("send_message", {"body": "must not persist"}, callback=True)
        self.assertFalse(result["ok"])
        with pulse.app.app_context():
            count = pulse.db.session.query(pulse.ChatMessage).filter_by(project_id=project_id).count()
            self.assertEqual(count, 0)
        socket_client.disconnect()

    def test_email_verification_get_is_read_only_and_post_consumes_token(self):
        project_id = self.register("verify_user", "verify@example.test")
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="verify_user").one()
            user.email_verified = False
            pulse.db.session.commit()
            token = pulse.create_account_token(user, "verify-email")
        preview = self.client.get(f"/verify-email/{token}")
        self.assertEqual(preview.status_code, 200)
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="verify_user").one()
            self.assertFalse(user.email_verified)
        confirmed = self.client.post(f"/verify-email/{token}")
        self.assertEqual(confirmed.status_code, 302)
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="verify_user").one()
            self.assertTrue(user.email_verified)
            self.assertEqual(user.token_version, 1)

    def test_password_reset_invalidates_old_session_id(self):
        project_id = self.register("reset_user", "reset@example.test")
        with pulse.app.app_context():
            user = pulse.db.session.query(pulse.User).filter_by(username="reset_user").one()
            old_user_id = user.get_id()
            token = pulse.create_account_token(user, "reset-password")
            self.assertIsNotNone(pulse.read_account_token(token, "reset-password", 1800))
            user.token_version += 1
            pulse.db.session.commit()
            self.assertIsNone(pulse.read_account_token(token, "reset-password", 1800))
            self.assertIsNone(pulse.load_user(old_user_id))


    def test_task_rejects_nul_control_characters(self):
        project_id = self.register("control_user", "control@example.test")
        response = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "bad\u0000title", "description": "description"},
        )
        self.assertEqual(response.status_code, 400)

    def test_task_delete_allowed_for_creator_owner_or_assignee(self):
        project_id = self.register("delete_owner", "delete-owner@example.test")
        with pulse.app.app_context():
            project = pulse.db.session.get(pulse.Project, project_id)
            invite = project.join_code

        assignee_client = pulse.app.test_client()
        assignee_client.post("/register", data={
            "username": "delete_assignee", "email": "delete-assignee@example.test",
            "password": "another-long-test-password-123",
        })
        assignee_client.post("/workspaces/join", data={"join_code": invite})
        with pulse.app.app_context():
            assignee_id = pulse.db.session.query(pulse.User.id).filter_by(username="delete_assignee").scalar()

        created = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "Assigned task", "assignee_id": assignee_id},
        )
        self.assertEqual(created.status_code, 201)
        task_id = created.get_json()["task"]["id"]

        outsider_client = pulse.app.test_client()
        outsider_client.post("/register", data={
            "username": "delete_outsider", "email": "delete-outsider@example.test",
            "password": "another-long-test-password-123",
        })
        outsider_client.post("/workspaces/join", data={"join_code": invite})
        forbidden = outsider_client.delete(f"/api/tasks/{task_id}")
        self.assertEqual(forbidden.status_code, 403)

        # The assignee may delete a task created by another workspace member.
        assignee_delete = assignee_client.delete(f"/api/tasks/{task_id}")
        self.assertEqual(assignee_delete.status_code, 200)

        owner_task = self.client.post(
            f"/api/workspaces/{project_id}/tasks", json={"title": "Owner task"}
        ).get_json()["task"]
        owner_delete = self.client.delete(f"/api/tasks/{owner_task['id']}")
        self.assertEqual(owner_delete.status_code, 200)

    def test_duplicate_task_title_is_blocked_across_creators_and_assignees(self):
        project_id = self.register("dedupe_owner", "dedupe-owner@example.test")
        with pulse.app.app_context():
            project = pulse.db.session.get(pulse.Project, project_id)
            invite = project.join_code

        first = self.client.post(
            f"/api/workspaces/{project_id}/tasks",
            json={"title": "Prepare Release", "description": "Original task"},
        )
        self.assertEqual(first.status_code, 201)
        original_task = first.get_json()["task"]

        teammate = pulse.app.test_client()
        teammate.post("/register", data={
            "username": "dedupe_member", "email": "dedupe-member@example.test",
            "password": "another-long-test-password-123",
        })
        teammate.post("/workspaces/join", data={"join_code": invite})
        with pulse.app.app_context():
            teammate_id = pulse.db.session.query(pulse.User.id).filter_by(username="dedupe_member").scalar()

        duplicate = teammate.post(
            f"/api/workspaces/{project_id}/tasks",
            json={
                "title": "  prepare    release  ",
                "description": "Duplicate assigned to another teammate",
                "assignee_id": teammate_id,
            },
        )
        self.assertEqual(duplicate.status_code, 409)
        duplicate_data = duplicate.get_json()
        self.assertTrue(duplicate_data["duplicate"])
        self.assertEqual(duplicate_data["task"]["id"], original_task["id"])

        with pulse.app.app_context():
            count = pulse.db.session.query(pulse.Task).filter_by(project_id=project_id).filter(
                pulse.Task.title_key == pulse.task_title_key("prepare release")
            ).count()
            self.assertEqual(count, 1)

    def test_duplicate_task_title_is_case_insensitive_and_scoped_to_project(self):
        project_id = self.register("dedupe_scope", "dedupe-scope@example.test")
        created = self.client.post(
            f"/api/workspaces/{project_id}/tasks", json={"title": "Ship the App"}
        )
        self.assertEqual(created.status_code, 201)
        duplicate = self.client.post(
            f"/api/workspaces/{project_id}/tasks", json={"title": "SHIP THE APP"}
        )
        self.assertEqual(duplicate.status_code, 409)

        second_project = self.client.post(
            "/workspaces/create", data={"name": "Another board", "description": "Separate scope"}
        )
        self.assertEqual(second_project.status_code, 302)
        second_project_id = int(second_project.headers["Location"].rsplit("/", 1)[-1])
        same_title_other_project = self.client.post(
            f"/api/workspaces/{second_project_id}/tasks", json={"title": "SHIP THE APP"}
        )
        self.assertEqual(same_title_other_project.status_code, 201)

    def test_task_rename_cannot_create_a_duplicate(self):
        project_id = self.register("dedupe_rename", "dedupe-rename@example.test")
        first = self.client.post(
            f"/api/workspaces/{project_id}/tasks", json={"title": "First task"}
        ).get_json()["task"]
        second = self.client.post(
            f"/api/workspaces/{project_id}/tasks", json={"title": "Second task"}
        ).get_json()["task"]
        response = self.client.patch(
            f"/api/tasks/{second['id']}", json={"title": "  FIRST   TASK "}
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["task"]["id"], first["id"])

    def test_csrf_protection_rejects_post_without_token(self):
        pulse.app.config["WTF_CSRF_ENABLED"] = True
        try:
            response = pulse.app.test_client().post("/login", data={
                "identity": "nobody", "password": "not-a-real-password",
            })
            self.assertEqual(response.status_code, 400)
        finally:
            pulse.app.config["WTF_CSRF_ENABLED"] = False

    def test_api_auth_required(self):
        response = pulse.app.test_client().get("/api/metrics")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
