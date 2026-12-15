"""Tests for the bot's command and message behavior."""

import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from storage import EntryStore
from telegram import Update


def make_update(*, text="hello", first_name="Ada", user_id=123, chat_id=456):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(first_name=first_name, id=user_id),
        effective_chat=SimpleNamespace(id=chat_id, type="private" if chat_id > 0 else "group"),
    )
    return update, message


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_greets_user_and_lists_commands(self):
        update, message = make_update(first_name="Ada")
        store = EntryStore(Path(tempfile.mkdtemp()) / "notes.sqlite3")
        context = SimpleNamespace(args=None, bot_data={"store": store})

        await bot.start(update, context)

        reply = message.reply_text.await_args.args[0]
        self.assertIn("Hi Ada", reply)
        self.assertIn("/help", reply)
        self.assertIn("/id", reply)
        self.assertNotIn("/grantcoordinator", reply)

    async def test_idle_message_explains_how_to_add_entry(self):
        update, message = make_update(text="Telegram works!")
        store = EntryStore(Path(tempfile.mkdtemp()) / "notes.sqlite3")
        context = SimpleNamespace(bot_data={"store": store})

        await bot.idle_message(update, context)

        reply = message.reply_text.await_args.args[0]
        self.assertIn("New entry", reply)
        self.assertIsNotNone(message.reply_text.await_args.kwargs.get("reply_markup"))

    async def test_start_shows_role_keyboard(self):
        update, message = make_update(first_name="Ada")
        store = EntryStore(Path(tempfile.mkdtemp()) / "notes.sqlite3")
        context = SimpleNamespace(args=None, bot_data={"store": store})

        await bot.start(update, context)

        markup = message.reply_text.await_args.kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        labels = [button.text for row in markup.keyboard for button in row]
        self.assertIn(bot.BTN_NEW, labels)
        self.assertIn(bot.BTN_ENTRIES, labels)
        self.assertNotIn(bot.BTN_STATUS, labels)

    @patch.dict(os.environ, {"MASTER_USER_ID": "999"})
    def test_master_keyboard_uses_submenus(self):
        store = EntryStore(Path(tempfile.mkdtemp()) / "notes.sqlite3")
        home = bot.role_keyboard(store, 999)
        home_labels = [button.text for row in home.keyboard for button in row]
        self.assertIn(bot.BTN_REPORTS, home_labels)
        self.assertIn(bot.BTN_MANAGE_ACCESS, home_labels)
        self.assertNotIn(bot.BTN_SANITIZE, home_labels)

        reports = bot.role_keyboard(store, 999, master_menu="reports")
        report_labels = [button.text for row in reports.keyboard for button in row]
        self.assertIn(bot.BTN_STATUS, report_labels)
        self.assertIn(bot.BTN_EXPORT_ALL, report_labels)
        self.assertIn(bot.BTN_BACK, report_labels)

        access = bot.role_keyboard(store, 999, master_menu="access")
        access_labels = [button.text for row in access.keyboard for button in row]
        self.assertIn(bot.BTN_GRANT_ADMIN, access_labels)
        self.assertIn(bot.BTN_GRANT_COORD, access_labels)
        self.assertIn(bot.BTN_REVOKE_ADMIN, access_labels)
        self.assertIn(bot.BTN_REVOKE_COORD, access_labels)

    async def test_show_id_reports_user_and_chat(self):
        update, message = make_update(user_id=101, chat_id=-202)

        await bot.show_id(update, SimpleNamespace())

        message.reply_text.assert_awaited_once_with(
            "Your user ID: 101\nThis chat ID: -202"
        )


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    """Drive real Telegram Update objects through the registered application."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "notes.sqlite3"
        self.replies = []
        self.sequence = 0

        async def fake_request(request, url, method, request_data=None, **kwargs):
            api_method = url.rsplit("/", 1)[-1]
            if api_method == "getMe":
                result = {"id": 900, "is_bot": True, "first_name": "Tracker",
                          "username": "networking_test_bot"}
            elif api_method == "sendMessage":
                params = request_data.parameters
                self.replies.append(params)
                result = {"message_id": 500, "date": 1,
                          "chat": {"id": params["chat_id"], "type": "group"},
                          "text": params["text"]}
            elif api_method in ("setMyCommands", "deleteMyCommands", "deleteMessage", "getChat"):
                result = True if api_method != "getChat" else {
                    "id": -100, "type": "supergroup", "title": "Test Group"
                }
            else:
                raise AssertionError(f"Unexpected API method: {api_method}")
            return 200, json.dumps({"ok": True, "result": result}).encode()

        self.network = patch("telegram.request.HTTPXRequest.do_request", new=fake_request)
        self.network.start()
        self.addCleanup(self.network.stop)
        self.app = bot.build_application("123456:offline_test_token", self.database)
        self.errors = []

        async def fail_on_error(update, context):
            self.errors.append(context.error)

        self.app.add_error_handler(fail_on_error)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)

    async def send(self, text, user=101, chat=-100, web_data=None):
        self.sequence += 1
        message = {
            "message_id": self.sequence, "date": 1,
            "chat": {"id": chat, "type": "group" if chat < 0 else "private"},
            "from": {"id": user, "is_bot": False, "first_name": f"Person {user}"},
        }
        if web_data is not None:
            message["web_app_data"] = {"data": web_data, "button_text": "Add entry"}
        elif text is None:
            message["photo"] = [{"file_id": "photo", "file_unique_id": "photo", "width": 1, "height": 1}]
        else:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0,
                                        "length": len(text.split()[0])}]
        update = Update.de_json({"update_id": self.sequence, "message": message}, self.app.bot)
        await self.app.process_update(update)
        self.assertEqual(self.errors, [])

    async def complete(self, name="Jay", group="Group 1", discussion="School and hobbies", **kwargs):
        for text in ("/new", name, group, discussion):
            await self.send(text, **kwargs)

    async def test_questions_save_and_survive_reopening(self):
        await self.send("/new@networking_test_bot")
        self.assertIn("balak’s name", self.replies[-1]["text"])
        self.assertTrue(self.replies[-1]["reply_markup"]["force_reply"])
        await self.send("  Jay  ")
        self.assertEqual(self.replies[-1]["text"], "Which group is he in?")
        await self.send("Group 1")
        self.assertEqual(self.replies[-1]["text"], "What did you talk about?")
        await self.send("School and hobbies")
        self.assertIn("Saved entry", self.replies[-1]["text"])
        rows = EntryStore(self.database).list_entries(-100)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["balak_name"], "Jay")
        self.assertEqual(rows[0]["group_name"], "Group 1")
        self.assertEqual(rows[0]["discussion"], "School and hobbies")
        self.assertEqual(rows[0]["author_id"], 101)
        self.assertTrue(rows[0]["created_at"])
        await self.send("/entries")
        self.assertIn("School and hobbies", self.replies[-1]["text"])
        await self.send("/new")
        self.assertIn("balak’s name", self.replies[-1]["text"])

    async def test_cancel_at_each_step_does_not_save(self):
        for answers in ([], ["Jay"], ["Jay", "Group 1"]):
            await self.send("/new")
            for answer in answers:
                await self.send(answer)
            await self.send("/cancel")
            self.assertIn("cancelled", self.replies[-1]["text"])
        self.assertEqual(EntryStore(self.database).list_entries(-100), [])

    async def test_users_and_chats_do_not_mix_answers_or_entries(self):
        await self.send("/new", user=101)
        await self.send("Jay", user=101)
        await self.complete(name="Dev", user=202)
        await self.complete(name="Private note", user=101, chat=101)
        await self.send("Group A", user=101)
        await self.send("Upcoming event", user=101)
        rows = EntryStore(self.database).list_entries(-100)
        self.assertEqual([(r["balak_name"], r["group_name"], r["author_id"]) for r in rows],
                         [("Jay", "Group A", 101), ("Dev", "Group 1", 202)])
        self.assertEqual(len(EntryStore(self.database).list_entries(101)), 1)
        self.assertEqual(EntryStore(self.database).list_entries(202), [])

    async def test_invalid_answers_and_commands_keep_current_question(self):
        await self.send("/new")
        for invalid in ("  ", "a" * 151, None):
            await self.send(invalid)
            self.assertIn("text answer", self.replies[-1]["text"])
        await self.send("/help")
        await self.send("/unknown")
        await self.send("Jay")
        await self.send("/new")
        self.assertIn("already have an entry", self.replies[-1]["text"])
        await self.send("Group A")
        await self.send("x" * 2501)
        self.assertIn("2500", self.replies[-1]["text"])
        await self.send("A valid discussion")
        self.assertEqual(EntryStore(self.database).list_entries(-100)[0]["balak_name"], "Jay")

    async def test_save_failure_retains_answers_for_retry(self):
        for text in ("/new", "Jay", "Group A"):
            await self.send(text)
        with patch.object(EntryStore, "save", side_effect=sqlite3.OperationalError("disk full")):
            await self.send("Discussion")
        self.assertIn("couldn’t save", self.replies[-1]["text"])
        await self.send("Discussion")
        self.assertEqual(len(EntryStore(self.database).list_entries(-100)), 1)

    async def test_pagination_and_empty_chat(self):
        await self.send("/entries")
        self.assertIn("No entries yet", self.replies[-1]["text"])
        for number in range(6):
            await self.complete(name=f"Balak {number}")
        await self.send("/entries")
        self.assertIn("/entries 2", self.replies[-1]["text"])
        await self.send("/entries 2")
        self.assertIn("Balak 0", self.replies[-1]["text"])
        await self.send("/entries 0")
        self.assertIn("Use /entries", self.replies[-1]["text"])
        await self.send("/entries", chat=999)
        self.assertIn("No entries yet", self.replies[-1]["text"])

    async def test_repeated_database_save_does_not_duplicate_entry(self):
        store = EntryStore(self.database)
        draft = {"id": "unique-draft", "name": "Jay", "group": "A", "discussion": "Hi"}
        first = store.save(-100, 101, "Person", draft)
        self.assertEqual(first, store.save(-100, 101, "Person", draft))
        self.assertEqual(len(store.list_entries(-100)), 1)

    async def test_popup_saves_three_fields_and_deduplicates(self):
        self.app.bot_data["form_url"] = "https://example.com"
        await self.send("/new", chat=101)
        from urllib.parse import urlparse, parse_qs
        url = self.replies[-1]["reply_markup"]["keyboard"][0][0]["web_app"]["url"]
        session_id = parse_qs(urlparse(url).query)["session"][0]
        data = json.dumps({"session": session_id, "name": "Jay", "group": "Group 1", "discussion": "School"})
        await self.send(None, chat=101, web_data=data)
        self.assertIn("Saved entry", self.replies[-1]["text"])
        await self.send(None, chat=101, web_data=data)
        rows = EntryStore(self.database).list_entries(101)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["discussion"], "School")

    async def test_group_form_opens_privately_and_saves_to_original_chat(self):
        self.app.bot_data["form_url"] = "https://example.com"
        await self.send("/new")
        self.assertEqual(self.replies[-1]["chat_id"], 101)
        url = self.replies[-1]["reply_markup"]["inline_keyboard"][0][0]["url"]
        parameter = url.split("start=")[1]
        await self.send("/start " + parameter, chat=101)
        self.assertIn("group where you requested", self.replies[-1]["text"])
        data = json.dumps({"session": parameter[6:], "name": "Jay", "group": "Group 1", "discussion": "School"})
        await self.send(None, chat=101, web_data=data)
        self.assertEqual(len(EntryStore(self.database).list_entries(-100)), 1)
        self.assertEqual(len(EntryStore(self.database).list_entries(101)), 0)

    async def test_forms_reject_other_users_and_invalid_or_expired_payloads(self):
        self.app.bot_data["form_url"] = "https://example.com"
        store = EntryStore(self.database)
        session_id = store.create_form(-100, 101)
        valid = {"session": session_id, "name": "Jay", "group": "Group 1", "discussion": "School"}
        await self.send(None, user=202, chat=202, web_data=json.dumps(valid))
        self.assertNotIn("Saved entry", self.replies[-1]["text"])
        for value in ("not json", "[]", json.dumps({**valid, "name": " "}),
                      json.dumps({**valid, "group": "Unknown Group"}),
                      json.dumps({**valid, "discussion": "a" * 5000})):
            await self.send(None, chat=101, web_data=value)
            self.assertIn("couldn’t read", self.replies[-1]["text"])
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE form_sessions SET expires_at = 0")
        await self.send(None, chat=101, web_data=json.dumps(valid))
        self.assertIn("expired", self.replies[-1]["text"])
        self.assertEqual(store.list_entries(-100), [])

    async def test_cancel_private_handoff_invalidates_group_form(self):
        self.app.bot_data["form_url"] = "https://example.com"
        store = EntryStore(self.database)
        session_id = store.create_form(-100, 101)
        await self.send("/start entry_" + session_id, chat=101)
        await self.send("/cancel", chat=101)
        self.assertIsNone(store.get_form(session_id, 101))


class ConfigurationTests(unittest.TestCase):
    def test_store_admin_and_author_scoping(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EntryStore(Path(directory) / "db.sqlite3")
            store.save(-100, 1, "One", {"id": "a", "name": "A", "group": "Group 1", "discussion": "A"})
            store.save(-100, 2, "Two", {"id": "b", "name": "B", "group": "Group 2", "discussion": "B"})
            self.assertEqual(len(store.list_entries(-100, author_id=1)), 1)
            self.assertFalse(store.is_admin(1))
            store.grant_admin(1)
            self.assertTrue(store.is_admin(1))
            store.revoke_admin(1)
            self.assertFalse(store.is_admin(1))

    def test_coordinator_and_activity_report(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EntryStore(Path(directory) / "db.sqlite3")
            store.save(-100, 1, "One", {"id": "a", "name": "A", "group": "Group 1", "discussion": "A"})
            store.save(-200, 2, "Two", {"id": "b", "name": "B", "group": "Group 2", "discussion": "B"})
            store.grant_coordinator(5, -100)
            self.assertTrue(store.is_coordinator_for(5, -100))
            self.assertFalse(store.is_coordinator_for(5, -200))
            self.assertEqual(store.coordinator_chat_ids(5), [-100])
            roster = store.list_roles()
            self.assertEqual(roster["coordinators"][0]["user_id"], 5)
            report = store.activity_report()
            self.assertEqual(report["total"], 2)
            self.assertEqual(report["chats"], 2)
            self.assertEqual(report["coordinators"], 1)
            store.revoke_coordinator(5)
            self.assertEqual(store.coordinator_chat_ids(5), [])
            deleted = store.sanitize_entries()
            self.assertEqual(deleted, 2)
            self.assertEqual(store.activity_report()["total"], 0)

    @patch.dict(os.environ, {"MASTER_USER_ID": "999"})
    def test_master_helpers(self):
        self.assertTrue(bot.is_master(999))
        self.assertFalse(bot.is_master(1))
        self.assertEqual(bot.master_user_id(), 999)

    def test_master_id_is_disabled_without_valid_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot.master_user_id(), 0)
        with patch.dict(os.environ, {"MASTER_USER_ID": "not-a-number"}, clear=True):
            self.assertEqual(bot.master_user_id(), 0)

    @patch("bot.load_dotenv")
    def test_get_token_requires_environment_variable(self, load_dotenv):
        del load_dotenv
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN is missing"):
                bot.get_token()

    @patch("bot.load_dotenv")
    def test_get_token_strips_whitespace(self, load_dotenv):
        del load_dotenv
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": " token-value "}):
            self.assertEqual(bot.get_token(), "token-value")


class RoleAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "roles.sqlite3"
        self.store = EntryStore(self.database)
        self.store.save(-100, 1, "One", {"id": "a", "name": "A", "group": "Group 1", "discussion": "note-a"})
        self.store.save(-100, 2, "Two", {"id": "b", "name": "B", "group": "Group 2", "discussion": "note-b"})
        self.store.save(-200, 3, "Three", {"id": "c", "name": "C", "group": "Group 3", "discussion": "note-c"})
        self.replies = []

        async def fake_request(request, url, method, request_data=None, **kwargs):
            api_method = url.rsplit("/", 1)[-1]
            if api_method == "getMe":
                result = {"id": 900, "is_bot": True, "first_name": "Tracker",
                          "username": "networking_test_bot"}
            elif api_method == "sendMessage":
                params = request_data.parameters
                self.replies.append(params["text"])
                result = {"message_id": 500, "date": 1,
                          "chat": {"id": params["chat_id"], "type": "private"},
                          "text": params["text"]}
            elif api_method in ("setMyCommands", "deleteMyCommands", "deleteMessage"):
                result = True
            elif api_method == "getChat":
                result = {"id": -100, "type": "supergroup", "title": "Assigned Group"}
            else:
                raise AssertionError(f"Unexpected API method: {api_method}")
            return 200, json.dumps({"ok": True, "result": result}).encode()

        self.network = patch("telegram.request.HTTPXRequest.do_request", new=fake_request)
        self.network.start()
        self.addCleanup(self.network.stop)
        self.master_env = patch.dict(os.environ, {"MASTER_USER_ID": "50"})
        self.master_env.start()
        self.addCleanup(self.master_env.stop)
        self.app = bot.build_application("123456:offline_test_token", store=self.store)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.sequence = 0

    async def send(self, text=None, user=50, chat=50, users_shared=None, chat_shared=None):
        self.sequence += 1
        message = {
            "message_id": self.sequence, "date": 1,
            "chat": {"id": chat, "type": "group" if chat < 0 else "private"},
            "from": {"id": user, "is_bot": False, "first_name": f"Person {user}"},
        }
        if users_shared is not None:
            message["users_shared"] = users_shared
        elif chat_shared is not None:
            message["chat_shared"] = chat_shared
        else:
            message["text"] = text
            if text and text.startswith("/"):
                message["entities"] = [
                    {"offset": 0, "length": len(text.split()[0]), "type": "bot_command"}
                ]
        await self.app.process_update(Update.de_json(
            {"update_id": self.sequence, "message": message}, self.app.bot
        ))

    async def test_member_only_sees_own_entries(self):
        await self.send("/entries", user=1, chat=-100)
        joined = "\n".join(self.replies)
        self.assertIn("note-a", joined)
        self.assertNotIn("note-b", joined)

    async def test_coordinator_sees_all_in_assigned_group_only(self):
        self.store.grant_coordinator(7, -100)
        self.replies.clear()
        await self.send("/entries", user=7, chat=-100)
        joined = "\n".join(self.replies)
        self.assertIn("note-a", joined)
        self.assertIn("note-b", joined)
        self.replies.clear()
        await self.send("/entries", user=7, chat=-200)
        joined = "\n".join(self.replies)
        self.assertNotIn("note-c", joined)
        self.assertIn("No entries yet", joined)

    async def test_admin_sees_all_in_group(self):
        self.store.grant_admin(8)
        self.replies.clear()
        await self.send("/entries", user=8, chat=-100)
        joined = "\n".join(self.replies)
        self.assertIn("note-a", joined)
        self.assertIn("note-b", joined)

    async def test_master_status_and_roles(self):
        self.store.grant_admin(8)
        self.store.grant_coordinator(7, -100)
        self.replies.clear()
        await self.send("/status", user=50, chat=50)
        status = "\n".join(self.replies)
        self.assertIn("Networking Tracker — status", status)
        self.assertIn("Entries: 3 total", status)
        self.replies.clear()
        await self.send("/roles", user=50, chat=50)
        roles = "\n".join(self.replies)
        self.assertIn("Roles given out", roles)
        self.assertIn("8", roles)
        self.assertIn("7", roles)

    async def test_master_buttons_open_submenus(self):
        self.replies.clear()
        await self.send(bot.BTN_REPORTS, user=50, chat=50)
        self.assertIn("Reports: choose", "\n".join(self.replies))
        markup = self.app.user_data[50]["master_menu"]
        self.assertEqual(markup, "reports")
        self.replies.clear()
        await self.send(bot.BTN_BACK, user=50, chat=50)
        self.assertIn("Master menu", "\n".join(self.replies))
        self.assertEqual(self.app.user_data[50]["master_menu"], "home")

    async def test_non_master_denied_status(self):
        self.replies.clear()
        await self.send("/status", user=1, chat=1)
        self.assertIn("You don’t have access", "\n".join(self.replies))

    async def test_master_grant_admin_via_user_picker(self):
        await self.send("/grantadmin", user=50, chat=50)
        self.assertIn("Choose person", "\n".join(self.replies))
        self.replies.clear()
        await self.send(
            user=50, chat=50,
            users_shared={
                "request_id": bot.REQUEST_USER_ID,
                "users": [{"user_id": 9, "first_name": "Nine"}],
            },
        )
        self.assertTrue(self.store.is_admin(9))
        self.assertIn("Admin access granted", "\n".join(self.replies))

    async def test_master_grant_and_revoke_coordinator_via_pickers(self):
        await self.send("/grantcoordinator", user=50, chat=50)
        await self.send(
            user=50, chat=50,
            users_shared={
                "request_id": bot.REQUEST_USER_ID,
                "users": [{"user_id": 9, "first_name": "Nine"}],
            },
        )
        self.assertIn("Choose group", "\n".join(self.replies))
        self.replies.clear()
        await self.send(
            user=50, chat=50,
            chat_shared={
                "request_id": bot.REQUEST_CHAT_ID,
                "chat_id": -100,
                "title": "Test Group",
            },
        )
        self.assertTrue(self.store.is_coordinator_for(9, -100))
        self.assertIn("Coordinator access granted", "\n".join(self.replies))
        self.replies.clear()
        await self.send("/revokecoordinator", user=50, chat=50)
        await self.send(
            user=50, chat=50,
            users_shared={
                "request_id": bot.REQUEST_USER_ID,
                "users": [{"user_id": 9, "first_name": "Nine"}],
            },
        )
        self.assertFalse(self.store.is_coordinator_for(9, -100))
        self.assertIn("Coordinator access removed", "\n".join(self.replies))

    async def test_non_master_shared_user_does_not_grant(self):
        await self.send(
            user=1, chat=1,
            users_shared={
                "request_id": bot.REQUEST_USER_ID,
                "users": [{"user_id": 9, "first_name": "Nine"}],
            },
        )
        self.assertFalse(self.store.is_admin(9))
        self.assertFalse(self.store.is_coordinator_for(9, -100))

    async def test_admin_password_path_no_longer_elevates(self):
        await self.send("/admin", user=1, chat=1)
        joined = "\n".join(self.replies)
        self.assertIn("no longer available", joined)
        self.assertFalse(self.store.is_admin(1))
        self.replies.clear()
        await self.send("any-password", user=1, chat=1)
        self.assertFalse(self.store.is_admin(1))

    async def test_master_sanitize_requires_confirmation(self):
        self.replies.clear()
        await self.send("/sanitize", user=50, chat=50)
        self.assertIn("DELETE ALL ENTRIES", "\n".join(self.replies))
        self.assertEqual(self.store.activity_report()["total"], 3)
        self.replies.clear()
        await self.send("nope", user=50, chat=50)
        self.assertIn("Sanitize cancelled", "\n".join(self.replies))
        self.assertEqual(self.store.activity_report()["total"], 3)
        self.replies.clear()
        await self.send("/sanitize", user=50, chat=50)
        self.replies.clear()
        await self.send("DELETE ALL ENTRIES", user=50, chat=50)
        self.assertIn("Deleted 3", "\n".join(self.replies))
        self.assertEqual(self.store.activity_report()["total"], 0)


if __name__ == "__main__":
    unittest.main()
