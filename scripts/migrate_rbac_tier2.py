#!/usr/bin/env python3
"""Migrasi Halus RBAC: Buat akun Superadmin Tier 1 baru & turunkan akun 'admin' dapur ke Tier 2 ('kasppg') tanpa ubah password."""
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path


def hash_scrypt_password(pwd: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pwd.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def migrate_users_file(
    users_file: Path,
    new_user: str,
    new_password: str,
    super_role: str = "teknisi",
    target_admin_user: str = "admin",
    downgrade_role: str = "kasppg",
) -> dict:
    new_u = new_user.strip().lower()
    if not new_u or len(new_password) < 8:
        raise ValueError("new_user wajib diisi dan new_password minimal 8 karakter")

    if users_file.exists():
        backup = users_file.with_name(f"{users_file.name}.bak")
        shutil.copy2(users_file, backup)
        store = json.loads(users_file.read_text(encoding="utf-8"))
    else:
        store = {"version": 1, "users": {}, "role_defaults": {}}

    users = store.setdefault("users", {})
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    created_super = False
    downgraded_admin = False

    # 1. Buat akun Superadmin Tier 1 baru terlebih dahulu (anti-lockout, idempotent)
    if new_u not in users:
        users[new_u] = {
            "username": new_u,
            "display_name": "Teknisi Pengelola",
            "role": super_role,
            "password_hash": hash_scrypt_password(new_password),
            "active": True,
            "allowed_cameras": [],
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        created_super = True

    # 2. Turunkan akun 'admin' eksisting ke Tier 2 ('kasppg') TANPA mengubah password_hash
    if target_admin_user in users and isinstance(users[target_admin_user], dict):
        if users[target_admin_user].get("role") != downgrade_role:
            users[target_admin_user]["role"] = downgrade_role
            users[target_admin_user]["updated_at"] = now_iso
            downgraded_admin = True

    users_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = users_file.with_name(f"{users_file.name}.tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, users_file)
    return {
        "ok": True,
        "created_super": created_super,
        "downgraded_admin": downgraded_admin,
        "new_user": new_u,
        "admin_role": (users.get(target_admin_user) or {}).get("role"),
    }


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: NEW_SUPERADMIN_USER=... NEW_SUPERADMIN_PASS=... python3 scripts/migrate_rbac_tier2.py <path/to/users.json>")
        return 2
    uf = Path(sys.argv[1])
    new_u = os.environ.get("NEW_SUPERADMIN_USER", "").strip()
    new_p = os.environ.get("NEW_SUPERADMIN_PASS", "").strip()
    res = migrate_users_file(uf, new_u, new_p)
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
