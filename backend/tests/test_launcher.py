import pytest

from launcher import get_api_port


def test_launcher_uses_default_port_when_unconfigured(monkeypatch):
    monkeypatch.delenv('NOVA_API_PORT', raising=False)
    assert get_api_port() == 8765


def test_launcher_accepts_isolated_api_port(monkeypatch):
    monkeypatch.setenv('NOVA_API_PORT', '18765')
    assert get_api_port() == 18765


@pytest.mark.parametrize('value', ['bad', '1', '65536'])
def test_launcher_rejects_invalid_api_port(monkeypatch, value):
    monkeypatch.setenv('NOVA_API_PORT', value)
    with pytest.raises(ValueError, match='NOVA_API_PORT must be a valid TCP port'):
        get_api_port()
