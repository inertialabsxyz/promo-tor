"""The package layout in architecture §3: every file exists, and Phase A.1 left no stub of its
own behind."""

from pathlib import Path

import promotor

SRC = Path(promotor.__file__).parent

# Modules Phase A.1 implements: none of them may contain a stub.
A1_MODULES = (
    "config.py", "clock.py", "hashing.py", "observability.py", "auth.py", "admin.py",
    "worker.py", "runtime.py", "schemas", "db", "api/app.py", "api/deps.py", "api/errors.py",
    "api/routes/campaigns.py", "api/routes/items.py", "api/routes/events.py",
    "api/routes/audit.py", "api/routes/health.py", "api/routes/blobs.py", "promokit",
    "campaigns", "approvals", "events", "audit", "webhooks", "channels/base.py",
    "channels/registry.py",
)  # fmt: skip


def test_no_a1_module_contains_a_stub() -> None:
    for relative in A1_MODULES:
        path = SRC / relative
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        assert files, relative
        for file in files:
            assert 'NotImplementedError("Phase A' not in file.read_text(), file


def test_every_architecture_file_exists() -> None:
    expected = [
        "config.py", "clock.py", "hashing.py", "observability.py", "auth.py", "admin.py",
        "worker.py", "schemas/__init__.py", "db/models.py", "db/session.py",
        "db/migrations/env.py", "api/app.py", "api/deps.py", "api/errors.py",
        "api/routes/campaigns.py", "api/routes/items.py", "api/routes/events.py",
        "api/routes/audit.py", "api/routes/health.py", "api/routes/blobs.py",
        "api/routes/schedule.py",
        "api/routes/connections.py", "api/routes/sales.py", "api/routes/proposals.py",
        "promokit/client.py", "campaigns/service.py", "campaigns/lifecycle.py",
        "approvals/service.py", "events/service.py", "audit/service.py",
        "webhooks/outbound.py", "scheduler/offsets.py", "scheduler/service.py",
        "publisher/pipeline.py", "channels/base.py", "channels/registry.py",
        "channels/fake.py", "channels/landing.py", "channels/email.py", "channels/x.py",
        "channels/instagram.py", "hosting/store.py", "hosting/landing.py",
        "hosting/poster.py", "hosting/expiry.py", "connections/crypto.py",
        "connections/service.py", "connections/oauth.py", "metrics/service.py",
        "agent/model.py", "agent/tools.py", "agent/prompt.py", "agent/runner.py",
        "agent/triggers.py", "proposals/service.py",
    ]  # fmt: skip
    missing = [path for path in expected if not (SRC / path).is_file()]
    assert missing == []
