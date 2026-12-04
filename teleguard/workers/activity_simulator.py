"""Activity simulator
Simulates natural user behaviour on Telegram with complete transparency.
All actions are logged and can be viewed by users.

What a real human does when opening Telegram:
  1. Goes online (UpdateStatus)
  2. Opens a few chats / channels, reads messages (GetMessages + ReadHistory)
  3. Maybe reacts to something they liked
  4. Sometimes types a reply then changes their mind (SetTyping + Cancel)
  5. Occasionally sends a short reaction message
  6. Looks at a contact's profile out of curiosity
  7. Goes back offline or just closes the app
"""

import asyncio
import logging
import random
import time
from datetime import datetime
from typing import Any, Dict

from telethon import errors, functions, types
from telethon.tl.types import MessageMediaPoll

from ..core.mongo_database import mongodb
from ..utils.crypto_utils import DataEncryption

logger = logging.getLogger(__name__)


class ActivitySimulator:
    """Activity simulator"""

    def __init__(self, bot_manager):
        self.bot_manager = bot_manager
        self.user_clients = bot_manager.user_clients
        self.running = False
        self.simulation_tasks: Dict[str, asyncio.Task] = {}
        self.stats: Dict[str, Dict] = {}
        self._lock = asyncio.Lock()

        # Weights reflect how often each action happens in a real session.
        # Reading / viewing is by far the most common thing a human does.
        self.activity_weights = {
            "open_and_read_chat":    40,   # open a chat, scroll, mark as read
            "read_channel_feed":     25,   # scroll a channel, linger on posts
            "react_to_post":         12,   # tap a reaction on something good
            "browse_profile":         8,   # peek at someone's profile
            "typing_then_cancel":     7,   # start typing, change mind
            "vote_in_poll":           5,   # vote in an open poll
            "send_short_reply":       2,   # very rarely send "👍" or "Nice"
            "scroll_saved_messages":  1,   # check saved messages
        }

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self):
        """Start activity simulator for all enabled accounts"""
        self.running = True
        await self._load_enabled_accounts()
        logger.info("Activity Simulator started")

    async def stop(self):
        """Stop all simulation tasks"""
        self.running = False
        async with self._lock:
            for task in self.simulation_tasks.values():
                task.cancel()
            self.simulation_tasks.clear()

    async def add_account(self, user_id: int, account_name: str, client: Any) -> None:
        """Start simulation for a newly available account when it is enabled."""
        if not self.running or not client or not client.is_connected():
            return
        account = await mongodb.db.accounts.find_one(
            {"user_id": user_id, "name": account_name}
        )
        if not account:
            return
        account = DataEncryption.decrypt_account_data(account)
        if not account.get("is_active") or not account.get("simulation_enabled"):
            return
        await self._start_account_simulation(
            user_id, account["_id"], account.get("name", account_name)
        )

    async def enable_simulation(self, user_id: int, account_id: int) -> tuple[bool, str]:
        try:
            from bson import ObjectId
            account = await mongodb.db.accounts.find_one(
                {"_id": ObjectId(account_id), "user_id": user_id}
            )
            if not account:
                return False, "Account not found"
            await mongodb.db.accounts.update_one(
                {"_id": ObjectId(account_id)}, {"$set": {"simulation_enabled": True}}
            )
            account = DataEncryption.decrypt_account_data(account)
            await self._start_account_simulation(
                user_id, account_id, account.get("name", str(account_id))
            )
            return True, "Human-like activity simulation enabled"
        except Exception as e:
            logger.error(f"Failed to enable simulation: {e}")
            return False, f"Error: {str(e)}"

    async def disable_simulation(self, user_id: int, account_id: int) -> tuple[bool, str]:
        try:
            from bson import ObjectId
            account = await mongodb.db.accounts.find_one(
                {"_id": ObjectId(account_id), "user_id": user_id}
            )
            if not account:
                return False, "Account not found"
            await mongodb.db.accounts.update_one(
                {"_id": ObjectId(account_id)}, {"$set": {"simulation_enabled": False}}
            )
            await self.stop_account_simulation(user_id, account_id)
            return True, "Human-like activity simulation disabled"
        except Exception as e:
            logger.error(f"Failed to disable simulation: {e}")
            return False, f"Error: {str(e)}"

    async def stop_account_simulation(self, user_id: int, account_id: str | int) -> None:
        task_key = f"{user_id}_{account_id}"
        async with self._lock:
            task = self.simulation_tasks.pop(task_key, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ── Internal setup ────────────────────────────────────────────────────────

    async def _load_enabled_accounts(self):
        try:
            accounts = await mongodb.db.accounts.find(
                {"simulation_enabled": True}
            ).to_list(length=None)
            for account in accounts:
                account = DataEncryption.decrypt_account_data(account)
                if not account.get("is_active"):
                    continue
                await self._start_account_simulation(
                    account["user_id"],
                    account["_id"],
                    account.get("name", str(account["_id"])),
                )
        except Exception as e:
            logger.error(f"Failed to load enabled accounts: {e}")

    async def _start_account_simulation(
        self, user_id: int, account_id: int, account_name: str
    ):
        task_key = f"{user_id}_{account_id}"
        async with self._lock:
            if task_key in self.simulation_tasks:
                return
            task = asyncio.create_task(
                self._simulation_loop(user_id, account_id, account_name)
            )
            self.simulation_tasks[task_key] = task

    # ── Main loop ─────────────────────────────────────────────────────────────

    async def _simulation_loop(self, user_id: int, account_id: int, account_name: str):
        """Main simulation loop — sleep, wake, act, sleep."""
        while self.running:
            try:
                sleep_time = self._next_session_interval()
                logger.debug(
                    "Activity sim: %s sleeping %.0fs before next session",
                    account_name, sleep_time,
                )
                await asyncio.sleep(sleep_time)
                if not self.running:
                    break
                await self._run_session(user_id, account_id, account_name)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Simulation loop error for {account_name}: {e}")
                await asyncio.sleep(120)

    async def _run_session(self, user_id: int, account_id: int, account_name: str):
        """Simulate one 'opening Telegram' session."""
        client = self._get_client(user_id, account_name)
        if not client or not client.is_connected():
            logger.debug("Activity sim: no connected client for %s", account_name)
            return

        # Go online at the start of the session — just like opening the app
        try:
            from telethon.tl.functions.account import UpdateStatusRequest
            await client(UpdateStatusRequest(offline=False))
        except Exception:
            pass

        num_actions = random.choices(
            [1, 2, 3, 4, 5], weights=[10, 25, 35, 20, 10]
        )[0]
        logger.info(
            "Activity sim: %s — session started, %d action(s)",
            account_name, num_actions,
        )

        for i in range(num_actions):
            try:
                activity = random.choices(
                    list(self.activity_weights.keys()),
                    weights=list(self.activity_weights.values()),
                )[0]
                await self._execute_activity(client, activity, account_id, user_id, account_name)
                if i < num_actions - 1:
                    await asyncio.sleep(self._inter_action_delay())
            except Exception as e:
                logger.debug(f"Activity error ({activity}) for {account_name}: {e}")

        # Go offline when done — like closing the app
        try:
            from telethon.tl.functions.account import UpdateStatusRequest
            await client(UpdateStatusRequest(offline=True))
        except Exception:
            pass

        logger.info("Activity sim: %s — session ended", account_name)

    # ── Activity dispatcher ───────────────────────────────────────────────────

    async def _execute_activity(
        self, client, activity: str, account_id: int, user_id: int, account_name: str
    ):
        activity_map = {
            "open_and_read_chat":    self._open_and_read_chat,
            "read_channel_feed":     self._read_channel_feed,
            "react_to_post":         self._react_to_post,
            "browse_profile":        self._browse_profile,
            "typing_then_cancel":    self._typing_then_cancel,
            "vote_in_poll":          self._vote_in_poll,
            "send_short_reply":      self._send_short_reply,
            "scroll_saved_messages": self._scroll_saved_messages,
        }
        try:
            handler = activity_map.get(activity)
            if handler:
                await handler(client, account_id, user_id, account_name)
        except errors.FloodWaitError as e:
            logger.warning(f"Flood wait for {account_name}: {e.seconds}s")
            await asyncio.sleep(min(e.seconds, 60))
        except Exception as e:
            logger.debug(f"Activity '{activity}' failed for {account_name}: {e}")

    # ── Individual activities ─────────────────────────────────────────────────

    async def _open_and_read_chat(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Open a group/DM, read a few messages, mark them as read."""
        dialogs = await client.get_dialogs(limit=30)
        # Prefer dialogs with unread messages — that's why a human opens them
        candidates = sorted(
            [d for d in dialogs if d.unread_count > 0],
            key=lambda d: d.unread_count, reverse=True,
        )
        if not candidates:
            candidates = [d for d in dialogs if d.is_group or d.entity]
        if not candidates:
            return

        dialog = random.choice(candidates[:10])
        messages = await client.get_messages(dialog, limit=random.randint(5, 15))

        # Simulate reading each message with realistic per-character timing
        for msg in messages:
            if msg.text:
                read_time = self._reading_time(msg.text)
                await asyncio.sleep(read_time)

        # Mark as read — this is what actually happens when you open a chat
        try:
            await client.send_read_acknowledge(dialog)
        except Exception:
            pass

        await self._log_activity(
            account_id, user_id,
            f"Read chat: {getattr(dialog, 'name', '?')}",
            len(messages),
        )

    async def _read_channel_feed(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Scroll through a channel feed, linger on interesting posts."""
        dialogs = await client.get_dialogs(limit=50)
        channels = [d for d in dialogs if d.is_channel and not d.is_group]
        if not channels:
            return

        channel = random.choice(channels)
        messages = await client.get_messages(channel, limit=random.randint(8, 20))

        for msg in messages:
            # Linger longer on posts with media or lots of text
            if msg.media:
                await asyncio.sleep(random.uniform(2, 6))
            if msg.text:
                await asyncio.sleep(self._reading_time(msg.text))

        try:
            await client.send_read_acknowledge(channel)
        except Exception:
            pass

        await self._log_activity(
            account_id, user_id,
            f"Read channel: {getattr(channel, 'name', '?')}",
            len(messages),
        )

    async def _react_to_post(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """React to a recent post in a channel or group."""
        dialogs = await client.get_dialogs(limit=30)
        entities = [d for d in dialogs if d.is_channel or d.is_group]
        if not entities:
            return

        entity = random.choice(entities)
        messages = await client.get_messages(entity, limit=15)
        # Only react to posts from others, not our own
        candidates = [m for m in messages if m.id and not m.out and m.text]
        if not candidates:
            return

        message = random.choice(candidates)
        # Weight common reactions higher
        reactions = ["👍", "❤️", "🔥", "🎉", "😊", "👏", "💯", "😍", "🤩", "✅"]
        weights =  [30,    20,    15,    8,     7,     7,     5,     4,     3,     1]
        emoji = random.choices(reactions, weights=weights)[0]

        # Pause before reacting — like a human reading and deciding
        await asyncio.sleep(random.uniform(1.5, 4.0))

        await client(
            functions.messages.SendReactionRequest(
                peer=entity,
                msg_id=message.id,
                reaction=[types.ReactionEmoji(emoticon=emoji)],
            )
        )
        await self._log_activity(
            account_id, user_id,
            f"Reacted {emoji} in {getattr(entity, 'name', '?')}",
        )

    async def _browse_profile(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Tap on someone's name to view their profile."""
        dialogs = await client.get_dialogs(limit=20)
        groups = [d for d in dialogs if d.is_group]
        if not groups:
            return

        group = random.choice(groups)
        messages = await client.get_messages(group, limit=20)
        # Pick a real user from recent senders
        senders = [m.sender for m in messages if m.sender and not getattr(m.sender, "bot", True)]
        if not senders:
            return

        sender = random.choice(senders)
        await client(functions.users.GetFullUserRequest(sender))
        # Humans spend 3–10 seconds looking at a profile
        await asyncio.sleep(random.uniform(3, 10))
        await self._log_activity(
            account_id, user_id,
            f"Viewed profile: {getattr(sender, 'first_name', '?')}",
        )

    async def _typing_then_cancel(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Show typing indicator then cancel — changed mind."""
        dialogs = await client.get_dialogs(limit=20)
        chats = [d for d in dialogs if d.is_group or not d.is_channel]
        if not chats:
            return

        chat = random.choice(chats)
        await client(
            functions.messages.SetTypingRequest(
                peer=chat, action=types.SendMessageTypingAction()
            )
        )
        # Type for a realistic amount of time then stop
        typing_time = random.uniform(2.5, 12.0)
        await asyncio.sleep(typing_time)
        try:
            await client(
                functions.messages.SetTypingRequest(
                    peer=chat, action=types.SendMessageCancelAction()
                )
            )
        except Exception:
            pass
        await self._log_activity(
            account_id, user_id,
            f"Typed then cancelled in {getattr(chat, 'name', '?')}",
        )

    async def _vote_in_poll(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Vote in an open poll."""
        dialogs = await client.get_dialogs(limit=30)
        entities = [d for d in dialogs if d.is_channel or d.is_group]
        if not entities:
            return

        for entity in random.sample(entities, min(5, len(entities))):
            try:
                messages = await client.get_messages(entity, limit=30)
                for msg in messages:
                    if (
                        msg.media
                        and isinstance(msg.media, MessageMediaPoll)
                        and not msg.media.poll.closed
                    ):
                        poll = msg.media.poll
                        if poll.answers:
                            # Pause to "read" the poll
                            await asyncio.sleep(random.uniform(2, 5))
                            answer = random.choice(poll.answers)
                            await client(
                                functions.messages.SendVoteRequest(
                                    peer=entity,
                                    msg_id=msg.id,
                                    options=[answer.option],
                                )
                            )
                            await self._log_activity(
                                account_id, user_id,
                                f"Voted in poll in {getattr(entity, 'name', '?')}",
                            )
                            return
            except Exception:
                continue

    async def _send_short_reply(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Rarely send a very short, natural-sounding reply."""
        dialogs = await client.get_dialogs(limit=20)
        groups = [d for d in dialogs if d.is_group and not d.is_channel]
        if not groups:
            return

        group = random.choice(groups)
        messages = await client.get_messages(group, limit=10)
        # Only reply to other people's messages
        candidates = [m for m in messages if not m.out and m.text]
        if not candidates:
            return

        message = random.choice(candidates)
        replies = ["👍", "Nice!", "Thanks!", "Interesting", "Agree", "😊", "Cool"]
        reply_text = random.choice(replies)

        # Simulate reading + deciding to reply
        await asyncio.sleep(random.uniform(2, 6))
        await client.send_message(group, reply_text, reply_to=message.id)
        await self._log_activity(
            account_id, user_id,
            f"Replied '{reply_text}' in {getattr(group, 'name', '?')}",
        )

    async def _scroll_saved_messages(
        self, client, account_id: int, user_id: int, account_name: str
    ):
        """Scroll through Saved Messages — a very common human habit."""
        try:
            messages = await client.get_messages("me", limit=random.randint(5, 10))
            for msg in messages:
                if msg.text:
                    await asyncio.sleep(self._reading_time(msg.text))
                elif msg.media:
                    await asyncio.sleep(random.uniform(1, 3))
            await self._log_activity(
                account_id, user_id, "Scrolled Saved Messages", len(messages)
            )
        except Exception as e:
            logger.debug(f"Saved messages scroll error: {e}")

    # ── Timing helpers ────────────────────────────────────────────────────────

    def _next_session_interval(self) -> float:
        """How long to sleep before the next 'opening Telegram' session."""
        pattern = random.choices(
            ["very_active", "active", "moderate", "casual"],
            weights=[30, 40, 20, 10],
        )[0]
        if pattern == "very_active":
            return random.uniform(120, 300)    # 2–5 min
        elif pattern == "active":
            return random.uniform(300, 900)    # 5–15 min
        elif pattern == "moderate":
            return random.uniform(900, 1800)   # 15–30 min
        else:
            return random.uniform(1800, 3600)  # 30–60 min

    def _inter_action_delay(self) -> float:
        """Short pause between two actions within the same session."""
        base = random.uniform(3, 15)
        if random.random() < 0.1:
            base += random.uniform(10, 40)  # brief distraction
        return base

    def _reading_time(self, text: str) -> float:
        """Estimate realistic reading time for a piece of text."""
        if not text:
            return random.uniform(0.3, 1.0)
        words = len(text.split())
        wpm = random.uniform(180, 280)
        base = (words / wpm) * 60
        # Links / mentions slow reading
        if any(x in text for x in ("http", "@", "#")):
            base *= 1.3
        return max(0.5, min(base * random.uniform(0.8, 1.5), 15.0))

    # ── Logging & stats ───────────────────────────────────────────────────────

    async def _log_activity(self, account_id: int, user_id: int, action: str, *details):
        try:
            task_key = f"{user_id}_{account_id}"
            if task_key not in self.stats:
                self.stats[task_key] = {
                    "total_actions": 0,
                    "last_session": "Never",
                    "actions": [],
                }
            s = self.stats[task_key]
            s["total_actions"] += 1
            s["last_session"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            desc = action
            if details:
                desc += ": " + ", ".join(map(str, details))
            s["actions"] = ([desc] + s["actions"])[:20]
            logger.debug("Activity sim logged: %s", desc)
        except Exception as e:
            logger.debug(f"Log activity error: {e}")

    async def get_simulation_stats(self, user_id: int) -> Dict[str, Any]:
        try:
            accounts = await mongodb.db.accounts.find(
                {"user_id": user_id, "simulation_enabled": True}
            ).to_list(length=None)
            stats = {
                "total_accounts": len(accounts),
                "active_simulations": 0,
                "accounts": [],
            }
            for account in accounts:
                account = DataEncryption.decrypt_account_data(account)
                task_key = f"{user_id}_{account['_id']}"
                is_active = task_key in self.simulation_tasks
                if is_active:
                    stats["active_simulations"] += 1
                account_stats = self.stats.get(task_key, {})
                stats["accounts"].append({
                    "name": account.get("name", str(account["_id"])),
                    "active": is_active,
                    "enabled": account.get("simulation_enabled", False),
                    "total_actions": account_stats.get("total_actions", 0),
                    "last_session": account_stats.get("last_session", "Never"),
                    "recent_actions": account_stats.get("actions", [])[:5],
                })
            return stats
        except Exception as e:
            logger.error(f"Failed to get simulation stats: {e}")
            return {"error": str(e)}

    def _get_client(self, user_id: int, account_name: str):
        return self.bot_manager.get_client(user_id, account_name)
