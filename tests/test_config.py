from app.core.config import settings


def test_google_allowlist_is_shut_when_empty(monkeypatch):
    """An empty list is a closed door, not an open one."""
    monkeypatch.setattr(settings, "GOOGLE_ALLOWED_EMAILS", [])

    assert settings.google_email_allowed("anyone@example.com") is False


def test_google_allowlist_matches_addresses_and_domains(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_ALLOWED_EMAILS", ["ana@example.com", "@lypta.ai"])

    assert settings.google_email_allowed("ANA@example.com") is True
    assert settings.google_email_allowed("luka@lypta.ai") is True
    assert settings.google_email_allowed("ana@other.com") is False
    # A domain entry must not match an address that merely ends the same way
    assert settings.google_email_allowed("ana@notlypta.ai") is False
