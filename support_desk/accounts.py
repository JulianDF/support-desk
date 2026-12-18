"""Per-rep accounts: password hashing and the account rules.

Passwords are hashed with scrypt from the standard library, with a random salt
per password. The parameters are stored with the hash so they can be raised
later without breaking existing accounts. The admin account comes from the
environment and is never stored here.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from datetime import datetime, timezone

from support_desk.store import Store, UserRow

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

MIN_PASSWORD = 10
MAX_PASSWORD = 256
ROLES = ("admin", "rep")
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{2,63}$")


class AccountError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------------ hashing


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, expected = stored.split("$")
        n_i, r_i, p_i = int(n), int(r), int(p)
        salt_b, expected_b = _unb64(salt), _unb64(expected)
    except (ValueError, TypeError):
        return False
    if algo != "scrypt" or not (2 <= n_i <= 2**20 and 1 <= r_i <= 32 and 1 <= p_i <= 16):
        return False
    try:
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_b,
            n=n_i,
            r=r_i,
            p=p_i,
            dklen=len(expected_b),
            maxmem=SCRYPT_MAXMEM,
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest, expected_b)


_DUMMY: str | None = None


def burn_time(password: str) -> None:
    """Spend about as long as a real check, so unknown user names are not faster."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY)


def fingerprint(stored_hash: str) -> str:
    """A short value kept in the session; it changes when the password changes."""
    return hashlib.sha256(stored_hash.encode()).hexdigest()[:20]


# ------------------------------------------------------------------- rules


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(422, f"Use a password of at least {MIN_PASSWORD} characters.")
    if len(password) > MAX_PASSWORD:
        raise AccountError(422, f"Use a password of at most {MAX_PASSWORD} characters.")
    if not password.strip():
        raise AccountError(422, "The password cannot be only spaces.")


def check_username(username: str, admin_user: str) -> str:
    name = username.strip()
    if not USERNAME_RE.match(name):
        raise AccountError(
            422,
            "Use 3 to 64 characters for the user name: letters, digits, dot, dash, underscore or @.",
        )
    if name.lower() == admin_user.strip().lower():
        raise AccountError(409, "That user name is reserved for the admin account.")
    return name


class Accounts:
    """Account management on top of the store. `staff_ids` lists the team file's staff."""

    def __init__(self, store: Store, staff_ids: Iterable[str], admin_user: str):
        self.store = store
        self.staff_ids = set(staff_ids)
        self.admin_user = admin_user

    def _link(self, tx, role: str, staff_id: str | None, exclude: int | None = None) -> str | None:
        if role not in ROLES:
            raise AccountError(422, "The role must be admin or rep.")
        if role == "admin":
            if staff_id:
                raise AccountError(422, "An admin account is not linked to a staff member.")
            return None
        if not staff_id:
            raise AccountError(422, "Choose the staff member this account belongs to.")
        if staff_id not in self.staff_ids:
            raise AccountError(404, "That staff member is not in the team file.")
        if tx.active_user_for_staff(staff_id, exclude=exclude) is not None:
            raise AccountError(409, "That staff member already has an active account.")
        return staff_id

    def _get(self, tx, user_id: int) -> UserRow:
        row = tx.user(user_id)
        if row is None:
            raise AccountError(404, "Account not found.")
        return row

    def list_all(self) -> list[dict]:
        with self.store.transaction() as tx:
            return [u.public() for u in tx.users()]

    def create(self, username: str, password: str, staff_id: str | None, role: str = "rep") -> dict:
        name = check_username(username, self.admin_user)
        check_password(password)
        with self.store.transaction() as tx:
            if tx.user_by_name(name) is not None:
                raise AccountError(409, "That user name is already taken.")
            link = self._link(tx, role, staff_id)
            row = tx.add_user(
                UserRow(
                    username=name,
                    username_key=name.lower(),
                    password_hash=hash_password(password),
                    role=role,
                    staff_id=link,
                    active=True,
                    must_change_password=True,
                    created_at=datetime.now(timezone.utc),
                )
            )
            return row.public()

    def reset_password(self, user_id: int, password: str) -> dict:
        check_password(password)
        with self.store.transaction() as tx:
            row = self._get(tx, user_id)
            row.password_hash = hash_password(password)
            row.must_change_password = True
            return row.public()

    def set_active(self, user_id: int, active: bool) -> dict:
        with self.store.transaction() as tx:
            row = self._get(tx, user_id)
            if active and not row.active:
                self._link(tx, row.role, row.staff_id, exclude=row.id)
            row.active = active
            return row.public()

    def delete(self, user_id: int) -> None:
        with self.store.transaction() as tx:
            tx.delete_user(self._get(tx, user_id))

    def change_own_password(self, user_id: int, current: str, new: str) -> str:
        """Returns the new session fingerprint."""
        with self.store.transaction() as tx:
            row = self._get(tx, user_id)
            if not verify_password(current, row.password_hash):
                raise AccountError(403, "The current password is not correct.")
            check_password(new)
            if new == current:
                raise AccountError(422, "Choose a new password that differs from the current one.")
            row.password_hash = hash_password(new)
            row.must_change_password = False
            return fingerprint(row.password_hash)

    def authenticate(self, username: str, password: str) -> UserRow | None:
        """The account for these credentials, or None. Inactive accounts never log in."""
        with self.store.transaction() as tx:
            row = tx.user_by_name(username) if username.strip() else None
            if row is None:
                burn_time(password)
                return None
            if not verify_password(password, row.password_hash):
                return None
            if not row.active or (row.role == "rep" and row.staff_id not in self.staff_ids):
                return None
            return row

    def session_user(self, user_id: int, fp: str) -> UserRow | None:
        """The account behind a session, or None when it may no longer be used."""
        with self.store.transaction() as tx:
            row = tx.user(user_id)
            if row is None or not row.active:
                return None
            if row.role == "rep" and row.staff_id not in self.staff_ids:
                return None
            if not hmac.compare_digest(fingerprint(row.password_hash), fp or ""):
                return None
            return row
