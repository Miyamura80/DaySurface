"""Migration 020 (multi-party signing) run for real, both directions.

Seeds revision-019 rows, upgrades and checks the backfilled plans load; then
puts rows mid-ceremony and downgrades, checking nothing is left for the old
code to stamp over. Runs ``alembic`` in a subprocess against a temp SQLite
file, like ``test_curation_migration.py``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from models.pdf_signing import CeremonyPlan
from tests.pdf_ceremony_harness import ADDRESS, DIRECTOR, WITNESS, CeremonyTestBase
from tests.test_template import slow_test

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NOW = "2026-12-16T12:00:00+00:00"
_SIGNED_AUDIT = {
    "event": "signed",
    "at": _NOW,
    "typed_name": "A B",
    "signed_at_utc": _NOW,
    "document_sha256": "ab" * 32,
    "consent": True,
    "channel": "app",
    "confirmed_via_elicitation": False,
    "filename": "a.pdf",
}


def _alembic(db_uri: str, *args: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env={
            "BACKEND_DB_URI": db_uri,
            "DEV_ENV": "local",
            "PATH": os.environ.get("PATH", ""),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        pytest.fail(f"alembic {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")


def _insert(conn, doc_id: str, status: str, *, placement=None, audit=()):
    conn.execute(
        text(
            "INSERT INTO pdf_documents (doc_id, user_id, status, filename, "
            "original_bytes, current_bytes, page_count, source_ref, placement, "
            "audit, created_at, updated_at) VALUES (:d, 'u1', :s, 'a.pdf', "
            ":b, :b, 1, '{}', :p, :a, :t, :t)"
        ),
        {
            "d": doc_id,
            "s": status,
            "b": b"%PDF-original",
            "p": json.dumps(placement) if placement is not None else None,
            "a": json.dumps(list(audit)),
            "t": _NOW,
        },
    )


def _row(conn, doc_id: str) -> dict:
    return dict(
        conn.execute(
            text("SELECT * FROM pdf_documents WHERE doc_id = :d"), {"d": doc_id}
        )
        .mappings()
        .one()
    )


@slow_test
def test_upgrade_backfills_plans_and_downgrade_reopens_mid_ceremony(tmp_path):
    db_uri = f"sqlite:///{tmp_path / 'pdf_mig.db'}"
    engine = create_engine(db_uri)
    place = {"field_name": "signature"}

    _alembic(db_uri, "upgrade", "019")
    with engine.begin() as conn:
        _insert(conn, "open", "open")
        _insert(conn, "awaiting", "awaiting_signature", placement=place)
        _insert(conn, "signed", "signed", placement=place, audit=[_SIGNED_AUDIT])

    _alembic(db_uri, "upgrade", "020")
    with engine.begin() as conn:
        assert _row(conn, "open")["signers"] is None
        awaiting = _row(conn, "awaiting")
        plan = CeremonyPlan.load(json.loads(awaiting["signers"]))
        assert plan.legacy and plan.count == 1
        assert plan.entries[0].placement.field_name == "signature"
        assert awaiting["signers_completed"] == 0 and awaiting["ceremony_id"]
        signed = _row(conn, "signed")
        signed_plan = CeremonyPlan.load(json.loads(signed["signers"]))
        assert signed_plan.entries[0].signed is not None
        assert signed_plan.entries[0].signed.typed_name == "A B"
        assert signed["signers_completed"] == 1 and signed["ceremony_id"] is None

        # A director-then-witness ceremony with the director already signed.
        two = {
            "legacy": False,
            "entries": [
                {"role": "director", "label": "Director", "placement": place},
                {"role": "witness", "label": "Witness", "placement": place},
            ],
        }
        _insert(conn, "mid", "awaiting_signature", placement=place)
        conn.execute(
            text(
                "UPDATE pdf_documents SET signers = :s, signers_completed = 1, "
                "current_bytes = :stamped, presign_bytes = :clean, "
                "ceremony_id = :c WHERE doc_id = 'mid'"
            ),
            {
                "s": json.dumps(two),
                "stamped": b"%PDF-director-stamped",
                "clean": b"%PDF-original",
                "c": uuid.uuid4().hex,
            },
        )

    _alembic(db_uri, "downgrade", "019")
    with engine.begin() as conn:
        mid = _row(conn, "mid")
        assert mid["status"] == "open"
        assert mid["current_bytes"] == b"%PDF-original"
        assert mid["placement"] is None  # SQL NULL, not the JSON 'null'
        last = json.loads(mid["audit"])[-1]
        assert last["reason"] == "migration_020_downgrade"
        assert last["discarded_signatures"] == 1
        # A one-signer request nobody has signed is one the old code finishes.
        untouched = _row(conn, "awaiting")
        assert untouched["status"] == "awaiting_signature"
        assert json.loads(untouched["placement"]) == place
        assert "signers" not in untouched
        assert _row(conn, "signed")["status"] == "signed"

    # Upgrading again must not resurrect a plan for the reopened row.
    _alembic(db_uri, "upgrade", "020")
    with engine.begin() as conn:
        assert _row(conn, "mid")["signers"] is None
        assert _row(conn, "awaiting")["signers"] is not None


class TestSignedPlanSurvivesARollback(CeremonyTestBase):
    """A director-and-witness signing keeps its full plan across 020 -> 019 -> 020."""

    def _signed_row(self) -> dict:
        doc_id = self._open_certificate()
        self._step(doc_id, DIRECTOR)
        doc, _ = self._step(
            doc_id, WITNESS, witness_address=ADDRESS, witness_present=True
        )
        assert doc.status == "signed"
        return {
            "plan": doc.signers,
            "bytes": doc.current_bytes,
            "audit": doc.audit,
            "placement": doc.placement,
        }

    def _round_trip(self, tmp_path, row: dict) -> dict:
        db_uri = f"sqlite:///{tmp_path / 'pdf_rebuild.db'}"
        engine = create_engine(db_uri)
        _alembic(db_uri, "upgrade", "020")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO pdf_documents (doc_id, user_id, status, "
                    "filename, original_bytes, current_bytes, page_count, "
                    "source_ref, placement, audit, signers, signers_completed, "
                    "created_at, updated_at) VALUES ('d', 'u1', 'signed', "
                    "'cert.pdf', :b, :b, 1, '{}', :p, :a, :s, :n, :t, :t)"
                ),
                {
                    "b": row["bytes"],
                    "p": json.dumps(row["placement"]),
                    "a": json.dumps(row["audit"]),
                    "s": json.dumps(row["plan"]),
                    "n": len(row["plan"]["entries"]),
                    "t": _NOW,
                },
            )
        _alembic(db_uri, "downgrade", "019")
        with engine.begin() as conn:
            assert "signers" not in _row(conn, "d")
        _alembic(db_uri, "upgrade", "020")
        with engine.begin() as conn:
            return _row(conn, "d")

    @slow_test
    def test_full_plan_is_rebuilt_from_the_sealed_record(self, tmp_path):
        row = self._signed_row()
        back = self._round_trip(tmp_path, row)
        rebuilt = CeremonyPlan.load(json.loads(back["signers"]))
        assert rebuilt == CeremonyPlan.load(row["plan"])
        assert [e.role for e in rebuilt.entries] == ["director", "witness"]
        witness = rebuilt.entries[1].signed
        assert witness is not None and witness.witness is not None
        assert witness.witness.address == ADDRESS
        assert back["signers_completed"] == 2

    @slow_test
    def test_a_record_that_disagrees_with_the_trail_is_not_trusted(self, tmp_path):
        row = self._signed_row()
        for event in row["audit"]:
            if event.get("event") == "signed":
                event["typed_name"] = "Someone Else"
        back = self._round_trip(tmp_path, row)
        plan = CeremonyPlan.load(json.loads(back["signers"]))
        assert plan.legacy and plan.count == 1


def _migration_module():
    path = _REPO_ROOT / "db/migrations/versions/020_pdf_multi_signer.py"
    spec = importlib.util.spec_from_file_location(  # noqa: TID251 - the in-repo migration file, not arbitrary input
        "migration_020", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_reads_no_pdf_when_the_trail_rules_out_a_rebuild():
    rebuilt_plan = _migration_module()._rebuilt_plan

    def no_pdf():
        raise AssertionError("PDF body read for a row that cannot be rebuilt")

    legacy = {"event": "signature_requested", "placement": {"field_name": "s"}}
    # A 019-era request (no per-signer placements), or no signing events.
    assert rebuilt_plan([legacy, _SIGNED_AUDIT], no_pdf) is None
    requested = {**legacy, "signers": [{"role": "signer", "label": "Signer"}]}
    assert rebuilt_plan([requested, _SIGNED_AUDIT], no_pdf) is None
    assert rebuilt_plan([], no_pdf) is None
