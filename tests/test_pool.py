import pytest
from imapclient import IMAPClient

from imap_mcp.config import Account
from imap_mcp.imap_pool import AccountPool, ImapUnavailable
from tests.conftest import IMAP_HOST, IMAP_PORT, PASSWORDS

pytestmark = pytest.mark.imap


def pool() -> AccountPool:
    return AccountPool(
        Account(
            id="info",
            label="info",
            host=IMAP_HOST,
            port=IMAP_PORT,
            username="info",
            password=PASSWORDS["info"],
            tls_verify=False,
        )
    )


def test_connection_is_reused():
    accounts = pool()
    with accounts.connection() as first:
        pass
    with accounts.connection() as second:
        assert second is first
    accounts.close_idle(force=True)


@pytest.mark.parametrize("error", [ConnectionResetError, IMAPClient.AbortError])
def test_lost_connection_is_reported_and_not_reused(error):
    accounts = pool()
    lent = []
    with pytest.raises(ImapUnavailable, match="'info' was lost"), accounts.connection() as conn:
        lent.append(conn)
        raise error("server detail")
    with accounts.connection() as second:
        assert second is not lent[0]
    accounts.close_idle(force=True)


def test_failed_login_closes_the_socket(monkeypatch):
    def login(self, username, password):
        raise IMAPClient.Error("rejected")

    closed = []
    shutdown = IMAPClient.shutdown
    monkeypatch.setattr(IMAPClient, "shutdown", lambda self: (closed.append(self), shutdown(self)))
    monkeypatch.setattr(IMAPClient, "login", login)
    accounts = pool()
    with pytest.raises(ImapUnavailable, match="Could not connect"), accounts.connection():
        pass
    assert len(closed) == 1
    assert accounts.login_status == "error"
