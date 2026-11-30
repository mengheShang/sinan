"""Open the Executor's sealed tokens and turn them into access tokens.

Executor only (ADR 0021, decision 1). The write and calendar refresh tokens
were sealed by the API with the Executor's public key (app/sealing.py);
only the Opener built from SINAN_EXECUTOR_PRIVATE_KEY opens them, and only
here. Plaintext tokens exist only in memory, as SecretStr.

A token that is missing, does not open, or that Google refuses
(`invalid_grant`) flags its credential row (`needs_reauth`, migration 0011)
and raises ReauthRequiredError, so the owner sees "Needs reconnect" on the
Accounts page. Other failures raise OAuthError and change nothing, so a
later attempt can succeed.
"""

import uuid

from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.crypto import DecryptError
from app.db.models import Credential
from app.providers.oauth import OAuthClient, ReauthRequiredError
from app.sealing import Opener

SEALED = ("write", "calendar")


def flag(session: Session, account_id: uuid.UUID, purpose: str, code: str) -> None:
    """Mark the credential as needing the owner to authorize again."""
    stmt = (
        update(Credential)
        .where(Credential.account_id == account_id, Credential.purpose == purpose)
        .values(needs_reauth=True, last_error=code)
    )
    session.execute(stmt)
    session.commit()


class SealedTokens:
    def __init__(self, session: Session, opener: Opener, client: OAuthClient) -> None:
        self._session = session
        self._opener = opener
        self._client = client

    def access_token(self, account_id: uuid.UUID, purpose: str) -> SecretStr:
        if purpose not in SEALED:
            raise ValueError("the Executor uses only write and calendar tokens")
        query = select(Credential.ciphertext, Credential.needs_reauth).where(
            Credential.account_id == account_id, Credential.purpose == purpose
        )
        row = self._session.execute(query).first()
        if row is None:
            raise ReauthRequiredError("no_credential")
        if row.needs_reauth:
            raise ReauthRequiredError("needs_reauth")
        try:
            refresh = self._opener.open(row.ciphertext, account_id, purpose)
        except DecryptError:
            flag(self._session, account_id, purpose, "open_failed")
            raise ReauthRequiredError("open_failed") from None
        try:
            return self._client.refresh(SecretStr(refresh))
        except ReauthRequiredError:
            flag(self._session, account_id, purpose, "invalid_grant")
            raise
