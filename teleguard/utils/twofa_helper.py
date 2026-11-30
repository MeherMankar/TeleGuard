"""Centralized 2FA Helper for consistent password handling across all features"""

import logging
from typing import Optional, Tuple

from telethon import TelegramClient
from telethon.errors import PasswordHashInvalidError

from ..core.mongo_database import mongodb
from ..utils.crypto_utils import DataEncryption as _DE

def encrypt_string(text: str) -> str:
    return _DE.encrypt_field(text)

def decrypt_string(text: str) -> str:
    return _DE.decrypt_field(text)

logger = logging.getLogger(__name__)


class TwoFAHelper:
    """Centralized 2FA password management"""

    @staticmethod
    async def _find_by_phone(user_id: int, phone: str):
        """Find account doc by user_id + phone.

        Tries the plain phone field first (current schema), then falls back
        to a full scan for legacy documents where phone was stored encrypted
        as phone_enc.
        """
        # Current schema: phone stored plain
        account = await mongodb.db.accounts.find_one(
            {"user_id": user_id, "phone": phone}
        )
        if account:
            return account

        # Normalise: try without/with leading +
        alt_phone = phone.lstrip("+") if phone.startswith("+") else f"+{phone}"
        account = await mongodb.db.accounts.find_one(
            {"user_id": user_id, "phone": alt_phone}
        )
        if account:
            return account

        # Legacy schema: phone stored as phone_enc — scan and decrypt
        from ..utils.crypto_utils import DataEncryption
        async for doc in mongodb.db.accounts.find({"user_id": user_id}):
            decrypted = DataEncryption.decrypt_account_data(doc)
            doc_phone = decrypted.get("phone", "")
            if doc_phone in (phone, alt_phone):
                return doc  # return raw doc; callers decrypt as needed
        return None

    @staticmethod
    async def get_stored_password(user_id: int, phone: str) -> Optional[str]:
        """Get stored 2FA password for account by phone"""
        try:
            if not mongodb.db:
                return None
            account = await TwoFAHelper._find_by_phone(user_id, phone)
            if not account:
                return None
            # Support both storage forms:
            #   twofa_password     — Fernet-encrypted string (current path)
            #   twofa_password_enc — legacy path where encrypt_account_data
            #                        renamed the field with _enc suffix
            raw = account.get("twofa_password") or account.get("twofa_password_enc")
            if raw:
                return decrypt_string(raw)
            return None
        except Exception as e:
            logger.debug(f"No stored 2FA password found: {e}")
            return None

    @staticmethod
    async def store_password(user_id: int, phone: str, password: str) -> bool:
        """Store 2FA password for account"""
        try:
            account = await TwoFAHelper._find_by_phone(user_id, phone)
            if not account:
                return False

            encrypted = encrypt_string(password)
            await mongodb.db.accounts.update_one(
                {"_id": account["_id"]}, {"$set": {"twofa_password": encrypted}}
            )
            logger.info(f"Stored 2FA password for {phone}")
            return True
        except Exception as e:
            logger.error(f"Failed to store 2FA password: {e}")
            return False

    @staticmethod
    async def remove_password(user_id: int, phone: str) -> bool:
        """Remove stored 2FA password (when it's wrong)"""
        try:
            account = await TwoFAHelper._find_by_phone(user_id, phone)
            if not account:
                return False

            await mongodb.db.accounts.update_one(
                {"_id": account["_id"]}, {"$unset": {"twofa_password": ""}}
            )
            logger.info(f"Removed invalid 2FA password for {phone}")
            return True
        except Exception as e:
            logger.error(f"Failed to remove 2FA password: {e}")
            return False

    @staticmethod
    async def try_sign_in_with_2fa(
        client: TelegramClient,
        user_id: int,
        phone: str,
        stored_password: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Try to sign in with 2FA password

        Returns:
            (success, session_string, error_message)
        """
        try:
            # Get stored password if not provided
            if not stored_password:
                stored_password = await TwoFAHelper.get_stored_password(user_id, phone)

            if stored_password:
                try:
                    await client.sign_in(password=stored_password)
                    from telethon.sessions import StringSession

                    session_string = StringSession.save(client.session)
                    return (True, session_string, None)
                except PasswordHashInvalidError:
                    # Password is wrong - remove it
                    await TwoFAHelper.remove_password(user_id, phone)
                    return (False, None, "stored_password_invalid")
                except Exception as e:
                    logger.error(f"2FA sign in error: {e}")
                    return (False, None, str(e))
            else:
                return (False, None, "no_stored_password")
        except Exception as e:
            logger.error(f"2FA helper error: {e}")
            return (False, None, str(e))


# Global instance
twofa_helper = TwoFAHelper()
