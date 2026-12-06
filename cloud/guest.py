"""Guest accounts: a telescope computer gets a member account with no sign-up.

The proof is the node's own API key, which only that computer holds -- not an
IP address, which changes, is shared by whole households, and would let anyone
on the same Wi-Fi in as the owner.

A guest is an ordinary row in `users` with role 'guest', an address in the
reserved `.invalid` domain and a password nobody knows. Everything that works
for a member therefore works for a guest, and adding a real email later keeps
the same user_id, so no history moves.

Rules:
  * a node nobody owns gets a new guest;
  * a node owned only by its guest gets a fresh session for that guest (this is
    the only way back in once a session expires, since there is no password);
  * a node with a real owner is refused. A node key must never open an account
    somebody protected with a password.
"""

from __future__ import annotations

import hashlib
import logging
import secrets

from . import auth, db

logger = logging.getLogger("cloud.guest")

ROLE = "guest"


class AlreadyOwned(Exception):
    """The node belongs to a real account; the owner has to sign in."""


def _owners(node_id: str) -> list[dict]:
    return db.query(
        """SELECT u.user_id, u.role FROM node_members nm
             JOIN users u ON u.user_id = nm.user_id
            WHERE nm.node_id = %s""",
        (node_id,),
    )


def claim(node_id: str, display_name: str = "") -> dict:
    """Return {"user_id", "token", "created"} for the guest who owns `node_id`.

    The caller must already have authenticated the node.
    """
    name = str(display_name or "").strip()[:80]
    owners = _owners(node_id)
    if any(o.get("role") != ROLE for o in owners):
        raise AlreadyOwned(node_id)

    if owners:
        user_id = owners[0]["user_id"]
        if name:
            db.execute("UPDATE members SET display_name = %s WHERE user_id = %s",
                       (name, user_id))
        return {"user_id": user_id, "token": auth._issue_session(user_id),
                "created": False}

    # The id comes from the node, so two overlapping requests arrive at the same
    # account instead of splitting one telescope's history across two.
    user_id = "u_g" + hashlib.sha256(node_id.encode()).hexdigest()[:20]
    salt = secrets.token_hex(16)
    unusable = auth._hash_password(secrets.token_urlsafe(32), salt)
    # Looked up first: db.execute() does not report how many rows it wrote, and
    # the creation rate limit depends on this answer.
    created = db.query_one(
        "SELECT role FROM users WHERE user_id = %s", (user_id,)) is None
    db.execute(
        """INSERT INTO users
               (user_id, email, password_hash, salt, role, created_at, last_login)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT DO NOTHING""",
        (user_id, f"{user_id}@guest.invalid", unusable, salt, ROLE,
         auth._now(), auth._now()),
    )
    # That id may since have gained an email and then let go of this node. A
    # node key must not open it.
    row = db.query_one("SELECT role FROM users WHERE user_id = %s", (user_id,))
    if row is None or row.get("role") != ROLE:
        raise AlreadyOwned(node_id)
    db.execute(
        """INSERT INTO members (user_id, display_name, created_at) VALUES (%s,%s,%s)
           ON CONFLICT DO NOTHING""",
        (user_id, name or "New observer", auth._now()),
    )
    db.execute(
        """INSERT INTO node_members (node_id, user_id, claimed_at) VALUES (%s,%s,%s)
           ON CONFLICT DO NOTHING""",
        (node_id, user_id, auth._now()),
    )
    logger.info("Guest account %s ready for node %s", user_id, node_id)
    return {"user_id": user_id, "token": auth._issue_session(user_id),
            "created": created}


def set_location(node_id: str, latitude, longitude) -> bool:
    """Store the location confirmed during setup. Ignores anything implausible."""
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return False
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return False
    db.execute("UPDATE nodes SET latitude = %s, longitude = %s WHERE node_id = %s",
               (lat, lon, node_id))
    return True


def upgrade(user_id: str, email: str, password: str) -> None:
    """Give a guest a real email and password. Raises ValueError."""
    if not isinstance(email, str) or not isinstance(password, str):
        raise ValueError("email and password must be strings")
    email = email.strip().lower()
    if (not email or "@" not in email or "." not in email.split("@")[-1]
            or email.endswith(".invalid")):
        raise ValueError("invalid email address")
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    row = db.query_one("SELECT role FROM users WHERE user_id = %s", (user_id,))
    if row is None or row.get("role") != ROLE:
        raise ValueError("this account already has an email")
    if db.query_one("SELECT user_id FROM users WHERE email = %s", (email,)):
        raise ValueError("email already registered")
    salt = secrets.token_hex(16)
    db.execute(
        """UPDATE users SET email = %s, password_hash = %s, salt = %s,
                            role = 'member'
            WHERE user_id = %s AND role = %s""",
        (email, auth._hash_password(password, salt), salt, user_id, ROLE),
    )
    logger.info("Guest %s upgraded to a full account", user_id)
