"""
tests/test_wave14_docker_backup_and_tools.py
────────────────────────────────────────────
Wave 14 verification:
1. tools/ contains only active diagnostic CLI tool(s); 16 obsolete scripts quarantined in tools/archive/.
2. docs/ARCHITECTURE_AUDIT.md is marked SUPERSEDED.
3. docker/ pack consistency: no 502 Caddy upstream mismatch, DOMAIN passed, node:22-slim,
   /health/live, uppercase PAPER default, AF_UNIX IPC socket, cap_drop ALL, backup profile.
4. scripts/backup_dbs.py covers eod_bars.db and drill_restore() passes end-to-end.
"""

from __future__ import annotations

import pathlib

from engine.db_pool import open_sqlite_connection
from scripts import backup_dbs


def test_wave14_tools_cleaned_and_audit_marked_superseded():
    remaining = sorted(p.name for p in pathlib.Path("tools").glob("*.py"))
    assert remaining == ["test_telegram_channels.py"], f"Unexpected tools/: {remaining}"
    assert (pathlib.Path("tools/archive") / "generate_fno_master.py").exists()
    assert (pathlib.Path("tools/archive") / "render_samples.py").exists()
    assert (pathlib.Path("tools/archive") / "audit_today_performance.py").exists()

    audit_md = pathlib.Path("docs/ARCHITECTURE_AUDIT.md").read_text(encoding="utf-8")
    assert "SUPERSEDED" in audit_md


def test_wave14_docker_pack_consistency_and_hardening():
    dockerfile = pathlib.Path("docker/Dockerfile").read_text(encoding="utf-8")
    assert "FROM node:22-slim" in dockerfile
    assert "/health/live" in dockerfile
    assert "TZ=Asia/Kolkata" in dockerfile
    assert "/run/chanakya" in dockerfile

    compose = pathlib.Path("docker/docker-compose.yml").read_text(encoding="utf-8")
    assert "TRADING_MODE: ${TRADING_MODE:-PAPER}" in compose
    assert "TZ: Asia/Kolkata" in compose
    assert "CHANAKYA_TELEMETRY_IPC_PATH: /run/chanakya/telemetry.sock" in compose
    assert "cap_drop:" in compose and "- ALL" in compose
    assert "no-new-privileges:true" in compose
    assert 'profiles: ["backup"]' in compose
    assert "scripts/backup_dbs.py drill" in compose

    prod = pathlib.Path("docker/docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "DOMAIN: ${DOMAIN:?DOMAIN must be set for Caddy TLS}" in prod
    assert "CHANAKYA_UPSTREAM: ${CHANAKYA_UPSTREAM:-app:8765}" in prod

    caddy = pathlib.Path("docker/Caddyfile").read_text(encoding="utf-8")
    assert "reverse_proxy {$CHANAKYA_UPSTREAM:app:8765}" in caddy

    env_ex = pathlib.Path("docker/.env.example").read_text(encoding="utf-8")
    assert "TRADING_MODE=PAPER" in env_ex
    assert "claude-sonnet-4-5" not in env_ex
    assert "claude-haiku-3-5" not in env_ex
    assert "FYERS_PLAN=PRIME" in env_ex


def test_wave14_backup_dbs_covers_eod_bars_and_drill_passes(tmp_path, monkeypatch):
    assert "eod_bars.db" in backup_dbs.MANAGED_DBS

    # Seed a temporary data root with orders.db and eod_bars.db
    db1 = tmp_path / "orders.db"
    c1 = open_sqlite_connection(db1, row_factory=None)
    c1.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, sym TEXT)")
    c1.execute("INSERT INTO orders (sym) VALUES ('NIFTY')")
    c1.commit()
    c1.close()

    db2 = tmp_path / "eod_bars.db"
    c2 = open_sqlite_connection(db2, row_factory=None)
    c2.execute("CREATE TABLE ohlcv_daily (sym TEXT, close REAL)")
    c2.execute("INSERT INTO ohlcv_daily (sym, close) VALUES ('RELIANCE', 1246.0)")
    c2.commit()
    c2.close()

    monkeypatch.setattr(backup_dbs, "app_data_dir", lambda: tmp_path)
    snap = backup_dbs.run_backup(retain=3)
    assert (snap / "orders.db").exists()
    assert (snap / "eod_bars.db").exists()

    report = backup_dbs.drill_restore(snap)
    assert report["ok"] is True
    assert report["databases_verified"] == 2
    assert report["databases"]["orders.db"]["tables"] == 1
    assert report["databases"]["eod_bars.db"]["tables"] == 1
