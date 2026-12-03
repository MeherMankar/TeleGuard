"""Message handlers for user input processing"""

import asyncio
import logging
import os
import re
import time
import traceback

from telethon import events
from telethon.errors import FloodWaitError, PhoneNumberInvalidError

from ..core.cleanup_types import parse_cleanup_types
from ..core.mongo_database import mongodb
from ..core.otp_protection import otp_expiry_fields
from ..utils.crypto_utils import DataEncryption
from ..utils.network_helpers import retry_async

logger = logging.getLogger(__name__)


class MessageHandlers:
    """Handles user message input and pending actions"""

    def __init__(self, bot_manager):
        self.bot_manager = bot_manager
        self.bot = bot_manager.bot
        self.auth_manager = bot_manager.auth_manager
        self.pending_actions = bot_manager.pending_actions
        self.user_clients = bot_manager.user_clients
        self.messaging_manager = bot_manager.messaging_manager
        self.template_handler = getattr(bot_manager, "template_handler", None)
        self.secure_2fa = getattr(bot_manager, "secure_2fa", None)
        self.session_backup = getattr(bot_manager, "session_backup", None)

    def register_handlers(self):
        """Register message handlers"""
        @self.bot.on(events.NewMessage(func=lambda e: e.photo))
        async def photo_handler(event):
            await self._handle_photo_upload(event)

        @self.bot.on(events.NewMessage(func=lambda e: e.document))
        async def document_handler(event):
            await self._handle_document_upload(event)

        @self.bot.on(events.NewMessage(chats=[777000, 42777]))
        async def otp_fetch_handler(event):
            await self._handle_otp_fetch(event)

        @self.bot.on(events.NewMessage(incoming=True))
        async def reply_handler(event):
            await self._handle_reply_with_error_handling(event)

    async def fetch_recent_otp(self, user_id):
        """Fetch recent OTP messages from Telegram official account"""
        try:
            if user_id not in self.bot_manager.pending_fresh_sessions:
                return False

            telegram_accounts = [777000, 42777]
            for account_id in telegram_accounts:
                if await self._check_account_for_otp(user_id, account_id):
                    return True
            return False
        except Exception as e:
            logger.error(f"Error fetching recent OTP: {e}")
            return False

    async def _handle_photo_upload(self, event):
        """Handle photo uploads for profile changes"""
        user_id = event.sender_id
        if user_id not in self.pending_actions:
            return
        action = self.pending_actions[user_id].get("action")
        if action in ["change_profile_photo", "change_photo"]:
            account_id = self.pending_actions[user_id].get("account_id")
            photo_path = None
            temporary_paths = []
            try:
                from bson import ObjectId
                import tempfile

                account = await mongodb.db.accounts.find_one(
                    {"_id": ObjectId(account_id), "user_id": user_id}
                )
                if account:
                    account = DataEncryption.decrypt_account_data(account)
                    client = self.bot_manager.get_client(user_id, account)
                    if client:
                        with tempfile.NamedTemporaryFile(
                            delete=False, suffix=".jpg"
                        ) as tmp:
                            photo_path = tmp.name
                            temporary_paths.append(photo_path)
                        downloaded_path = await event.download_media(file=photo_path)
                        if downloaded_path:
                            photo_path = downloaded_path
                            if photo_path not in temporary_paths:
                                temporary_paths.append(photo_path)
                        if not photo_path or not os.path.exists(photo_path):
                            await event.reply("❌ Invalid file path")
                            return
                        from telethon import functions

                        uploaded_file = await client.upload_file(photo_path)
                        await client(
                            functions.photos.UploadProfilePhotoRequest(
                                file=uploaded_file
                            )
                        )
                        await event.reply("✅ Profile photo updated successfully!")
                    else:
                        await event.reply("❌ Account client not found")
                else:
                    await event.reply("❌ Account not found")
            except Exception as e:
                logger.exception("Failed to update profile photo")
                await event.reply(f"❌ Failed to update profile photo: {e}")
            finally:
                for temporary_path in temporary_paths:
                    try:
                        if os.path.exists(temporary_path):
                            os.remove(temporary_path)
                    except OSError:
                        logger.exception("Failed to remove temporary profile photo")
                pending_action = self.pending_actions.get(user_id)
                if (
                    pending_action
                    and pending_action.get("action") == action
                    and pending_action.get("account_id") == account_id
                ):
                    self.pending_actions.pop(user_id, None)

    async def _handle_document_upload(self, event):
        """Handle document uploads for session file imports and ZIP bulk imports"""
        user_id = event.sender_id
        if user_id not in self.pending_actions:
            return
        
        action = self.pending_actions[user_id].get("action")
        if action == "session_file_login":
            await self._process_session_file_login(event, user_id)
        elif action == "session_bulk_import":
            await self._process_bulk_import(event, user_id)
        elif action == "session_tdata_import":
            await self._process_tdata_import(event, user_id)
        elif action == "import_session_file":
            await self._process_import_session_file(event, user_id)
        elif action == "import_zip_sessions":
            await self._process_import_zip(event, user_id)
        elif action == "import_tdata_session":
            await self._process_tdata_import(event, user_id)

    async def _handle_user_reply(self, event):
        """Handle user text replies for pending actions"""
        user_id = event.sender_id
        if not user_id:
            return
        raw_text = getattr(event, "raw_text", None)
        if raw_text is None:
            raw_text = getattr(event, "text", "") or ""
        message = str(raw_text).strip()

        if message.startswith("/"):
            return

        # Deliver to backup 2FA queue if one is waiting for this user
        vault_queues = getattr(self.bot_manager, "_vault_2fa_queues", {})
        if user_id in vault_queues:
            q = vault_queues[user_id]
            if not q.full():
                # Delete the password message for security
                try:
                    await event.delete()
                except Exception:
                    pass
                await q.put(message)
                return

        # Check if the message is a menu button (to avoid treating it as pending action input)
        menu_buttons = [
            "📱 Account Settings", "Account Settings",
            "🛡️ OTP Manager", "OTP Manager",
            "💬 Messaging", "Messaging",
            "📢 Channels", "Channels",
            "👥 Contacts", "Contacts",
            "🎭 SpamMaster", "SpamMaster", "🎯 SpamMaster",
            "🧹 Cleanup", "Cleanup",
            "❓ Help", "Help",
            "🆘 Support", "Support",
            "⚙️ Developer Panel", "🔧 Developer Panel", "🔧 Developer", "Developer Panel", "Developer",
            "🌐 Proxy Manager", "Proxy Manager", "Proxy"
        ]
        if message in menu_buttons:
            self.pending_actions.pop(user_id, None)
            return

        logger.info(
            "Message handler received input from user %s (%s characters)",
            user_id,
            len(message),
        )
        logger.info(f"Pending actions keys: {list(self.pending_actions.keys())}")
        if user_id in self.pending_actions:
            pending_action = self.pending_actions[user_id]
            action_name = (
                pending_action.get("action") or pending_action.get("type")
                if isinstance(pending_action, dict)
                else type(pending_action).__name__
            )
            logger.info("User %s has pending action %s", user_id, action_name)

        if await self._is_admin_group_message(user_id, event.chat_id):
            return

        if await self._handle_transfer_ownership(event, user_id, message):
            return

        if await self._handle_fresh_session_input(event, user_id, message):
            return

        if await self._handle_command_cleanup(user_id, message):
            return

        if await self._handle_session_login_otp(event, user_id, message):
            return

        if not await self._validate_pending_action(event, user_id):
            return

        await self._route_pending_action(event, user_id, message)

    async def _handle_auth_actions(self, event, user, action, message):
        """Handle authentication related actions"""
        user_id = event.sender_id
        if action == "add_account":
            await self._process_add_account(event, user_id, message)
        elif action == "verify_otp" or action == "phone_login":
            await self._process_verify_otp(event, user_id, message, user)
        elif action == "verify_2fa" or action == "2fa_password":
            await self._process_verify_2fa(event, user_id, message, user)

    async def _process_add_account(self, event, user_id, phone):
        """Process adding new account"""
        # Validate phone number format
        if not phone.startswith("+"):
            await event.reply(
                "Please provide phone number with country code (e.g., +1234567890)"
            )
            return

        # Basic phone number validation
        if not re.match(r"^\+[1-9]\d{1,14}$", phone):
            await event.reply(
                "❌ Invalid phone number format. Please use international format with country code (e.g., +1234567890)"
            )
            return

        try:
            # OtpBypassContext disables the OTP destroyer on ALL user accounts
            # and writes a wildcard allowlist entry for this phone, then restores
            # everything when the account-addition flow completes (or fails).
            # We enter it here and store it so _process_verify_otp can exit it.
            from ..core.otp_protection import OtpBypassContext
            bypass_ctx = OtpBypassContext(
                self.bot_manager, user_id, phone,
                duration_seconds=600, reason="account_addition"
            )
            await bypass_ctx.__aenter__()
            # Store on pending_actions so _process_verify_otp can exit it
            self.pending_actions[user_id] = {
                "action": "verify_otp",
                "phone": phone,
                "otp_destroyer": False,
                "_bypass_ctx": bypass_ctx,
            }

            await self.auth_manager.start_auth(user_id, phone, use_otp_destroyer=False)

            await event.reply(
                f"📨 OTP sent to {phone}\n\n"
                f"📲 **Enter your verification code:**\n"
                f"Formats accepted: `12345`, `1 2 3 4 5`, or `1-2-3-4-5`"
            )

            # Only attempt auto-fetch if the user already has connected accounts
            # that can read the 777000 OTP message on their behalf.
            # For first-time /add there are no connected clients — skip auto-fetch
            # entirely so the user isn't left waiting 24s for nothing.
            session_login = getattr(self.bot_manager, "session_login_handler", None)
            has_connected = (
                session_login is not None
                and bool(self.bot_manager.user_clients.get(user_id))
            )

            otp_code = None
            if has_connected:
                await event.reply("⏳ Attempting to fetch code automatically...")
                try:
                    for attempt in range(12):       # up to ~24 s, 2 s per attempt
                        await asyncio.sleep(2)
                        try:
                            otp_code = await asyncio.wait_for(
                                session_login._fetch_otp_from_telegram(user_id, phone),
                                timeout=5.0,
                            )
                        except asyncio.TimeoutError:
                            pass
                        except Exception as fetch_err:
                            logger.debug(f"OTP fetch attempt {attempt+1} error: {fetch_err}")
                        if otp_code:
                            break
                    if not otp_code:
                        try:
                            otp_code = await asyncio.wait_for(
                                session_login._fetch_otp_fallback(user_id, phone),
                                timeout=5.0,
                            )
                        except Exception:
                            pass
                except Exception as auto_err:
                    logger.warning(f"Auto-OTP fetch failed for {phone}: {auto_err}")

            if otp_code:
                # Auto-complete — no user interaction needed
                logger.info("Auto-fetched OTP for %s; completing authentication", phone)
                await event.reply("✅ OTP auto-fetched. Verifying...")
                await self._process_verify_otp(event, user_id, otp_code, None)
            # If otp_code is None, the prompt was already sent above — user types the code
        except PhoneNumberInvalidError as e:
            self.pending_actions.pop(user_id, None)
            from ..utils.error_handler import ErrorHandler

            logger.info("Telegram rejected the phone number for user %s", user_id)
            await event.reply(ErrorHandler.get_user_friendly_error(e))
        except FloodWaitError as e:
            self.pending_actions.pop(user_id, None)
            wait_seconds = e.seconds
            wait_minutes = wait_seconds // 60
            wait_hours = wait_minutes // 60
            if wait_hours > 0:
                time_str = f"{wait_hours}h {wait_minutes % 60}m"
            elif wait_minutes > 0:
                time_str = f"{wait_minutes}m"
            else:
                time_str = f"{wait_seconds}s"
            await event.reply(
                f"⏰ Rate limited! Please wait {time_str} before requesting OTP for this number again.\n\nTry using a different phone number or wait for the cooldown to expire."
            )
        except (ValueError, ConnectionError, TimeoutError) as e:
            error_msg = str(e)
            # Clear pending actions on error
            self.pending_actions.pop(user_id, None)

            if "phone number is invalid" in error_msg.lower():
                await event.reply(
                    "❌ Invalid phone number. Please check the number and try again.\n\nMake sure to include the correct country code."
                )
            elif "wait of" in error_msg and "seconds is required" in error_msg:
                wait_match = re.search(r"wait of (\d+) seconds", error_msg)
                if wait_match:
                    wait_seconds = int(wait_match.group(1))
                    wait_minutes = wait_seconds // 60
                    wait_hours = wait_minutes // 60
                    if wait_hours > 0:
                        time_str = f"{wait_hours}h {wait_minutes % 60}m"
                    else:
                        time_str = f"{wait_minutes}m"
                    await event.reply(
                        f"⏰ Rate limited! Please wait {time_str} before requesting OTP for this number again.\n\nTry using a different phone number or wait for the cooldown to expire."
                    )
                else:
                    await event.reply(f"Rate limited: {error_msg}")
            else:
                await event.reply(f"❌ Error sending OTP: {error_msg}")

    async def _process_verify_otp(self, event, user_id, code, user):
        """Process OTP verification"""
        phone = self.pending_actions[user_id].get("phone")

        # Normalize OTP code format - handle "12345", "1-2-3-4-5", and "/12345" formats
        normalized_code = code.replace("-", "").replace(" ", "").strip().lstrip("/")

        logger.info("User is verifying an OTP code")
        await event.reply(f"Verifying OTP {normalized_code}...")
        try:
            session_string = await self.auth_manager.complete_auth(
                user_id, normalized_code
            )
            logger.info("Account authentication completed successfully")
            if session_string == "OTP_DESTROYED":
                await event.reply("OTP code destroyed successfully!")
                self.pending_actions.pop(user_id, None)
                return
            account_id = await mongodb.create_account(
                user_id=user_id,
                phone=phone,
                name=phone,
                session_string=session_string,
                is_active=True,
                otp_destroyer_enabled=False,
            )
            logger.info("New account added to user's account list")
            # Store session in MongoDB backup system (if enabled)
            if self.session_backup:
                try:
                    self.session_backup.store_session(phone, session_string)
                    logger.info(f"Session backed up to MongoDB for {phone}")
                except Exception as e:
                    logger.error(f"Failed to backup session for {phone}: {e}")
            await self.bot_manager.start_user_client(user_id, phone, session_string)

            # Exit OTP bypass context (restores all destroyer states)
            try:
                bypass_ctx = self.pending_actions.get(user_id, {}).get("_bypass_ctx")
                if bypass_ctx:
                    await bypass_ctx.__aexit__(None, None, None)
            except Exception as e:
                logger.warning("Could not exit OTP bypass context: %s", e)

            # Remove OTP protection after successful account addition
            try:
                await mongodb.db.otp_protections.delete_one(
                    {
                        "phone": phone,
                        "user_id": user_id,
                        "reason": "account_addition",
                    }
                )
            except Exception as e:
                logger.warning(f"Failed to remove OTP protection: {e}")

            # Fetch and store real account name
            await self._fetch_and_store_account_name(user_id, phone)

            # Notify webapp via WebSocket so it refreshes account list in real-time
            try:
                from backend.notifier import notify
                await notify(user_id, {
                    "type": "account_added",
                    "phone": phone,
                    "name": phone,
                    "source": "bot",
                })
            except Exception as ws_err:
                logger.debug(f"WebSocket notify skipped: {ws_err}")

            # Log to logs bot
            try:
                from ..utils.logger import BotLogger

                try:
                    user = await self.bot.get_entity(user_id)
                    username = user.username if hasattr(user, "username") else None
                except BaseException:
                    username = None
                await BotLogger.log_account_added(user_id, phone, username)
            except Exception as log_error:
                logger.error(f"Failed to log account addition: {log_error}")

            await event.reply(
                f"✅ Account {phone} added successfully!\nUse /toggle_protection to enable OTP destroyer."
            )
            # Schedule vault session creation in background (non-blocking)
            if account_id:
                asyncio.create_task(
                    self._create_vault_session(user_id, account_id, phone, phone)
                )
            self.pending_actions.pop(user_id, None)
        except Exception as e:
            error_msg = str(e)
            if "Two-factor" in error_msg or "password" in error_msg.lower():
                # Expected flow — 2FA required, auth_handler already sent the prompt
                logger.info(f"2FA required for user during OTP verification: {error_msg}")
                return
            logger.error(f"Auth error: {error_msg}")
            if "expired" in error_msg.lower():
                await event.reply(
                    "❌ The confirmation code has expired. Please request a new OTP by adding the account again."
                )
                self.pending_actions.pop(user_id, None)
            elif "invalid" in error_msg.lower():
                await event.reply(
                    "❌ Invalid OTP code. Please check the code and try again."
                )
                # Don't clear pending actions for invalid code - allow retry
            else:
                await event.reply(f"❌ Authentication failed: {error_msg}")
                # Exit bypass context and clean up on terminal failure
                try:
                    bypass_ctx = self.pending_actions.get(user_id, {}).get("_bypass_ctx")
                    if bypass_ctx:
                        await bypass_ctx.__aexit__(None, None, None)
                except Exception:
                    pass
                self.pending_actions.pop(user_id, None)

    async def _process_verify_2fa(self, event, user_id, password, user):
        """Process 2FA verification"""
        phone = self.pending_actions[user_id].get("phone")
        await event.reply("Verifying 2FA password...")
        try:
            session_string = await self.auth_manager.complete_auth(
                user_id, code=None, password=password
            )
            if session_string == "OTP_DESTROYED":
                await event.reply("OTP code destroyed successfully!")
                return
            account_id = await mongodb.create_account(
                user_id=user_id,
                phone=phone,
                name=phone,
                session_string=session_string,
                is_active=True,
                otp_destroyer_enabled=False,
            )
            # Store 2FA password automatically
            if account_id and self.bot_manager:
                try:
                    from ..core.database_manager import db_manager

                    await db_manager.store_2fa_password(user_id, account_id, password)
                except Exception as e:
                    logger.error(f"Failed to store 2FA password: {e}")
            if self.session_backup:
                try:
                    self.session_backup.store_session(phone, session_string)
                    logger.info(f"Session backed up to MongoDB for {phone}")
                except Exception as e:
                    logger.error(f"Failed to backup session for {phone}: {e}")
            await self.bot_manager.start_user_client(user_id, phone, session_string)

            # Fetch and store real account name
            await self._fetch_and_store_account_name(user_id, phone)

            # Notify webapp via WebSocket so it refreshes account list in real-time
            try:
                from backend.notifier import notify
                await notify(user_id, {
                    "type": "account_added",
                    "phone": phone,
                    "name": phone,
                    "source": "bot",
                })
            except Exception as ws_err:
                logger.debug(f"WebSocket notify skipped: {ws_err}")

            # Log to logs bot
            try:
                from ..utils.logger import BotLogger

                try:
                    user = await self.bot.get_entity(user_id)
                    username = user.username if hasattr(user, "username") else None
                except BaseException:
                    username = None
                await BotLogger.log_account_added(user_id, phone, username)
            except Exception as log_error:
                logger.error(f"Failed to log account addition: {log_error}")

            await event.reply(
                f"✅ Account {phone} added successfully!\nUse /toggle_protection to enable OTP destroyer."
            )
            # Schedule vault session creation in background (non-blocking)
            if account_id:
                asyncio.create_task(
                    self._create_vault_session(user_id, account_id, phone, phone)
                )
        except Exception as e:
            error_msg = str(e)
            logger.error(f"2FA error for user {user_id}: {error_msg}")
            if "attempts left" in error_msg or "Try again in" in error_msg:
                # Password retry case - keep pending action for retry
                await event.reply(f"❌ {error_msg}")
                return  # Don't clear pending actions
            elif "Too many incorrect attempts" in error_msg:
                # Terminal failure - clear everything
                await event.reply(f"❌ {error_msg}")
            else:
                # Other errors - show full error message
                await event.reply(
                    f"❌ 2FA failed: {error_msg if error_msg else 'Unknown error'}"
                )
        # Cleanup pending actions after 2FA processing (except for retries)
        if user_id in self.pending_actions:
            self.pending_actions.pop(user_id, None)

    async def _create_vault_session(
        self, user_id: int, account_id: str, phone: str, name: str,
        twofa_password: str = None,
    ) -> None:
        """Background task: create a vault (backup) session for a newly added account."""
        try:
            from ..utils.session_vault import session_vault
            result = await session_vault.create_and_store(
                self.bot_manager, user_id, account_id, phone, name,
                twofa_password=twofa_password,
            )
            if result == "NEEDS_2FA":
                # Ask the user for their 2FA password, store it, then retry
                self.pending_actions[user_id] = {
                    "action": "vault_2fa_password",
                    "account_id": account_id,
                    "phone": phone,
                    "name": name,
                }
                try:
                    await self.bot.send_message(
                        user_id,
                        f"🔐 **2FA Password Required for Vault Backup**\n\n"
                        f"📱 Account: **{name}** ({phone})\n\n"
                        f"This account has 2FA enabled but no password is stored.\n"
                        f"Please send your 2FA password so the vault backup can be created "
                        f"and the password stored for future automatic backups.\n\n"
                        f"⚠️ Your message will be deleted immediately after processing.",
                    )
                except Exception:
                    self.pending_actions.pop(user_id, None)
            elif result:
                logger.info("Vault session created for account %s (%s)", name, phone)
            else:
                logger.warning(
                    "Vault session creation returned False for %s — will retry at next startup",
                    phone,
                )
        except asyncio.CancelledError:
            pass  # bot shutting down — exit cleanly
        except Exception:
            logger.warning(
                "Could not create vault session for %s — will retry at next startup",
                phone,
                exc_info=True,
            )

    async def _handle_2fa_actions(self, event, user, action, message):
        """Handle 2FA related actions"""
        user_id = event.sender_id
        if action == "set_2fa_password":
            account_id = self.pending_actions[user_id].get("account_id")
            if account_id:
                success = await self.secure_2fa.set_2fa_password(
                    user_id, account_id, message
                )
                if success:
                    await event.reply("🔐 2FA password set successfully!")
                else:
                    await event.reply("❌ Failed to set 2FA password.")
            else:
                await event.reply("❌ Account ID not found")
            self.pending_actions.pop(user_id, None)

    async def _handle_2fa_management_actions(self, event, user, action, message):
        """Handle 2FA management actions from menu system"""
        user_id = event.sender_id

        # Try to use twofa_commands handler if available
        twofa_handler = None
        if hasattr(self.bot_manager, "twofa_commands"):
            twofa_handler = self.bot_manager.twofa_commands
        elif hasattr(self.bot_manager.account_manager, "twofa_commands"):
            twofa_handler = self.bot_manager.account_manager.twofa_commands

        if twofa_handler:
            # Use the twofa_commands handler
            handled = await twofa_handler.handle_text_message(event, user_id, message)
            if handled:
                return

        # Fallback to old implementation
        account_id = self.pending_actions[user_id].get("account_id")

        # Delete the user's message for security (edit-first fallback)
        try:
            try:
                await event.edit("")
            except Exception:
                try:
                    await event.delete()
                except Exception:
                    pass
        except (OSError, IOError):
            pass

        if not account_id:
            await self.bot.send_message(user_id, "❌ Account ID not found")
            self.pending_actions.pop(user_id, None)
            return

        if action == "change_2fa_current":
            # This is the current password, now ask for new password
            current_password = message.strip()

            # Verify current password first
            if hasattr(self.bot_manager, "twofa_manager"):
                is_valid = await self.bot_manager.twofa_manager.verify_current_password(
                    user_id, account_id, current_password
                )
                if is_valid:
                    # Current password is correct, now ask for new password
                    self.pending_actions[user_id] = {
                        "action": "change_2fa_new",
                        "account_id": account_id,
                        "current_password": current_password,
                    }
                    await self.bot.send_message(
                        user_id,
                        "✅ Current password verified!\n\n🔑 **Set New 2FA Password**\n\nReply with your new 2FA password:\n\n⚠️ Message will be deleted after processing for security.",
                    )
                else:
                    await self.bot.send_message(
                        user_id, "❌ Current password is incorrect"
                    )
                    self.pending_actions.pop(user_id, None)
            else:
                await self.bot.send_message(user_id, "❌ 2FA management not available")
                self.pending_actions.pop(user_id, None)

        elif action == "change_2fa_new":
            # This is the new password
            new_password = message.strip()
            current_password = self.pending_actions[user_id].get("current_password")

            if hasattr(self.bot_manager, "twofa_manager"):
                success = await self.bot_manager.twofa_manager.change_2fa_password(
                    user_id, account_id, current_password, new_password
                )
                if success:
                    await self.bot.send_message(
                        user_id, "✅ 2FA password changed successfully!"
                    )
                else:
                    await self.bot.send_message(
                        user_id, "❌ Failed to change 2FA password"
                    )
            else:
                await self.bot.send_message(user_id, "❌ 2FA management not available")

            self.pending_actions.pop(user_id, None)

        elif action == "remove_2fa_password":
            # This is the current password for removal
            current_password = message.strip()

            if hasattr(self.bot_manager, "twofa_manager"):
                success = await self.bot_manager.twofa_manager.remove_2fa_password(
                    user_id, account_id, current_password
                )
                if success:
                    await self.bot.send_message(
                        user_id,
                        "✅ 2FA password removed successfully!\n\n⚠️ Your account is now less secure.",
                    )
                else:
                    await self.bot.send_message(
                        user_id,
                        "❌ Failed to remove 2FA password. Check your password.",
                    )
            else:
                await self.bot.send_message(user_id, "❌ 2FA management not available")

            self.pending_actions.pop(user_id, None)

        elif action == "set_2fa_password":
            # This is setting a new 2FA password
            new_password = message.strip()

            if hasattr(self.bot_manager, "twofa_manager"):
                success = await self.bot_manager.twofa_manager.set_2fa_password(
                    user_id, account_id, new_password
                )
                if success:
                    await self.bot.send_message(
                        user_id, "✅ 2FA password set successfully!"
                    )
                else:
                    await self.bot.send_message(
                        user_id, "❌ Failed to set 2FA password"
                    )
            else:
                await self.bot.send_message(user_id, "❌ 2FA management not available")

            self.pending_actions.pop(user_id, None)

    async def _handle_profile_actions(self, event, user, action, message):
        """Handle profile related actions"""
        user_id = event.sender_id
        pending_action = self.pending_actions.get(user_id)
        if not pending_action:
            return
        account_id = pending_action.get("account_id")
        try:
            if action in ["change_profile_name", "change_name"]:
                names = message.split(" ", 1)
                first_name = names[0]
                last_name = names[1] if len(names) > 1 else ""
                from bson import ObjectId

                account = await mongodb.db.accounts.find_one(
                    {"_id": ObjectId(account_id), "user_id": user_id}
                )
                if account:
                    account = DataEncryption.decrypt_account_data(account)
                    client = await self._get_or_reconnect_client(user_id, account)

                    if client:
                        try:
                            from telethon import functions

                            await client(
                                functions.account.UpdateProfileRequest(
                                    first_name=first_name, last_name=last_name
                                )
                            )
                            await event.reply(
                                f"✅ Profile name updated to: {first_name} {last_name}"
                            )
                        except Exception as e:
                            logger.exception("Failed to update profile name")
                            await event.reply(f"❌ Failed to update name: {e}")
                    else:
                        await event.reply("❌ Could not connect to account")
                else:
                    await event.reply("❌ Account not found")
            elif action == "change_username":
                username = message.replace("@", "").strip()
                from bson import ObjectId

                account = await mongodb.db.accounts.find_one(
                    {"_id": ObjectId(account_id), "user_id": user_id}
                )
                if account:
                    account = DataEncryption.decrypt_account_data(account)
                    client = await self._get_or_reconnect_client(user_id, account)

                    if client:
                        try:
                            from telethon import functions

                            await client(
                                functions.account.UpdateUsernameRequest(
                                    username=username
                                )
                            )
                            await event.reply(f"✅ Username updated to: @{username}")
                        except Exception as e:
                            logger.exception("Failed to update profile username")
                            await event.reply(f"❌ Failed to update username: {e}")
                    else:
                        await event.reply("❌ Could not connect to account")
                else:
                    await event.reply("❌ Account not found")
            elif action == "change_bio":
                from bson import ObjectId

                account = await mongodb.db.accounts.find_one(
                    {"_id": ObjectId(account_id), "user_id": user_id}
                )
                if account:
                    account = DataEncryption.decrypt_account_data(account)
                    client = await self._get_or_reconnect_client(user_id, account)

                    if client:
                        try:
                            from telethon import functions

                            await client(
                                functions.account.UpdateProfileRequest(about=message)
                            )
                            await event.reply("✅ Bio updated successfully")
                        except Exception as e:
                            logger.exception("Failed to update profile bio")
                            await event.reply(f"❌ Failed to update bio: {e}")
                    else:
                        await event.reply("❌ Could not connect to account")
                else:
                    await event.reply("❌ Account not found")
        except Exception as e:
            logger.exception("Failed to process profile update")
            await event.reply(f"❌ Failed to update profile: {e}")
        finally:
            current_action = self.pending_actions.get(user_id)
            if (
                current_action
                and current_action.get("action") == action
                and current_action.get("account_id") == account_id
            ):
                self.pending_actions.pop(user_id, None)

    async def _get_or_reconnect_client(self, user_id, account):
        """Get client or automatically reconnect if disconnected"""
        phone = account.get("phone")
        session_string = account.get("session_string")

        # Try to find existing client
        user_clients_dict = self.user_clients.get(user_id, {})
        for key in [
            phone,
            account.get("name"),
            account.get("display_name"),
            account.get("first_name"),
            account.get("username"),
        ]:
            if key and key in user_clients_dict:
                client = user_clients_dict[key]
                if client and client.is_connected():
                    return client

        # Try phone variations
        if phone:
            phone_clean = phone.replace("+", "")
            for key in user_clients_dict.keys():
                if phone_clean in str(key).replace("+", ""):
                    client = user_clients_dict[key]
                    if client and client.is_connected():
                        return client

        # Client not found or disconnected - reconnect automatically
        if session_string and phone:
            try:
                logger.info(f"Auto-reconnecting client for {phone}")
                account_name = (
                    account.get("name") or account.get("display_name") or phone
                )
                await self.bot_manager.start_user_client(
                    user_id, account_name, session_string
                )

                # Return the newly connected client
                user_clients_dict = self.user_clients.get(user_id, {})
                return user_clients_dict.get(account_name)
            except Exception as e:
                logger.error(f"Auto-reconnect failed for {phone}: {e}")
                return None

        return None

    async def _handle_messaging_actions(self, event, user, action, message):
        """Handle messaging related actions"""
        user_id = event.sender_id
        if action.startswith("bulk_"):
            await self._handle_bulk_messaging_action(event, user_id, action, message)
            return

        if action == "compose_message_target":
            account_id = self.pending_actions[user_id].get("account_id")
            self.pending_actions[user_id] = {
                "action": "compose_message_content",
                "account_id": account_id,
                "target": message.strip(),
            }
            await event.reply(
                "📝 Now send the message content:\n\n💡 Type 'template' to use a message template"
            )
        elif action == "compose_message_content":
            account_id = self.pending_actions[user_id].get("account_id")
            target = self.pending_actions[user_id].get("target")
            if message.lower() == "template":
                pass

                text, buttons = (
                    await self.bot_manager.template_handler.get_template_selection_menu(
                        user_id
                    )
                )
                await event.reply(text, buttons=buttons)
                return
            from bson import ObjectId

            account = await mongodb.db.accounts.find_one(
                {"_id": ObjectId(account_id), "user_id": user_id}
            )
            if not account:
                await event.reply("❌ Account not found.")
                self.pending_actions.pop(user_id, None)
                return

            account = DataEncryption.decrypt_account_data(account)
            account_name = (
                account.get("name")
                or account.get("phone")
                or account.get("display_name", "Unknown")
            )

            # Check if client is connected
            client = self.user_clients.get(user_id, {}).get(account_name)
            if not client or not client.is_connected():
                await event.reply(
                    f"❌ Account {account_name} is not connected.\n\n"
                    "Please restart the bot or re-add the account."
                )
                self.pending_actions.pop(user_id, None)
                return

            # Send message
            success = await self.messaging_manager.send_message(
                user_id, account_name, target, message
            )

            if success:
                await event.reply(f"✅ Message sent to {target}!")
            else:
                await event.reply(
                    f"❌ Failed to send message to {target}.\n\n"
                    "Possible reasons:\n"
                    "• User not found or username incorrect\n"
                    "• You haven't started a chat with this user\n"
                    "• Account is restricted or banned\n\n"
                    "Try sending a message to this user manually first."
                )
            self.pending_actions.pop(user_id, None)
        elif action == "set_autoreply_message":
            account_id = self.pending_actions[user_id].get("account_id")
            if account_id:
                from bson import ObjectId

                await mongodb.db.accounts.update_one(
                    {"_id": ObjectId(account_id), "user_id": user_id},
                    {"$set": {"auto_reply_message": message.strip()}},
                )
                await event.reply("✅ Auto-reply message set successfully!")
            else:
                await event.reply("❌ Account not found.")
            self.pending_actions.pop(user_id, None)

    async def _handle_bulk_messaging_action(self, event, user_id, action, message):
        """Handle the menu's multi-step bulk-message flow."""
        pending = self.pending_actions.get(user_id, {})

        if action in {"bulk_list_targets", "bulk_all_targets"}:
            targets = list(
                dict.fromkeys(
                    target.strip()
                    for target in message.split(",")
                    if target.strip()
                )
            )
            if not targets:
                await event.reply("❌ Enter at least one username or ID.")
                return

            if action == "bulk_list_targets":
                next_action = "bulk_list_message"
                next_pending = {
                    "action": next_action,
                    "account_id": pending.get("account_id"),
                    "targets": targets,
                }
            else:
                next_action = "bulk_all_message"
                next_pending = {"action": next_action, "targets": targets}

            self.pending_actions[user_id] = next_pending
            await event.reply("📝 Reply with the message to send:")
            return

        if action not in {
            "bulk_list_message",
            "bulk_contacts_message",
            "bulk_all_message",
        }:
            await event.reply("❌ Unknown messaging action.")
            self.pending_actions.pop(user_id, None)
            return

        message_text = message.strip()
        if not message_text:
            await event.reply(
                "❌ Message cannot be empty. Reply with the message to send:"
            )
            return

        bulk_sender = getattr(self.bot_manager, "bulk_sender", None)
        if not bulk_sender:
            await event.reply("❌ Bulk messaging is currently unavailable.")
            self.pending_actions.pop(user_id, None)
            return

        from bson import ObjectId

        account_name = None
        targets = pending.get("targets", [])
        if action in {"bulk_list_message", "bulk_contacts_message"}:
            try:
                account_id = ObjectId(pending.get("account_id"))
            except (TypeError, ValueError):
                await event.reply("❌ Invalid account selection.")
                self.pending_actions.pop(user_id, None)
                return

            account = await mongodb.db.accounts.find_one(
                {"_id": account_id, "user_id": user_id}
            )
            if not account:
                await event.reply("❌ Account not found.")
                self.pending_actions.pop(user_id, None)
                return

            account = DataEncryption.decrypt_account_data(account)
            account_name = account.get("name")
            if not account_name:
                await event.reply("❌ Account name is unavailable.")
                self.pending_actions.pop(user_id, None)
                return

            if action == "bulk_contacts_message":
                targets = await bulk_sender._get_account_contacts(
                    user_id, account_name
                )
                if not targets:
                    await event.reply("❌ No contacts found for this account.")
                    self.pending_actions.pop(user_id, None)
                    return
        else:
            accounts = await mongodb.db.accounts.find(
                {"user_id": user_id, "is_active": True}
            ).to_list(length=None)
            account_names = []
            for account in accounts:
                name = DataEncryption.decrypt_account_data(account).get("name")
                if name:
                    account_names.append(name)

        started_jobs = []
        if action == "bulk_all_message":
            for name in account_names:
                job_id = await bulk_sender._start_bulk_job(
                    user_id,
                    name,
                    targets,
                    message_text,
                    event,
                    multi_account=True,
                )
                if job_id:
                    started_jobs.append(job_id)
        else:
            job_id = await bulk_sender._start_bulk_job(
                user_id, account_name, targets, message_text, event
            )
            if job_id:
                started_jobs.append(job_id)

        if started_jobs:
            await event.reply(f"✅ Started {len(started_jobs)} bulk message job(s).")
        else:
            await event.reply("❌ No bulk message job could be started.")
        self.pending_actions.pop(user_id, None)

    async def _handle_misc_actions(self, event, user, action, message):
        """Handle miscellaneous actions"""
        user_id = event.sender_id
        if action == "setup_topic_routing":
            try:
                chat_id = int(message.strip())
                if chat_id > 0:
                    await event.reply(
                        "❌ Please provide a negative chat ID for groups/channels."
                    )
                    return
                await mongodb.db.users.update_one(
                    {"telegram_id": user_id},
                    {
                        "$set": {
                            "topic_routing_enabled": True,
                            "manager_forum_chat_id": chat_id,
                        }
                    },
                )
                await event.reply(f"✅ Topic routing enabled for forum {chat_id}")
            except ValueError:
                await event.reply(
                    "❌ Invalid chat ID. Please provide a numeric chat ID."
                )
            except (ValueError, ConnectionError) as e:
                logger.error(f"Failed to setup routing: {e}")
                await event.reply("❌ Failed to setup topic routing.")
            self.pending_actions.pop(user_id, None)

    async def _handle_otp_actions(self, event, user, action, message):
        """Handle OTP Destroyer related actions"""
        user_id = event.sender_id
        try:
            await event.delete()
        except (OSError, IOError) as e:
            logger.debug(f"Could not delete message: {e}")
            pass  # Message might already be deleted or we don't have permission
        if action == "disable_otp_destroyer":
            account_id = self.pending_actions[user_id].get("account_id")
            if account_id:
                success, msg = await self.bot_manager.protection_manager.toggle_destroyer(
                    user_id, account_id, False, message
                )
                if success:
                    await self.bot.send_message(user_id, f"🔴 {msg}")
                else:
                    await self.bot.send_message(user_id, f"❌ {msg}")
            else:
                await self.bot.send_message(user_id, "❌ Account ID not found")
        elif action == "set_otp_disable_password":
            account_id = self.pending_actions[user_id].get("account_id")
            if account_id:
                success, msg = await self.bot_manager.protection_manager.set_disable_password(
                    user_id, account_id, message
                )
                if success:
                    await self.bot.send_message(user_id, f"🔒 {msg}")
                else:
                    await self.bot.send_message(user_id, f"❌ {msg}")
            else:
                await self.bot.send_message(user_id, "❌ Account ID not found")
        elif action == "enable_temp_otp":
            account_id = self.pending_actions[user_id].get("account_id")
            if account_id:
                (
                    success,
                    msg,
                ) = await self.bot_manager.protection_manager.enable_temp_passthrough(
                    user_id, account_id, message
                )
                if success:
                    await self.bot.send_message(user_id, f"⏰ {msg}")
                else:
                    await self.bot.send_message(user_id, f"❌ {msg}")
            else:
                await self.bot.send_message(user_id, "❌ Account ID not found")
        self.pending_actions.pop(user_id, None)

    async def _handle_dm_group_actions(self, event, user, action, message):
        """Handle DM group configuration actions"""
        user_id = event.sender_id
        if action == "set_dm_group_id":
            await event.reply(
                "❌ **This method is no longer supported.**\n\n"
                "Use /enable_topics in your forum group instead."
            )
            self.pending_actions.pop(user_id, None)

    async def _handle_channel_actions(self, event, user, action, message):
        """Handle channel management actions"""
        from telethon import Button

        user_id = event.sender_id
        account_phone = self.pending_actions[user_id].get("account_phone")

        # Resolve channel_manager from multiple possible locations
        cm = None
        if hasattr(self.bot_manager, "channel_manager"):
            cm = self.bot_manager.channel_manager
        elif hasattr(self.bot_manager, "command_handlers") and hasattr(
            self.bot_manager.command_handlers, "channel_manager"
        ):
            cm = self.bot_manager.command_handlers.channel_manager

        back_buttons = [
            [Button.inline("🔙 Back to Channel Menu", f"channel:select:{account_phone}")],
            [Button.inline("🏠 Channel Hub", "menu:channels")],
        ]

        if action == "channel_join_target":
            if not cm:
                await event.reply("❌ Channel manager not available")
                self.pending_actions.pop(user_id, None)
                return
            await event.reply("⏳ Joining channel…")
            success, msg = await cm.join_channel(user_id, account_phone, message.strip())
            await event.reply(f"{'✅' if success else '❌'} {msg}", buttons=back_buttons)
            self.pending_actions.pop(user_id, None)

        elif action == "channel_leave_target":
            if not cm:
                await event.reply("❌ Channel manager not available")
                self.pending_actions.pop(user_id, None)
                return
            await event.reply("⏳ Leaving channel…")
            success, msg = await cm.leave_channel(user_id, account_phone, message.strip())
            await event.reply(f"{'✅' if success else '❌'} {msg}", buttons=back_buttons)
            self.pending_actions.pop(user_id, None)

        elif action == "channel_create_type":
            channel_type = message.strip().lower()
            if channel_type not in ["channel", "group"]:
                await event.reply(
                    "❌ Invalid type. Reply with `channel` or `group`:",
                    buttons=[[Button.inline("❌ Cancel", f"channel:select:{account_phone}")]]
                )
                return
            self.pending_actions[user_id] = {
                "action": "channel_create_title",
                "account_phone": account_phone,
                "type": channel_type,
            }
            await event.reply(
                f"🆕 **Create {channel_type.title()}**\n\nStep 2: Reply with the title:",
                buttons=[[Button.inline("❌ Cancel", f"channel:select:{account_phone}")]]
            )

        elif action == "channel_create_title":
            channel_type = self.pending_actions[user_id].get("type", "channel")
            title = message.strip()
            if not title:
                await event.reply("❌ Title cannot be empty. Reply with a title:")
                return
            self.pending_actions[user_id] = {
                "action": "channel_create_about",
                "account_phone": account_phone,
                "type": channel_type,
                "title": title,
            }
            await event.reply(
                f"🆕 **Create {channel_type.title()}: {title}**\n\nStep 3: Reply with a description (or `skip`):",
                buttons=[[Button.inline("❌ Cancel", f"channel:select:{account_phone}")]]
            )

        elif action == "channel_create_about":
            channel_type = self.pending_actions[user_id].get("type", "channel")
            title = self.pending_actions[user_id].get("title", "")
            about = "" if message.strip().lower() == "skip" else message.strip()
            self.pending_actions[user_id] = {
                "action": "channel_create_privacy",
                "account_phone": account_phone,
                "type": channel_type,
                "title": title,
                "about": about,
            }
            await event.reply(
                f"🔒 **Create {channel_type.title()}: {title}**\n\nStep 4: Reply with privacy:\n• `public` — anyone can find and join\n• `private` — invite-only",
                buttons=[[Button.inline("❌ Cancel", f"channel:select:{account_phone}")]]
            )

        elif action == "channel_create_privacy":
            channel_type = self.pending_actions[user_id].get("type", "channel")
            title = self.pending_actions[user_id].get("title", "")
            about = self.pending_actions[user_id].get("about", "")
            privacy = message.strip().lower()
            if privacy not in ["public", "private"]:
                await event.reply(
                    "❌ Reply with `public` or `private`:",
                    buttons=[[Button.inline("❌ Cancel", f"channel:select:{account_phone}")]]
                )
                return
            if not cm:
                await event.reply("❌ Channel manager not available")
                self.pending_actions.pop(user_id, None)
                return
            await event.reply("⏳ Creating…")
            success, msg = await cm.create_channel(user_id, account_phone, channel_type, title, about, privacy)
            await event.reply(f"{'✅' if success else '❌'} {msg}", buttons=back_buttons)
            self.pending_actions.pop(user_id, None)

        elif action == "channel_delete_target":
            if not cm:
                await event.reply("❌ Channel manager not available")
                self.pending_actions.pop(user_id, None)
                return
            await event.reply("⏳ Deleting channel…")
            success, msg = await cm.delete_channel(user_id, account_phone, message.strip())
            await event.reply(f"{'✅' if success else '❌'} {msg}", buttons=back_buttons)
            self.pending_actions.pop(user_id, None)

    async def _handle_session_string_import(self, event, user, action, message):
        """Handle string session import"""
        user_id = event.sender_id
        session_string = message.strip()

        # Handle both session login and import actions
        if (
            hasattr(self.bot_manager, "session_login_handler")
            and action == "session_string_login"
        ):
            success, msg = (
                await self.bot_manager.session_login_handler.process_session_string(
                    user_id, session_string
                )
            )
            await event.reply(msg)
        elif (
            hasattr(self.bot_manager, "session_import_handler")
            and action == "import_string_session"
        ):
            success, msg = (
                await self.bot_manager.session_import_handler.process_string_session(
                    user_id, session_string
                )
            )
            await event.reply(msg)
        else:
            await event.reply("❌ Session import not available")
        self.pending_actions.pop(user_id, None)

    async def _handle_session_phone_login(self, event, user, action, message):
        """Handle phone login process"""
        user_id = event.sender_id
        if hasattr(self.bot_manager, "session_login_handler"):
            # Check if this is a verification code or 2FA password
            if user_id in self.bot_manager.session_login_handler.pending_auth:
                auth_data = self.bot_manager.session_login_handler.pending_auth[user_id]
                if auth_data.get("step") == "2fa":
                    success, msg = (
                        await self.bot_manager.session_login_handler.process_2fa_password(
                            user_id, message.strip()
                        )
                    )
                else:
                    success, msg = (
                        await self.bot_manager.session_login_handler.process_verification_code(
                            user_id, message.strip()
                        )
                    )
            else:
                # This is a phone number
                success, msg = (
                    await self.bot_manager.session_login_handler.process_phone_login(
                        user_id, message.strip()
                    )
                )
            await event.reply(msg)
        else:
            await event.reply("❌ Session login not available")

        # Only clear pending actions if authentication is complete
        if user_id not in getattr(
            self.bot_manager.session_login_handler, "pending_auth", {}
        ):
            self.pending_actions.pop(user_id, None)

    async def _handle_session_validation(self, event, user, action, message):
        """Handle session string validation"""
        user_id = event.sender_id
        session_string = message.strip()

        try:
            from ..core.config import API_HASH, API_ID
            from ..utils.session_utils import validate_string_session

            # Validate the session string
            is_valid, result = await validate_string_session(
                session_string, API_ID, API_HASH
            )

            if is_valid:
                # Extract session info
                user_info = result
                name = user_info.get("name", "Unknown")
                phone = user_info.get("phone", "Unknown")
                user_id_info = user_info.get("id", "Unknown")

                # Try to determine DC from session string
                dc_info = "Unknown"
                try:
                    # Basic DC detection from session string format
                    if len(session_string) > 50:
                        # This is a rough estimation - actual DC detection would require
                        # parsing
                        dc_info = "DC1-DC5 (Valid session)"
                except BaseException:
                    dc_info = "Unknown"

                response = (
                    f"✅ **Session Valid**\n\n"
                    f"**Account Info:**\n"
                    f"• Name: {name}\n"
                    f"• Phone: {phone}\n"
                    f"• User ID: {user_id_info}\n"
                    f"• DC: {dc_info}\n\n"
                    f"**Session Status:** Active and authorized\n"
                    f"**Format:** Valid Telethon StringSession"
                )
            else:
                response = f"❌ **Invalid Session**\n\nError: {result}"

        except (ValueError, ConnectionError, ImportError) as e:
            logger.error(f"Session validation error: {e}")
            response = f"❌ **Validation Failed**\n\nError: {str(e)}"

        await event.reply(response)
        self.pending_actions.pop(user_id, None)

    async def _handle_cleanup_selection(self, event, user, action, message):
        """Handle cleanup selection input"""
        user_id = event.sender_id
        logger.info(
            f"Cleanup selection handler called for user {user_id}, message: {message}"
        )
        logger.info(f"Pending actions: {self.pending_actions.get(user_id)}")
        account_id = self.pending_actions[user_id].get("account_id")

        if not account_id:
            await event.reply("❌ Account ID not found")
            self.pending_actions.pop(user_id, None)
            return

        try:
            parsed_types, _ = parse_cleanup_types(message)
        except ValueError as e:
            await event.reply(f"❌ {e}")
            return
        selected_types = (
            "all"
            if "all" in [item.strip().lower() for item in message.split(",")]
            else ",".join(parsed_types)
        )

        logger.info(
            f"Validated cleanup types: {selected_types} for account {account_id}"
        )

        # Clear pending action before executing cleanup
        self.pending_actions.pop(user_id, None)

        # Delegate to cleanup operations module
        try:
            if hasattr(self.bot_manager, "menu_system") and hasattr(
                self.bot_manager.menu_system, "cleanup_operations"
            ):
                logger.info("Executing cleanup via menu_system.cleanup_operations")

                # Send a status message that execute_cleanup can edit
                status_msg = await event.reply(
                    f"⏳ **Starting cleanup...**\n\nSelected: `{selected_types}`\n\nPlease wait — this may take a few minutes."
                )

                class MsgEvent:
                    """Wraps a sent message so execute_cleanup can call event.answer()"""
                    def __init__(self, msg):
                        self.message_id = msg.id
                    async def answer(self, text):
                        try:
                            await status_msg.edit(text)
                        except Exception:
                            pass

                await self.bot_manager.menu_system.cleanup_operations.execute_cleanup(
                    MsgEvent(status_msg), user_id, account_id, selected_types
                )
                logger.info("Cleanup execution completed")
            else:
                logger.error("Cleanup service not available")
                await event.reply("❌ Cleanup service not available")
        except Exception as e:
            logger.error(f"Error executing cleanup: {e}", exc_info=True)
            await event.reply(f"❌ Error executing cleanup: {str(e)}")

    async def _handle_bulk_cleanup_selection(self, event, user, action, message):
        """Handle bulk cleanup selection input"""
        user_id = event.sender_id
        try:
            selected_types, _ = parse_cleanup_types(message)
        except ValueError as e:
            await event.reply(f"❌ {e}")
            return
        selected_types = ",".join(selected_types)

        self.pending_actions.pop(user_id, None)

        try:
            if hasattr(self.bot_manager, "menu_system") and hasattr(
                self.bot_manager.menu_system, "cleanup_operations"
            ):
                await self.bot_manager.menu_system.cleanup_operations.execute_bulk_cleanup(
                    user_id, selected_types
                )
            else:
                await event.reply("❌ Cleanup service not available")
        except Exception as e:
            logger.error(f"Error executing bulk cleanup: {e}")
            await event.reply(f"❌ Error: {str(e)}")

    async def _fetch_and_store_account_name(self, user_id: int, phone: str):
        """Fetch real account name from Telegram and store in database"""
        try:
            if user_id in self.user_clients and phone in self.user_clients[user_id]:
                client = self.user_clients[user_id][phone]
                if client and client.is_connected():
                    me = await retry_async(client.get_me)
                    # Format display name
                    first_name = getattr(me, "first_name", None) or ""
                    last_name = getattr(me, "last_name", None) or ""
                    username = getattr(me, "username", None)
                    telegram_id = getattr(me, "id", None)
                    display_name = " ".join(
                        part for part in (first_name, last_name) if part
                    )
                    if not display_name:
                        display_name = f"@{username}" if username else phone
                    await mongodb.db.accounts.update_one(
                        {"user_id": user_id, "phone": phone},
                        {
                            "$set": {
                                "first_name": first_name,
                                "last_name": last_name,
                                "username": username,
                                "telegram_id": telegram_id,
                                "display_name": display_name,
                                "name": display_name,
                            }
                        },
                    )
                    logger.info(
                        f"Updated account info for {phone}: {display_name} (ID: {telegram_id})"
                    )
        except (ValueError, ConnectionError, AttributeError) as e:
            logger.error(f"Failed to fetch account name for {phone}: {e}")

    async def _handle_session_creation_2fa(self, event, user, action, message):
        """Handle 2FA password for session creation"""
        user_id = event.sender_id
        password = message.strip()

        try:
            # Delete the password message for security (edit-first fallback)
            try:
                try:
                    await event.edit("")
                except Exception:
                    try:
                        await event.delete()
                    except Exception:
                        pass
            except BaseException:
                pass

            # Get pending auth data
            if not hasattr(self.bot_manager, "session_login_handler"):
                await self.bot.send_message(
                    user_id, "❌ Session login handler not available"
                )
                self.pending_actions.pop(user_id, None)
                return

            session_handler = self.bot_manager.session_login_handler
            if user_id not in session_handler.pending_auth:
                await self.bot.send_message(
                    user_id, "❌ Session creation expired. Please try again."
                )
                self.pending_actions.pop(user_id, None)
                return

            auth_data = session_handler.pending_auth[user_id]
            client = auth_data.get("client")
            phone = auth_data.get("phone")
            destroyer_was_enabled = auth_data.get("destroyer_was_enabled", False)
            account = auth_data.get("account")

            if not client or not phone:
                await self.bot.send_message(
                    user_id, "❌ Invalid session state. Please try again."
                )
                self.pending_actions.pop(user_id, None)
                session_handler.pending_auth.pop(user_id, None)
                return

            # Try to sign in with 2FA password
            status_msg = await self.bot.send_message(
                user_id, "🔐 Authenticating with 2FA password..."
            )

            try:
                from telethon.sessions import StringSession

                await client.sign_in(password=password)

                # Store the password for future use
                from ..core.database_manager import db_manager

                if account:
                    await db_manager.store_2fa_password(
                        user_id, str(account["_id"]), password
                    )

                # Get session string
                session_string = StringSession.save(client.session)
                await client.disconnect()

                # Re-enable OTP destroyer
                if destroyer_was_enabled and account:
                    await mongodb.db.accounts.update_one(
                        {"_id": account["_id"]},
                        {"$set": {"otp_destroyer_enabled": True}},
                    )

                # Send success message
                await status_msg.edit(
                    f"✅ **Session Created Successfully!**\n\n"
                    f"📱 Phone: {phone}\n"
                    f"📝 Session String:\n\n"
                    f"`{session_string}`\n\n"
                    f"💾 Copy and save this session string securely!\n\n"
                    f"🔐 2FA password stored for future use\n"
                    f"🛡️ OTP Destroyer re-enabled"
                )

            except Exception as e:
                await client.disconnect()
                if destroyer_was_enabled and account:
                    await mongodb.db.accounts.update_one(
                        {"_id": account["_id"]},
                        {"$set": {"otp_destroyer_enabled": True}},
                    )

                error_msg = str(e)
                if (
                    "PASSWORD_HASH_INVALID" in error_msg
                    or "password" in error_msg.lower()
                ):
                    await status_msg.edit(
                        "❌ **Incorrect 2FA Password**\n\n"
                        "The password you entered is incorrect.\n\n"
                        "Please try again by sending your correct 2FA password:"
                    )
                    # Keep the pending action so user can try again
                    return
                else:
                    await status_msg.edit(f"❌ 2FA authentication failed: {error_msg}")

            # Clean up
            self.pending_actions.pop(user_id, None)
            session_handler.pending_auth.pop(user_id, None)

        except Exception as e:
            logger.error(f"Session creation 2FA error: {e}")
            await self.bot.send_message(
                user_id, f"❌ Error processing 2FA password: {str(e)}"
            )
            self.pending_actions.pop(user_id, None)
            if hasattr(self.bot_manager, "session_login_handler"):
                self.bot_manager.session_login_handler.pending_auth.pop(user_id, None)

    async def _handle_add_proxy(self, event, user, action, message):
        """Handle proxy input from user"""
        user_id = event.sender_id

        if hasattr(self.bot_manager, "menu_system") and hasattr(
            self.bot_manager.menu_system, "proxy_handler"
        ):
            await self.bot_manager.menu_system.proxy_handler.process_proxy_input(
                event, user_id, message.strip()
            )
        else:
            await event.reply("❌ Proxy management not available")
            self.pending_actions.pop(user_id, None)

    async def _is_admin_group_message(self, user_id, chat_id):
        """Check if message is from admin group"""
        try:
            user = await mongodb.db.users.find_one({"telegram_id": user_id})
            return user and user.get("dm_reply_group_id") == chat_id
        except Exception:
            return False

    async def _handle_transfer_ownership(self, event, user_id, message):
        """Handle transfer ownership input"""
        if not hasattr(self.bot_manager, "transfer_ownership_handler"):
            return False

        handler = self.bot_manager.transfer_ownership_handler
        logger.info(
            f"[TRANSFER CHECK] User {user_id} - pending_transfers: {
                user_id in handler.pending_transfers}, pending_coowner: {
                user_id in handler.pending_coowner}"
        )

        try:
            if user_id in handler.pending_transfers:
                logger.info(
                    "[TRANSFER] Processing input for user %s", user_id
                )
                await handler.process_user_input(event, user_id, message)
                logger.info(f"[TRANSFER] process_user_input completed for user {user_id}")
                return True
            elif user_id in handler.pending_coowner:
                logger.info("[COOWNER] Processing input for user %s", user_id)
                await handler.process_user_input(event, user_id, message)
                logger.info(f"[COOWNER] process_user_input completed for user {user_id}")
                return True
        except Exception as transfer_error:
            logger.error(
                f"[TRANSFER ERROR] Failed to process transfer input for user {user_id}: {transfer_error}",
                exc_info=True,
            )
            await event.reply(
                f"❌ Transfer processing error: {str(transfer_error)}\n\nPlease try /transfer again."
            )
            handler.pending_transfers.pop(user_id, None)
            handler.pending_coowner.pop(user_id, None)
            return True
        return False

    async def _handle_fresh_session_input(self, event, user_id, message):
        """Handle fresh session OTP or 2FA input"""
        if not hasattr(self.bot_manager, "pending_fresh_sessions") or user_id not in self.bot_manager.pending_fresh_sessions:
            return False

        session_data = self.bot_manager.pending_fresh_sessions.get(user_id, {})
        logger.info(f"Fresh session data for {user_id}: waiting_for_2fa={session_data.get('waiting_for_2fa')}")

        if session_data.get("waiting_for_2fa"):
            return await self._process_fresh_session_2fa(event, user_id, message)
        else:
            return await self._process_fresh_session_otp(event, user_id, message)

    async def _process_fresh_session_2fa(self, event, user_id, message):
        """Process 2FA password for fresh session"""
        logger.info(f"Processing 2FA password for user {user_id}")
        try:
            try:
                await event.edit("")
            except Exception:
                try:
                    await event.delete()
                except Exception:
                    pass
        except Exception:
            pass

        ack_msg = None
        try:
            ack_msg = await self.bot.send_message(user_id, "🔐 Processing your 2FA password now...")
        except Exception:
            pass

        success = False
        try:
            success = await self.bot_manager.session_export_handler.process_fresh_session_2fa(
                user_id, message.strip()
            )
        except Exception as e:
            logger.error(f"Error while processing 2FA for user {user_id}: {e}")
            try:
                await self.bot.send_message(user_id, f"❌ Error processing 2FA: {e}")
            except Exception:
                pass

        try:
            if ack_msg:
                try:
                    await ack_msg.edit("")
                except Exception:
                    try:
                        await ack_msg.delete()
                    except Exception:
                        pass
        except Exception:
            pass

        if success:
            try:
                self.pending_actions.pop(user_id, None)
            except Exception:
                pass
        return True

    async def _process_fresh_session_otp(self, event, user_id, message):
        """Process OTP code for fresh session"""
        import re
        otp_code = message.strip().lstrip("/")
        if re.match(r"^\d{5,7}$", otp_code):
            logger.info("Processing a manual OTP for user %s", user_id)
            success = await self.bot_manager.session_export_handler.process_fresh_session_otp(
                user_id, otp_code
            )
            if success:
                self.pending_actions.pop(user_id, None)
                logger.info(f"OTP processed successfully for user {user_id}")
            else:
                logger.error(f"OTP processing failed for user {user_id}")
            return True
        return False

    async def _handle_command_cleanup(self, user_id, message):
        """Handle command cleanup for cancel commands"""
        if message.startswith("/"):
            if message in ["/start", "/cancel", "/help"]:
                self.pending_actions.pop(user_id, None)
                if hasattr(self.bot_manager, "transfer_ownership_handler"):
                    self.bot_manager.transfer_ownership_handler.pending_transfers.pop(user_id, None)
                    self.bot_manager.transfer_ownership_handler.pending_coowner.pop(user_id, None)
            if user_id not in self.pending_actions:
                return True
        return False

    async def _handle_session_login_otp(self, event, user_id, message):
        """Handle OTP for session login"""
        if not hasattr(self.bot_manager, "session_login_handler") or not hasattr(
            self.bot_manager.session_login_handler, "pending_auth"
        ):
            return False

        if user_id not in self.bot_manager.session_login_handler.pending_auth:
            return False

        auth_data = self.bot_manager.session_login_handler.pending_auth[user_id]
        if auth_data.get("step") == "2fa":
            return False

        import re
        otp_code = message.strip().lstrip("/")
        if re.match(r"^\d{5,7}$", otp_code):
            logger.info("Auto-processing an OTP for session login")
            success, msg = await self.bot_manager.session_login_handler.process_verification_code(
                user_id, otp_code
            )
            await event.reply(msg)
            if user_id not in self.bot_manager.session_login_handler.pending_auth:
                self.pending_actions.pop(user_id, None)
            return True
        return False

    async def _validate_pending_action(self, event, user_id):
        """Validate that user has pending action"""
        if user_id not in self.pending_actions:
            # Only warn for non-menu messages — menu button texts are handled
            # by the menu system and don't need a pending action
            logger.debug(f"User {user_id} sent message with no pending action (likely a menu button)")
            return False
        return True

    async def _route_pending_action(self, event, user_id, message):
        """Route to appropriate action handler"""
        action = self.pending_actions[user_id]["action"]
        logger.info(f"Processing user action for {user_id}: {action}")
        
        user = await mongodb.get_user(user_id)
        if not user:
            await event.reply("Please start the bot first with /start")
            self.pending_actions.pop(user_id, None)
            return

        action_map = {
            "auth": ["add_account", "verify_otp", "verify_2fa", "2fa_password", "phone_login"],
            "2fa_mgmt": ["change_2fa", "remove_2fa", "set_2fa", "change_2fa_current", "remove_2fa_password", "set_2fa_password", "change_2fa_new"],
            "session": ["session_string_login", "import_string_session", "session_phone_login", "validate_session_string", "session_creation_2fa_password"],
            "cleanup": ["cleanup_selection", "bulk_cleanup_selection"],
        }
        if action in action_map["auth"]:
            await self._handle_auth_actions(event, user, action, message)
        elif action in action_map["2fa_mgmt"]:
            await self._route_2fa_management(event, user, action, message, user_id)
        elif action in action_map["session"]:
            await self._route_session_actions(event, user, action, message)
        elif action in action_map["cleanup"]:
            await self._route_cleanup_actions(event, user, action, message)
        elif action.startswith("2fa_") and action != "verify_2fa":
            await self._handle_2fa_actions(event, user, action, message)
        elif action == "update_2fa_password":
            await self._handle_2fa_update(event, user_id, message)
        elif action.startswith("profile_") or action in ["change_profile_name", "change_name", "change_username", "change_bio", "change_photo", "change_profile_photo"]:
            await self._handle_profile_actions(event, user, action, message)
        elif action.startswith(
            ("message_", "set_autoreply", "compose_message", "bulk_", "schedule_")
        ):
            if action.startswith("schedule_"):
                scheduled_messaging = getattr(
                    self.bot_manager, "scheduled_messaging", None
                )
                if scheduled_messaging:
                    await scheduled_messaging.handle_pending_action(
                        event, user_id, action, message
                    )
                else:
                    await event.reply("❌ Scheduled messaging is unavailable.")
                    self.pending_actions.pop(user_id, None)
            else:
                await self._handle_messaging_actions(event, user, action, message)
        elif action.startswith("template_"):
            await self._handle_template_action(event, user_id, message)
        elif action.startswith(("otp_", "disable_otp", "set_otp", "enable_temp")):
            await self._handle_otp_actions(event, user, action, message)
        elif action.startswith("channel_"):
            await self._handle_channel_actions(event, user, action, message)
        elif action == "set_dm_group_id":
            await self._handle_dm_group_actions(event, user, action, message)
        elif action == "add_proxy":
            await self._handle_add_proxy(event, user, action, message)
        elif action == "vault_2fa_password":
            await self._handle_vault_2fa_password(event, user_id, message)
        elif action == "import_webshare_proxies":
            if message.strip().lower() in {"/cancel", "cancel"}:
                self.pending_actions.pop(user_id, None)
                await event.reply("❌ Webshare import cancelled.")
                return
            proxy_handler = getattr(
                getattr(self.bot_manager, "menu_system", None), "proxy_handler", None
            )
            if proxy_handler:
                try:
                    await event.delete()
                except Exception as e:
                    logger.warning(
                        "Could not remove Webshare API key message for user %s: %s",
                        user_id,
                        type(e).__name__,
                    )
                    self.pending_actions.pop(user_id, None)
                    await event.reply(
                        "❌ I could not remove that API-key message, so it was not submitted. "
                        "Delete the message and revoke the key if it remains visible."
                    )
                    return
                await proxy_handler.process_webshare_api_key(
                    event, user_id, message.strip()
                )
            else:
                self.pending_actions.pop(user_id, None)
                await event.reply("❌ Proxy management not available.")
        else:
            await self._handle_fallback_actions(event, user, action, message, user_id)

    async def _handle_vault_2fa_password(self, event, user_id: int, password: str) -> None:
        """User supplied their 2FA password for vault session creation."""
        pending = self.pending_actions.get(user_id, {})
        account_id = pending.get("account_id", "")
        phone = pending.get("phone", "")
        name = pending.get("name", phone)

        # Delete the password message immediately for security
        try:
            await event.delete()
        except Exception:
            pass

        self.pending_actions.pop(user_id, None)

        # Store the password via twofa_helper
        from ..utils.twofa_helper import twofa_helper
        stored = await twofa_helper.store_password(user_id, phone, password)
        if not stored:
            # twofa_helper.store_password looks up by phone; fall back to direct update
            from bson import ObjectId
            from ..core.mongo_database import mongodb
            try:
                encrypted = twofa_helper._encrypt_password(password) if hasattr(twofa_helper, "_encrypt_password") else None
                if not encrypted:
                    from ..utils.crypto_utils import DataEncryption
                    encrypted = DataEncryption.encrypt_field(password)
                await mongodb.db.accounts.update_one(
                    {"_id": ObjectId(account_id), "user_id": user_id},
                    {"$set": {"twofa_password": encrypted}},
                )
                stored = True
            except Exception as e:
                logger.warning("Could not store 2FA password directly: %s", e)

        if stored:
            await self.bot.send_message(
                user_id,
                f"✅ **2FA password stored for {name}**\n\n"
                f"⏳ Creating vault backup session now..."
            )
            # Retry vault creation — pass the password directly so the vault
            # doesn't need to re-fetch it from DB (avoids lookup failures on
            # accounts where the phone format may not match).
            asyncio.create_task(
                self._create_vault_session(
                    user_id, account_id, phone, name,
                    twofa_password=password,
                )
            )
        else:
            await self.bot.send_message(
                user_id,
                f"❌ Could not store 2FA password for {name}.\n"
                f"Please save it manually via Account Settings → 2FA Settings."
            )

    async def _route_2fa_management(self, event, user, action, message, user_id):
        """Route 2FA management actions"""
        if hasattr(self.bot_manager, "twofa_commands"):
            handled = await self.bot_manager.twofa_commands.handle_text_message(event, user_id, message)
            if handled:
                return
        await self._handle_2fa_management_actions(event, user, action, message)

    async def _handle_2fa_update(self, event, user_id, message):
        """Handle 2FA password update"""
        if hasattr(self.bot_manager, "twofa_manager"):
            success = await self.bot_manager.twofa_manager.process_2fa_update(event, user_id, message)
            if success:
                try:
                    try:
                        await event.edit("")
                    except Exception:
                        try:
                            await event.delete()
                        except (OSError, IOError):
                            pass
                except (OSError, IOError):
                    pass
        else:
            await event.reply("❌ 2FA management not available")
        self.pending_actions.pop(user_id, None)

    async def _handle_template_action(self, event, user_id, message):
        """Handle template actions"""
        if hasattr(self.bot_manager, "template_handler"):
            await self.bot_manager.template_handler.process_text_input(
                event, self.pending_actions[user_id], message
            )
        else:
            await event.reply("Template system not available")
            self.pending_actions.pop(user_id, None)

    async def _handle_fallback_actions(self, event, user, action, message, user_id):
        """Handle fallback actions for unmatched cases"""
        if action.startswith("create_template"):
            await event.reply("Please use /templates command for the new advanced template system")
            self.pending_actions.pop(user_id, None)
        else:
            await self._handle_misc_actions(event, user, action, message)

    async def _route_session_actions(self, event, user, action, message):
        """Route session-related actions"""
        if action in ["session_string_login", "import_string_session"]:
            await self._handle_session_string_import(event, user, action, message)
        elif action == "session_phone_login":
            await self._handle_session_phone_login(event, user, action, message)
        elif action == "validate_session_string":
            await self._handle_session_validation(event, user, action, message)
        elif action == "session_creation_2fa_password":
            await self._handle_session_creation_2fa(event, user, action, message)

    async def _route_cleanup_actions(self, event, user, action, message):
        """Route cleanup-related actions"""
        if action == "cleanup_selection":
            await self._handle_cleanup_selection(event, user, action, message)
        elif action == "bulk_cleanup_selection":
            await self._handle_bulk_cleanup_selection(event, user, action, message)

    async def _process_session_file_login(self, event, user_id):
        """Process session file login"""
        try:
            filename = self._extract_filename(event)
            if not filename or not filename.endswith(".session"):
                await event.reply("❌ Please send a .session file")
                self.pending_actions.pop(user_id, None)
                return

            file_path = await self._download_session_file(event)
            if not file_path:
                await event.reply("❌ Invalid file path")
                self.pending_actions.pop(user_id, None)
                return

            if hasattr(self.bot_manager, "session_login_handler"):
                success, msg = await self.bot_manager.session_login_handler.process_session_file(user_id, file_path)
                await event.reply(msg)
            else:
                await event.reply("❌ Session login not available")
        except Exception as e:
            logger.error(f"Session file import error: {e}")
            await event.reply(f"❌ Error processing session file: {str(e)}")
        self.pending_actions.pop(user_id, None)

    async def _process_bulk_import(self, event, user_id):
        """Process bulk ZIP session import (session_bulk_import action)"""
        await self._process_zip_sessions(event, user_id)
    
    async def _process_zip_sessions(self, event, user_id):
        """Process bulk ZIP session import"""
        try:
            filename = self._extract_filename(event)
            if not filename or not filename.endswith(".zip"):
                await event.reply("❌ Please send a .zip file containing session files")
                self.pending_actions.pop(user_id, None)
                return

            import tempfile
            with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
                zip_path = tmp.name

            status_msg = await event.reply("⏳ **Downloading ZIP file...**")
            zip_path = await event.download_media(file=zip_path)

            if not zip_path or not os.path.exists(zip_path):
                await event.reply("❌ Failed to download ZIP file")
                self.pending_actions.pop(user_id, None)
                return

            # Callback for progress updates
            async def progress_callback(text):
                try:
                    await status_msg.edit(text)
                except Exception:
                    pass

            # Process ZIP via SessionImportHandler
            if hasattr(self.bot_manager, "session_import_handler"):
                success, result = await self.bot_manager.session_import_handler.process_zip_sessions(
                    user_id, zip_path, status_callback=progress_callback
                )
                await event.reply(result)
            else:
                await event.reply("❌ Session import handler not available")

            self.pending_actions.pop(user_id, None)

        except Exception as e:
            logger.error(f"ZIP import error: {e}")
            await event.reply(f"❌ ZIP import failed: {str(e)}")
            self.pending_actions.pop(user_id, None)

    async def _process_tdata_import(self, event, user_id):
        """Process TData import from ZIP file"""
        try:
            filename = self._extract_filename(event)
            if not filename or not filename.endswith(".zip"):
                await event.reply("❌ Please send a .zip file containing TData folder")
                self.pending_actions.pop(user_id, None)
                return

            import tempfile
            with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
                zip_path = tmp.name

            status_msg = await event.reply("⏳ **Downloading TData ZIP...**")
            zip_path = await event.download_media(file=zip_path)

            if not zip_path or not os.path.exists(zip_path):
                await event.reply("❌ Failed to download ZIP file")
                self.pending_actions.pop(user_id, None)
                return

            # Callback for progress updates
            async def progress_callback(text):
                try:
                    await status_msg.edit(text)
                except Exception:
                    pass

            # Process TData via SessionImportHandler
            if hasattr(self.bot_manager, "session_import_handler"):
                success, result = await self.bot_manager.session_import_handler.process_tdata_import(
                    user_id, zip_path, status_callback=progress_callback
                )
                await event.reply(result)
            else:
                await event.reply("❌ Session import handler not available")

            self.pending_actions.pop(user_id, None)

        except Exception as e:
            logger.error(f"TData import error: {e}")
            await event.reply(f"❌ Error processing TData ZIP: {str(e)}")
        finally:
            self.pending_actions.pop(user_id, None)

    async def _process_import_session_file(self, event, user_id):
        """Process import session file or ZIP"""
        try:
            filename = self._extract_filename(event)
            if not filename or not (filename.endswith(".session") or filename.endswith(".zip")):
                await event.reply("❌ Please send a .session or .zip file")
                self.pending_actions.pop(user_id, None)
                return

            if filename.endswith(".zip"):
                await self._process_zip_import(event, user_id, filename)
            else:
                await self._process_single_session_import(event, user_id)
        except Exception as e:
            logger.error(f"Session file/ZIP import error: {e}")
            await event.reply(f"❌ Error processing file: {str(e)}")
        self.pending_actions.pop(user_id, None)

    async def _process_import_zip(self, event, user_id):
        """Process ZIP import"""
        try:
            filename = self._extract_filename(event)
            if not filename or not filename.endswith(".zip"):
                await event.reply("❌ Please send a .zip file")
                self.pending_actions.pop(user_id, None)
                return

            await self._process_zip_import(event, user_id, filename)
        except Exception as e:
            logger.error(f"ZIP import error: {e}")
            await event.reply(f"❌ Error processing ZIP file: {str(e)}")
        self.pending_actions.pop(user_id, None)

    def _extract_filename(self, event):
        """Extract filename from document"""
        if not event.document or not event.document.attributes:
            return None
        for attr in event.document.attributes:
            if hasattr(attr, "file_name"):
                return attr.file_name
        return None

    async def _download_session_file(self, event):
        """Download session file"""
        import os
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=".session") as tmp:
            file_path = tmp.name
        file_path = await event.download_media(file=file_path)
        return file_path if file_path and os.path.exists(file_path) else None

    async def _process_zip_import(self, event, user_id, filename):
        """Process ZIP file import"""
        import os
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
            zip_path = tmp.name

        await event.reply("⏳ Downloading ZIP file...")
        zip_path = await event.download_media(file=zip_path)

        if zip_path and os.path.exists(zip_path):
            if hasattr(self.bot_manager, "session_import_handler"):
                await event.reply("📦 Processing sessions...")
                success, msg = await self.bot_manager.session_import_handler.process_zip_sessions(user_id, zip_path)
                await event.reply(msg)
            else:
                await event.reply("❌ Session import not available")
        else:
            await event.reply("❌ Invalid file path")

    async def _process_single_session_import(self, event, user_id):
        """Process single session file import"""
        file_path = await self._download_session_file(event)
        if file_path:
            if hasattr(self.bot_manager, "session_import_handler"):
                success, msg = await self.bot_manager.session_import_handler.process_session_file(user_id, file_path)
                await event.reply(msg)
            else:
                await event.reply("❌ Session import not available")
        else:
            await event.reply("❌ Invalid file path")

    async def _handle_otp_fetch(self, event):
        """Handle OTP auto-fetch from Telegram official accounts"""
        try:
            message = event.raw_text.strip()
            otp_code = self._extract_otp_code(message)
            
            if otp_code:
                logger.info("Detected a Telegram OTP for a pending session")
                await self._process_pending_fresh_sessions(otp_code)
        except Exception as e:
            logger.error(f"OTP fetch error: {e}")

    def _extract_otp_code(self, message):
        """Extract OTP code from message"""
        otp_match = re.search(r"Login code: /?(\d{5,7})", message)
        if otp_match:
            return otp_match.group(1)
        otp_match = re.search(r"/?\b(\d{5,7})\b", message)
        return otp_match.group(1) if otp_match else None

    async def _process_pending_fresh_sessions(self, otp_code):
        """Process OTP for all pending fresh sessions"""
        if not hasattr(self.bot_manager, "pending_fresh_sessions"):
            return
        
        for user_id, session_data in list(self.bot_manager.pending_fresh_sessions.items()):
            try:
                success = await self.bot_manager.session_export_handler.process_fresh_session_otp(user_id, otp_code)
                if success:
                    self.pending_actions.pop(user_id, None)
                    await self.bot.send_message(user_id, f"✅ OTP {otp_code} auto-detected and processed!")
                    break
            except Exception as e:
                logger.debug(f"Failed to process OTP for user {user_id}: {e}")

    async def _handle_reply_with_error_handling(self, event):
        """Handle user reply with error handling"""
        try:
            await self._handle_user_reply(event)
        except PhoneNumberInvalidError as e:
            self.pending_actions.pop(event.sender_id, None)
            from ..utils.error_handler import ErrorHandler

            logger.info(
                "Telegram rejected the phone number for user %s", event.sender_id
            )
            await event.reply(ErrorHandler.get_user_friendly_error(e))
        except Exception as e:
            logger.exception(
                "Unhandled exception in reply_handler for user %s",
                getattr(event, "sender_id", None),
            )
            await self._log_and_notify_error(event, e)

    async def _log_and_notify_error(self, event, error):
        """Log error and notify user"""
        error_detail = (
            f"{type(error).__name__}: {error}\n"
            f"{traceback.format_exc()[-2400:]}"
        )
        try:
            from ..utils.logger import BotLogger
            await BotLogger.log_error(
                "Message Handler Error",
                error_detail,
                user_id=getattr(event, "sender_id", None),
                context="reply_handler",
            )
        except Exception:
            pass
        try:
            await event.reply("❌ An error occurred. Please try again or contact support.")
        except Exception:
            pass

    async def _check_account_for_otp(self, user_id, account_id):
        """Check specific account for OTP messages"""
        try:
            if await self._check_recent_messages(user_id, account_id):
                return True
            if await self._check_unread_messages(user_id, account_id):
                return True
            return False
        except Exception as account_err:
            logger.debug(f"Could not check messages from {account_id}: {account_err}")
            return False

    async def _check_recent_messages(self, user_id, account_id):
        """Check recent messages for OTP"""
        from datetime import datetime, timedelta
        async for message in self.bot.iter_messages(account_id, limit=20, offset_date=datetime.now() - timedelta(minutes=10)):
            if message.text:
                otp_code = self._extract_otp_code(message.text)
                if otp_code:
                    logger.info("Found a recent OTP from %s", account_id)
                    success = await self.bot_manager.session_export_handler.process_fresh_session_otp(user_id, otp_code)
                    if success:
                        return True
        return False

    async def _check_unread_messages(self, user_id, account_id):
        """Check unread messages for OTP"""
        try:
            dialogs = await self.bot.get_dialogs(limit=None)
            for dialog in dialogs:
                if dialog.entity.id == account_id and dialog.unread_count > 0:
                    async for message in self.bot.iter_messages(account_id, limit=dialog.unread_count):
                        if message.text:
                            otp_code = self._extract_otp_code(message.text)
                            if otp_code:
                                logger.info("Found an unread OTP from %s", account_id)
                                success = await self.bot_manager.session_export_handler.process_fresh_session_otp(user_id, otp_code)
                                if success:
                                    return True
                    break
        except Exception as unread_err:
            logger.debug(f"Could not check unread messages from {account_id}: {unread_err}")
        return False
