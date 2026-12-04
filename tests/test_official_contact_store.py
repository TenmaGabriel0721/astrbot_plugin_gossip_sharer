import asyncio
import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "official_contacts.py"
spec = importlib.util.spec_from_file_location(
    "official_contact_store_test", MODULE_PATH
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
OfficialContactStore = module.OfficialContactStore


class OfficialContactStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="codex.gossip-store.", dir="/root/.codex_claude_temp"
        )
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "nested" / "contacts.sqlite3"
        self.store = OfficialContactStore(self.path)

    async def test_lazy_database_and_restart_restore_unicode_contacts(self):
        self.assertFalse(self.path.exists())
        group_key = "official:GroupMessage:group-a"
        friend_key = "official:FriendMessage:friend-a"
        group = {"name": "星空群 ✨", "name_checked": True, "last_active": 123.5}
        friend = {"name": "姐姐", "last_active": 100}
        member = {"nickname": "小珈", "last_active": 122.5}
        await self.store.save(
            {group_key: group, friend_key: friend}, {group_key: {"member-a": member}}
        )

        sessions, members = await OfficialContactStore(self.path).load()

        self.assertEqual(sessions[group_key], {**group, "name_checked": False})
        self.assertEqual(sessions[friend_key], {**friend, "name_checked": False})
        self.assertEqual(members, {group_key: {"member-a": member}})
        self.assertTrue(group["name_checked"])

    async def test_group_and_platform_keys_keep_same_member_separate(self):
        keys = (
            "official:GroupMessage:group-a",
            "official:GroupMessage:group-b",
            "official2:GroupMessage:group-a",
        )
        for index, key in enumerate(keys):
            await self.store.save(
                {key: {"name": f"群{index}"}},
                {key: {"same-openid": {"nickname": f"昵称{index}"}}},
            )

        sessions, members = await self.store.load()

        self.assertEqual(set(sessions), set(keys))
        self.assertEqual(set(members), set(keys))
        for index, key in enumerate(keys):
            self.assertEqual(members[key]["same-openid"]["nickname"], f"昵称{index}")

    async def test_incremental_upserts_preserve_other_contacts_and_members(self):
        group_key = "official:GroupMessage:group-a"
        friend_key = "official:FriendMessage:friend-a"
        await self.store.save(
            {group_key: {"name": "旧群名"}, friend_key: {"name": "好友"}},
            {
                group_key: {
                    "member-a": {"nickname": "旧昵称"},
                    "member-b": {"nickname": "另一成员"},
                }
            },
        )
        for _ in range(2):
            await self.store.save(
                {group_key: {"name": "新群名"}},
                {group_key: {"member-a": {"nickname": "新昵称"}}},
            )

        sessions, members = await self.store.load()

        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[friend_key]["name"], "好友")
        self.assertEqual(sessions[group_key]["name"], "新群名")
        self.assertEqual(len(members[group_key]), 2)
        self.assertEqual(members[group_key]["member-a"]["nickname"], "新昵称")
        self.assertEqual(members[group_key]["member-b"]["nickname"], "另一成员")

    async def test_member_failure_rolls_back_contact_update_in_same_transaction(self):
        group_key = "official:GroupMessage:group-a"
        await self.store.save({group_key: {"name": "原群名"}})
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                connection.execute(
                    "CREATE TRIGGER reject_member BEFORE INSERT ON group_members "
                    "BEGIN SELECT RAISE(ABORT, 'test transaction rejection'); END"
                )

        with self.assertRaises(sqlite3.IntegrityError):
            await self.store.save(
                {group_key: {"name": "不应保存"}},
                {group_key: {"member-a": {"nickname": "不应保存"}}},
            )

        sessions, members = await self.store.load()
        self.assertEqual(sessions[group_key]["name"], "原群名")
        self.assertEqual(members, {})

    async def test_parallel_updates_and_empty_save_keep_existing_records(self):
        group_key = "official:GroupMessage:group-a"
        await asyncio.gather(
            *(
                self.store.save(
                    {}, {group_key: {f"member-{index}": {"nickname": str(index)}}}
                )
                for index in range(20)
            )
        )
        await self.store.save({}, {})

        sessions, members = await self.store.load()

        self.assertEqual(sessions, {})
        self.assertEqual(len(members[group_key]), 20)


if __name__ == "__main__":
    unittest.main()
