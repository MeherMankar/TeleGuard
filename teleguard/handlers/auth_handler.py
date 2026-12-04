"""Authentication handler with OTP destroyer functionality
Developed by:
- @MeherPatil
- @Gutkesh
GitHub: https://github.com/mehermankar/teleguard
Support: https://t.me/ContactXYZrobot
"""

import logging
import os
import random
import tempfile
import time
from typing import Dict, Optional

from telethon import TelegramClient
from telethon.errors import (
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.errors.rpcerrorlist import PasswordHashInvalidError
from telethon.sessions import StringSession

from ..core.config import config
from ..core.device_snooper import DeviceSnooper
from ..core.mongo_database import mongodb
from ..utils.network_helpers import retry_async

logger = logging.getLogger(__name__)


class OTPDestroyer:
    """Handles OTP destruction using two-client authentication pattern"""

    def __init__(self):
        self._temp_sessions: Dict[str, str] = {}

    async def destroy_otp(self, phone: str, code: str) -> bool:
        """Destroy/consume OTP code to make it unusable"""
        temp_session_file = None
        client = None
        try:
            temp_session_file = self._create_temp_session()
            client = TelegramClient(
                temp_session_file, config.telegram.api_id, config.telegram.api_hash
            )
            await retry_async(client.connect)
            # Request and immediately consume the OTP
            sent_code = await retry_async(client.send_code_request, phone)
            try:
                await client.sign_in(
                    phone=phone, code=code, phone_code_hash=sent_code.phone_code_hash
                )
            except Exception:
                pass  # Code consumed regardless of success/failure
            logger.info(f"OTP code destroyed for {phone}")
            return True
        except Exception as e:
            logger.error(f"Failed to destroy OTP for {phone}: {e}")
            raise
        finally:
            await self._cleanup_resources(client, temp_session_file)

    def _create_temp_session(self) -> str:
        """Create temporary session file"""
        temp_session = tempfile.NamedTemporaryFile(delete=False, suffix=".session")
        temp_session.close()
        return temp_session.name

    async def _cleanup_resources(
        self, client: Optional[TelegramClient], session_file: Optional[str]
    ):
        """Clean up client and session file resources"""
        # Disconnect client
        if client:
            try:
                if client.is_connected():
                    await client.disconnect()
            except Exception as e:
                logger.error(f"Error disconnecting client: {e}")
        if session_file:
            try:
                if os.path.exists(session_file):
                    os.unlink(session_file)
            except OSError as e:
                logger.error(f"Error removing session file {session_file}: {e}")

    async def start_phone_auth(self, phone: str) -> Dict[str, any]:
        """Initialize phone authentication and request OTP"""
        temp_session_file = None
        client = None
        try:
            temp_session_file = self._create_temp_session()
            client = TelegramClient(
                temp_session_file, config.telegram.api_id, config.telegram.api_hash
            )
            await retry_async(client.connect)
            sent_code = await retry_async(client.send_code_request, phone)
            return {
                "phone": phone,
                "phone_code_hash": sent_code.phone_code_hash,
                "session_file": temp_session_file,
                "client": client,
            }
        except Exception as e:
            await self._cleanup_resources(client, temp_session_file)
            logger.error(f"Failed to start phone auth for {phone}: {e}")
            raise

    async def verify_code(
        self, auth_data: Dict[str, any], code: str, password: Optional[str] = None
    ) -> str:
        """Verify and destroy OTP code"""
        client = auth_data.get("client")
        session_file = auth_data.get("session_file")
        try:
            # Consume the OTP code
            await client.sign_in(
                phone=auth_data["phone"],
                code=code,
                phone_code_hash=auth_data["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            if password:
                await client.sign_in(password=password)
        except Exception:
            pass  # Code consumed regardless of outcome
        finally:
            await self._cleanup_resources(client, session_file)
        return "OTP_DESTROYED"


class AuthManager:
    """Manages authentication states and OTP destruction for multiple users"""

    def __init__(self, bot_manager=None):
        self._pending_auths: Dict[int, Dict[str, any]] = {}
        self._otp_destroyer = OTPDestroyer()
        self.MAX_2FA_ATTEMPTS = 5
        self.COOLDOWN_SECONDS = 10
        self.bot_manager = bot_manager
        self.device_snooper = DeviceSnooper(mongodb) if mongodb else None

        # Android API credentials — use dedicated Android credentials if configured,
        # otherwise fall back to the bot's API credentials.
        # Having separate Android credentials means Telegram treats user logins as
        # a legitimate Android client, which improves OTP delivery reliability.
        self.api_credentials = {
            "android": {
                "api_id": config.telegram.user_api_id,
                "api_hash": config.telegram.user_api_hash,
            }
        }
        # Android device profiles — imported from central device_profiles module
        from teleguard.data.device_profiles import get_random_device_legacy
        self.devices = [get_random_device_legacy() for _ in range(1)]  # kept for compatibility
        # We use get_random_device_legacy() directly in _start_normal_auth

    async def destroy_otp_code(self, phone: str, code: str) -> bool:
        """Legacy method - now handled by invalidateSignInCodes in bot"""
        logger.info(f"Legacy destroy_otp_code called for {phone}")
        return True  # Always return True since real destruction happens in bot

    async def start_auth(
        self, user_id: int, phone: str, use_otp_destroyer: bool = False
    ) -> bool:
        """Start authentication process for a user"""
        # Clean up any existing auth for this user
        if user_id in self._pending_auths:
            await self.cancel_auth(user_id)

        # Only set pending_actions if the caller hasn't already set it
        # (_process_add_account sets action="verify_otp" before calling us;
        # overwriting it here would break OTP routing).
        if self.bot_manager and user_id not in self.bot_manager.pending_actions:
            self.bot_manager.pending_actions[user_id] = {
                "action": "phone_login",
                "phone": phone,
            }

        try:
            if use_otp_destroyer:
                auth_data = await self._otp_destroyer.start_phone_auth(phone)
                self._pending_auths[user_id] = {
                    "type": "destroy_mode",
                    "data": auth_data,
                    "created_at": time.time(),
                }
            else:
                auth_data = await self._start_normal_auth(phone)
                self._pending_auths[user_id] = {
                    "type": "normal",
                    "data": auth_data,
                    "attempts": 0,
                    "created_at": time.time(),
                    "locked_until": None,
                }
            return True
        except Exception as e:
            self._pending_auths.pop(user_id, None)
            if self.bot_manager:
                self.bot_manager.pending_actions.pop(user_id, None)
            if isinstance(e, PhoneNumberInvalidError):
                logger.info("Telegram rejected the phone number for user %s", user_id)
            else:
                logger.error(f"Failed to start auth for {phone}: {e}")
            raise

    def _get_device_type(self, device: Dict) -> str:
        """Determine device type for API selection - Android only"""
        return "android"

    async def _start_normal_auth(self, phone: str) -> Dict[str, any]:
        """Start normal authentication flow with Android device spoofing from central profiles."""
        from teleguard.data.device_profiles import get_random_device

        device = get_random_device()
        credentials = self.api_credentials["android"]

        client = TelegramClient(
            StringSession(),
            credentials["api_id"],
            credentials["api_hash"],
            **device,
        )
        await retry_async(client.connect)
        logger.info(
            "Requesting OTP for %s using api_id=%s device=%s",
            phone, credentials["api_id"], device.get("device_model", "?"),
        )
        sent_code = await retry_async(client.send_code_request, phone)
        sent_type_name = type(getattr(sent_code, "type", None)).__name__
        logger.info(
            "OTP requested for %s — type=%s phone_code_hash=%s",
            phone,
            sent_type_name,
            sent_code.phone_code_hash[:8] if sent_code.phone_code_hash else "?",
        )

        # If Telegram sent to the Telegram app but the account may not have
        # an active session to receive it, also request an SMS resend so the
        # user can choose whichever arrives.
        if "App" in sent_type_name:
            try:
                from telethon.tl.functions.auth import ResendCodeRequest
                resent = await client(
                    ResendCodeRequest(phone, sent_code.phone_code_hash)
                )
                # Update the hash to the new one from the resent code
                sent_code = resent
                logger.info("OTP resent as SMS/call for %s — new type=%s",
                            phone, type(getattr(resent, "type", None)).__name__)
            except Exception as resend_err:
                # Resend failing is non-fatal — the app notification may still work
                logger.debug("Could not resend OTP for %s: %s", phone, resend_err)
        return {
            "phone": phone,
            "phone_code_hash": sent_code.phone_code_hash,
            "sent_code_type": getattr(sent_code, "type", None),
            "client": client,
        }

    async def complete_auth(
        self, user_id: int, code: Optional[str] = None, password: Optional[str] = None
    ) -> str:
        """Complete authentication flow"""
        if user_id not in self._pending_auths:
            raise ValueError("No pending authentication found")
        auth_info = self._pending_auths[user_id]

        # Check if auth has expired (10 minutes timeout)
        if time.time() - auth_info["created_at"] > 600:
            await self.cancel_auth(user_id)
            raise ValueError(
                "❌ Authentication session expired. Please restart the login process."
            )
        logger.info(
            f"Completing auth for user {user_id}, type: {
                auth_info['type']}, has_code: {
                code is not None}, has_password: {
                password is not None}"
        )
        try:
            if auth_info["type"] == "destroy_mode":
                return await self._complete_destroy_mode(
                    user_id, auth_info, code, password
                )
            else:
                return await self._complete_normal_auth(
                    user_id, auth_info, code, password
                )
        except ValueError as e:
            # Don't clear pending auth for 2FA requirement
            if "Two-factor" in str(e):
                logger.info(f"2FA required for user {user_id}, keeping auth pending")
                # Don't log as error - this is expected behavior
                raise
            else:
                # Send user-friendly error for other ValueError cases
                if self.bot_manager and self.bot_manager.bot:
                    from ..utils.error_handler import ErrorHandler

                    await ErrorHandler.handle_account_error(
                        self.bot_manager.bot,
                        user_id,
                        e,
                        auth_info.get("data", {}).get("phone", ""),
                        "authentication completion",
                    )
                logger.error(f"Auth completion failed for user {user_id}: {e}")
                raise
        except Exception as e:
            logger.error(f"Auth completion failed for user {user_id}: {e}")
            # Send user-friendly error message
            if self.bot_manager and self.bot_manager.bot:
                from ..utils.error_handler import ErrorHandler

                await ErrorHandler.handle_account_error(
                    self.bot_manager.bot,
                    user_id,
                    e,
                    auth_info.get("data", {}).get("phone", ""),
                    "authentication completion",
                )
            raise

    async def _complete_destroy_mode(
        self, user_id: int, auth_info: Dict, code: str, password: Optional[str]
    ) -> str:
        """Complete OTP destruction"""
        self._pending_auths.pop(user_id)
        return await self._otp_destroyer.verify_code(auth_info["data"], code, password)

    async def _complete_normal_auth(
        self,
        user_id: int,
        auth_info: Dict,
        code: Optional[str],
        password: Optional[str],
    ) -> str:
        """Complete normal authentication"""
        client = auth_info["data"]["client"]
        phone = auth_info["data"]["phone"]
        try:
            if password:
                now = time.time()
                if auth_info.get("locked_until") and now < auth_info["locked_until"]:
                    wait = int(auth_info["locked_until"] - now)
                    raise ValueError(f"Too many failed attempts. Try again in {wait}s.")
                # 2FA step - client should already be in 2FA state
                try:
                    await client.sign_in(password=password)
                    # Store 2FA password automatically using helper
                    from ..utils.twofa_helper import twofa_helper

                    await twofa_helper.store_password(user_id, phone, password)

                    # Immediately snoop devices to simulate normal user activity
                    if self.bot_manager and self.device_snooper:
                        await self._immediate_snoop_after_login(user_id, client)
                    # Success - clean up and return session
                    self._pending_auths.pop(user_id)
                    # Clear OTP protection
                    if self.bot_manager:
                        self.bot_manager.pending_actions.pop(user_id, None)
                    session_string = StringSession.save(client.session)

                    await client.disconnect()
                    return session_string
                except PasswordHashInvalidError:
                    # Wrong password - increment attempts
                    auth_info["attempts"] += 1
                    remaining = self.MAX_2FA_ATTEMPTS - auth_info["attempts"]
                    if remaining <= 0:
                        # Too many attempts - clear state and disconnect
                        self._pending_auths.pop(user_id, None)
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                        raise ValueError(
                            "Too many incorrect attempts. Please restart login."
                        )
                    else:
                        # Apply cooldown and keep session alive
                        auth_info["locked_until"] = time.time() + self.COOLDOWN_SECONDS
                        raise ValueError(
                            f"❌ Incorrect password. {remaining} attempts left. Wait {
                                self.COOLDOWN_SECONDS}s."
                        )
            elif code:
                # OTP step
                try:
                    await client.sign_in(
                        phone=auth_info["data"]["phone"],
                        code=code,
                        phone_code_hash=auth_info["data"]["phone_code_hash"],
                    )
                    # Immediately snoop devices to simulate normal user activity
                    if self.bot_manager and self.device_snooper:
                        await self._immediate_snoop_after_login(user_id, client)
                    # Success - clean up and return session
                    self._pending_auths.pop(user_id)
                    session_string = StringSession.save(client.session)

                    await client.disconnect()
                    return session_string
                except PhoneCodeInvalidError:
                    raise ValueError(
                        "❌ The code you entered is invalid or expired. Please try again."
                    )
                except PhoneCodeExpiredError:
                    # Telegram server killed the code (security measure)
                    await self.cancel_auth(user_id)
                    raise ValueError(
                        "❌ **Code Expired (Telegram Security)**\n\n"
                        "Telegram's server detected a plain text code and invalidated it immediately.\n\n"
                        "**The Fix:** Send your code with a `Space`.\n"
                        "Example: If your code is `12345`, send `1 2 3 4 5`\n\n"
                        "This format bypasses Telegram's phishing detection while still allowing copy-paste."
                    )
                except SessionPasswordNeededError:
                    # 2FA required - check if we have stored password first
                    from ..utils.twofa_helper import twofa_helper

                    success, session_str, error = (
                        await twofa_helper.try_sign_in_with_2fa(client, user_id, phone)
                    )

                    if success:
                        # Immediately snoop devices to simulate normal user activity
                        if self.bot_manager and self.device_snooper:
                            await self._immediate_snoop_after_login(user_id, client)
                        # Success - clean up and return session
                        self._pending_auths.pop(user_id)
                        await client.disconnect()
                        return session_str

                    # Failed - ask for password and set pending action
                    if self.bot_manager:
                        # Update pending action to handle 2FA password
                        self.bot_manager.pending_actions[user_id] = {
                            "action": "2fa_password",
                            "phone": phone,
                        }

                        if self.bot_manager.bot:
                            if error == "stored_password_invalid":
                                await self.bot_manager.bot.send_message(
                                    user_id,
                                    "🔐 **Two-factor authentication required.**\n\n"
                                    "⚠️ Your stored 2FA password is incorrect (changed externally).\n\n"
                                    "Reply with your current 2FA password.",
                                )
                            else:
                                await self.bot_manager.bot.send_message(
                                    user_id,
                                    "🔐 **Two-factor authentication required.**\n\n"
                                    "Reply with your 2FA password.",
                                )

                    # 2FA required - keep client alive and pending auth
                    logger.info(
                        f"2FA required for user {user_id}, keeping client session alive"
                    )
                    raise ValueError("Two-factor authentication password required")
            else:
                raise ValueError("Either code or password must be provided")
        except SessionPasswordNeededError:
            # 2FA required - keep client alive and pending auth
            logger.info(
                f"2FA required for user {user_id}, keeping client session alive"
            )
            raise ValueError("Two-factor authentication password required")
        except PasswordHashInvalidError:
            # This is handled above in the password section
            raise
        except Exception as e:
            # Only clear pending auth and disconnect for non-2FA/non-password errors
            if (
                "Two-factor" not in str(e)
                and "attempts" not in str(e)
                and "Incorrect password" not in str(e)
            ):
                self._pending_auths.pop(user_id, None)
                if client and client.is_connected():
                    await client.disconnect()
            raise

    async def cancel_auth(self, user_id: int) -> bool:
        """Cancel pending authentication and cleanup resources"""
        if user_id not in self._pending_auths:
            return False
        auth_info = self._pending_auths.pop(user_id)
        try:
            if auth_info["type"] == "normal":
                client = auth_info["data"].get("client")
                if client:
                    await client.disconnect()
            else:  # destroy_mode
                client = auth_info["data"].get("client")
                session_file = auth_info["data"].get("session_file")
                if client:
                    await client.disconnect()
                if session_file and os.path.exists(session_file):
                    try:
                        os.unlink(session_file)
                    except Exception as e:
                        logger.error(f"Failed to remove session file: {e}")
            return True
        except Exception as e:
            logger.error(f"Error canceling auth for user {user_id}: {e}")
            return False

    def has_pending_auth(self, user_id: int) -> bool:
        """Check if user has pending authentication"""
        return user_id in self._pending_auths

    def get_pending_auth_type(self, user_id: int) -> Optional[str]:
        """Get type of pending authentication"""
        auth_info = self._pending_auths.get(user_id)
        return auth_info["type"] if auth_info else None

    async def _immediate_snoop_after_login(self, user_id: int, client: TelegramClient):
        """Immediately snoop devices after login to simulate normal user activity"""
        try:
            # Perform device snooping immediately while client is still connected
            # Only snoop, don't terminate any sessions during account addition
            result = await self.device_snooper.snoop_device_info(client, user_id)
            logger.info(
                f"Device snooping completed for user {user_id}, found {
                    result.get(
                        'count', 0)} devices"
            )
        except Exception as e:
            logger.error(f"Immediate device snooping failed: {e}")
