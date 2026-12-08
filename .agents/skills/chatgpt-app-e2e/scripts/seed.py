#!/usr/bin/env python3
"""Seed the e2e SQLite DB: create the full schema + one API key for Goose.

Run via ``uv run python seed.py`` from the repo root so the app's deps and
imports resolve. Reads ``BACKEND_DB_URI`` + ``E2E_USER_ID`` from the env (set by
lib.sh) and prints the raw API key as the last stdout line so up.sh can capture
it and inject it into Goose's extension headers.

Every ``db.models`` submodule is imported (not just the ``__init__`` re-exports)
so tables like ``google_tokens`` - which ``webhook_settings`` queries - are
registered on ``Base.metadata`` before ``create_all``.
"""

import importlib
import os
import pkgutil

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import db.models
from api_server.auth.api_key_auth import create_api_key
from common.token_encryption import require_encryption
from db.base import Base
from db.models.webhooks import WebhookSubscription

# Register every table on Base.metadata (import all submodules, not just re-exports).
for _m in pkgutil.iter_modules(db.models.__path__):
    importlib.import_module(f"db.models.{_m.name}")  # noqa: TID251 - discover every ORM model so create_all builds the full schema

uri = os.environ["BACKEND_DB_URI"]
user_id = os.environ.get("E2E_USER_ID", "e2e-user")
# A webhook the settings scenarios expect to see listed. The settings app's
# static bundle already contains every label it can show ("Settings", "Gmail",
# "Add endpoint"), so only seeded data proves the iframe rendered a real
# webhook_settings result. (Today's ChatGPT app shows no iframe when the call
# fails, but a host that renders the shell first would pass on labels alone.)
SEEDED_WEBHOOK_URL = "https://seeded-hook.e2e.example/settings"

engine = create_engine(uri)
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# E2E_SEED_FIXTURES_ONLY=1 (up.sh, once a key is cached): refresh the fixture rows
# in an existing DB without minting another API key.
fixtures_only = os.environ.get("E2E_SEED_FIXTURES_ONLY") == "1"

with Session() as s:
    raw_key = None
    if not fixtures_only:
        raw_key, _row = create_api_key(
            s, user_id=user_id, name="chatgpt-app-e2e", scopes=["*"]
        )
    # merge on a fixed id: idempotent across re-seeds of the same DB. The secret goes
    # through require_encryption() as webhook_subscribe's does (Fernet with a key,
    # the plaintext dev fallback without), so the server can always decrypt it.
    enc = require_encryption()
    s.merge(
        WebhookSubscription(
            id="e2e-seeded-webhook",
            user_id=user_id,
            url=SEEDED_WEBHOOK_URL,
            secret_enc=enc.encrypt("e2e-seeded-secret"),
            key_id=enc.key_id,
            active=True,
        )
    )
    s.commit()

if raw_key:
    print(raw_key)
