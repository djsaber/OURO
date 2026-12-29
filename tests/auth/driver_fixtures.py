from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from ouro.auth.authorization import TaskAuthorizationAttempt
from ouro.auth.contracts import (
    AuthError,
    AuthModel,
    CredentialGrant,
    CredentialIdentity,
    CredentialRecord,
)
from ouro.auth.driver_contracts import (
    AuthDriver,
    AuthDriverDescriptor,
    AuthorizationAttempt,
    AuthorizationMethod,
    BrowserAuthorizationChallenge,
    DeviceAuthorizationChallenge,
    RequestAuthMaterial,
)

NOW = datetime(2026, 9, 16, tzinfo=UTC)


class BearerPayload(AuthModel):
    access: str
    refresh: str
    subject: str


class BrowserFixtureDriver:
    descriptor = AuthDriverDescriptor(
        driver_id="fixture-browser",
        label="Browser fixture",
        methods=(
            AuthorizationMethod(
                method_id="external-browser", kind="browser_callback", label="Use browser"
            ),
        ),
    )

    async def begin_authorization(self, method_id: str) -> AuthorizationAttempt:
        if method_id != "external-browser":
            raise AuthError("authorization_unsupported")

        async def authorize() -> CredentialGrant:
            return CredentialGrant(
                secret_payload={
                    "access": "fixture-access",
                    "refresh": "fixture-refresh",
                    "subject": "account-a",
                },
                expires_at=NOW + timedelta(hours=1),
                identity=CredentialIdentity(account_id="account-a"),
            )

        async def cleanup() -> None:
            pass

        return TaskAuthorizationAttempt(
            BrowserAuthorizationChallenge.model_validate(
                {
                    "authorization_url": "https://fixture.invalid/authorize",
                    "expires_at": NOW + timedelta(minutes=1),
                }
            ),
            authorize=authorize,
            cleanup=cleanup,
            clock=lambda: NOW,
        )

    async def refresh(self, record: CredentialRecord) -> CredentialGrant:
        payload = self._payload(record)
        return CredentialGrant(
            secret_payload={
                "access": "fixture-rotated",
                "refresh": payload.refresh,
                "subject": payload.subject,
            },
            expires_at=NOW + timedelta(hours=2),
            identity=record.identity,
        )

    def encode(self, record: CredentialRecord) -> RequestAuthMaterial:
        payload = self._payload(record)
        return RequestAuthMaterial(
            headers={"Authorization": f"Bearer {payload.access}"},
            account_scope=(payload.subject,),
        )

    @staticmethod
    def _payload(record: CredentialRecord) -> BearerPayload:
        try:
            return BearerPayload.model_validate(record.secret_payload)
        except ValidationError:
            raise AuthError("authentication_required") from None


class SessionPayload(AuthModel):
    ticket: str
    workspace: str


class SessionEnvelope(AuthModel):
    session: SessionPayload


class DeviceFixtureDriver:
    descriptor = AuthDriverDescriptor(
        driver_id="fixture-device",
        label="Device fixture",
        methods=(
            AuthorizationMethod(method_id="link-device", kind="device_code", label="Link device"),
        ),
    )
    refresh = None

    async def begin_authorization(self, method_id: str) -> AuthorizationAttempt:
        if method_id != "link-device":
            raise AuthError("authorization_unsupported")

        async def authorize() -> CredentialGrant:
            return CredentialGrant(
                secret_payload={
                    "session": {"ticket": "fixture-ticket", "workspace": "workspace-b"}
                },
                identity=CredentialIdentity(workspace_id="workspace-b"),
            )

        async def cleanup() -> None:
            pass

        return TaskAuthorizationAttempt(
            DeviceAuthorizationChallenge.model_validate(
                {
                    "verification_uri": "https://fixture.invalid/activate",
                    "user_code": "fixture-code",
                    "expires_at": NOW + timedelta(minutes=1),
                }
            ),
            authorize=authorize,
            cleanup=cleanup,
            clock=lambda: NOW,
        )

    def encode(self, record: CredentialRecord) -> RequestAuthMaterial:
        try:
            payload = SessionEnvelope.model_validate(record.secret_payload)
        except ValidationError:
            raise AuthError("authentication_required") from None
        return RequestAuthMaterial(
            headers={"X-Fixture-Session": payload.session.ticket},
            account_scope=(payload.session.workspace,),
        )


def drivers() -> tuple[AuthDriver, ...]:
    return BrowserFixtureDriver(), DeviceFixtureDriver()
