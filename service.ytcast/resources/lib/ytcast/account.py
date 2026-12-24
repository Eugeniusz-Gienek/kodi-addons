# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Whether the YouTube add-on is signed in, and the address of its sign-in.

Version 7 keeps its sign-in in access_manager.json: each user's refresh tokens, joined by "|", and the current
user's key. Version 8 keeps accounts.json: the accounts, and the key of the active one.
"""

import json
import os

YOUTUBE = "plugin.video.youtube"


def _major(version):
    try:
        return int(str(version).split(".")[0])
    except ValueError:
        return 7


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def signed_in(version, data_dir):
    """True or False; None when it can't tell"""
    if _major(version) >= 8:
        data = _load(os.path.join(data_dir, "accounts.json"))
        if data is None:
            return None
        account = (data.get("accounts") or {}).get(data.get("active") or "")
        return bool(isinstance(account, dict) and account.get("refresh_token"))
    data = _load(os.path.join(data_dir, "access_manager.json"))
    if data is None:
        return None
    manager = data.get("access_manager") or {}
    user = (manager.get("users") or {}).get(str(manager.get("current_user", 0)))
    if not isinstance(user, dict):
        return False
    return any(str(user.get("refresh_token") or "").split("|"))


def sign_in_url(version):
    if _major(version) >= 8:
        return "plugin://%s/account/sign_in" % YOUTUBE
    return "plugin://%s/sign/in/" % YOUTUBE
