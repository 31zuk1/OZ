"""Unit coverage for separated S3 administrator and application credentials."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

import oz.storage.s3 as s3_module
import oz.storage.seaweed_iam as iam_module
from oz.config import S3AdminSettings, Settings
from oz.storage.s3 import S3BlobStorage
from oz.storage.seaweed_iam import (
    SeaweedIAMProvisioner,
    SeaweedIAMProvisioningError,
    application_policy,
)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+psycopg://oz:password@127.0.0.1:5432/oz",
        "s3_endpoint_url": "http://127.0.0.1:8333",
        "s3_access_key_id": "OZAPPLICATIONACCESSKEY",
        "s3_secret_access_key": "application-secret-key",
        "s3_iam_provisioning_mode": "seaweedfs",
        "s3_application_user": "oz-application",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_admin_settings(**overrides: Any) -> S3AdminSettings:
    values: dict[str, Any] = {
        "s3_admin_access_key_id": "administrator-access-key",
        "s3_admin_secret_access_key": "administrator-secret-key",
    }
    values.update(overrides)
    return S3AdminSettings(_env_file=None, **values)


def client_error(code: str, operation: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": f"test {code}"}},
        operation,
    )


class FakeIAMClient:
    def __init__(
        self,
        settings: Settings,
        *,
        policy_exists: bool = False,
        stored_policy: object | None = None,
    ) -> None:
        self.settings = settings
        self.policy_exists = policy_exists
        self.stored_policy = stored_policy or application_policy(settings)
        self.attached: list[dict[str, Any]] = []
        self.detached: list[dict[str, Any]] = []
        self.inline_policy_calls: list[dict[str, Any]] = []

    def create_user(self, **_request: Any) -> None:
        raise client_error("EntityAlreadyExists", "CreateUser")

    def list_access_keys(self, **_request: Any) -> dict[str, Any]:
        return {
            "AccessKeyMetadata": [
                {"AccessKeyId": self.settings.s3_access_key_id},
            ]
        }

    def create_policy(self, **request: Any) -> dict[str, Any]:
        if self.policy_exists:
            raise client_error("EntityAlreadyExists", "CreatePolicy")
        assert iam_module._canonical_policy(
            json.loads(request["PolicyDocument"])
        ) == iam_module._canonical_policy(application_policy(self.settings))
        return {"Policy": {"Arn": "arn:aws:iam:::policy/oz-kernel-data-plane-v2"}}

    def get_policy_version(self, **_request: Any) -> dict[str, Any]:
        document = self.stored_policy
        if isinstance(document, dict):
            document = quote(json.dumps(document, separators=(",", ":"), sort_keys=True))
        return {"PolicyVersion": {"Document": document}}

    def attach_user_policy(self, **request: Any) -> None:
        self.attached.append(request)

    def detach_user_policy(self, **request: Any) -> None:
        self.detached.append(request)

    def put_user_policy(self, **request: Any) -> None:
        self.inline_policy_calls.append(request)


def test_application_policy_is_raw_data_plane_only_and_explicitly_denies_mutation() -> None:
    settings = make_settings()

    policy = application_policy(settings)
    statements = {statement["Sid"]: statement for statement in policy["Statement"]}

    assert all(
        "s3:ListAllMyBuckets" not in statement["Action"] for statement in policy["Statement"]
    )
    assert statements["ReadAndConditionallyCreateRawObjects"]["Action"] == [
        "s3:GetObject",
        "s3:PutObject",
    ]
    assert statements["DenyRawDeletion"]["Effect"] == "Deny"
    assert statements["DenyRawDeletion"]["Action"] == [
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
    ]
    assert statements["DenyBucketMutation"]["Effect"] == "Deny"
    assert "s3:PutBucketPolicy" in statements["DenyBucketMutation"]["Action"]
    raw_resources = statements["ReadAndConditionallyCreateRawObjects"]["Resource"]
    assert f"arn:aws:s3:::{settings.s3_bucket_public_raw}/*" in raw_resources
    assert f"arn:aws:s3:::{settings.s3_bucket_restricted_raw}/*" in raw_resources
    assert f"arn:aws:s3:::{settings.s3_bucket_derived}/*" not in raw_resources


def test_provisioner_attaches_managed_policy_without_lossy_inline_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings()
    fake = FakeIAMClient(settings)
    monkeypatch.setattr(iam_module, "_build_iam_client", lambda *_args: fake)

    provisioner = SeaweedIAMProvisioner(settings, make_admin_settings())
    provisioner.provision()

    assert fake.attached == [
        {
            "UserName": settings.s3_application_user,
            "PolicyArn": "arn:aws:iam:::policy/oz-kernel-data-plane-v2",
        }
    ]
    assert fake.detached == [
        {
            "UserName": settings.s3_application_user,
            "PolicyArn": "arn:aws:iam:::policy/oz-kernel-data-plane-v1",
        }
    ]
    assert fake.inline_policy_calls == []


def test_provisioner_accepts_existing_exact_url_encoded_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings()
    fake = FakeIAMClient(settings, policy_exists=True)
    monkeypatch.setattr(iam_module, "_build_iam_client", lambda *_args: fake)

    SeaweedIAMProvisioner(settings, make_admin_settings()).provision()

    assert len(fake.attached) == 1


def test_policy_comparison_normalizes_iam_singleton_scalar_fields() -> None:
    scalar = {
        "Version": "2012-10-17",
        "Statement": {
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": "*",
        },
    }
    list_form = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": ["*"],
            }
        ],
    }

    assert iam_module._canonical_policy(scalar) == iam_module._canonical_policy(list_form)


def test_provisioner_fails_closed_when_existing_managed_policy_drifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings()
    fake = FakeIAMClient(
        settings,
        policy_exists=True,
        stored_policy={"Version": "2012-10-17", "Statement": []},
    )
    monkeypatch.setattr(iam_module, "_build_iam_client", lambda *_args: fake)

    with pytest.raises(SeaweedIAMProvisioningError, match="differs"):
        SeaweedIAMProvisioner(settings, make_admin_settings()).provision()

    assert fake.attached == []


def test_provisioner_rejects_shared_admin_and_application_access_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_client(*_args: object) -> None:
        raise AssertionError("client must not be constructed for shared credentials")

    monkeypatch.setattr(iam_module, "_build_iam_client", unexpected_client)
    settings = make_settings(s3_access_key_id="shared-access-key")
    admin = make_admin_settings(s3_admin_access_key_id="shared-access-key")

    with pytest.raises(ValueError, match="must be distinct"):
        SeaweedIAMProvisioner(settings, admin)


@pytest.mark.parametrize(
    "access_key",
    ["abc", "application-access-key", "app/key", "app key", "app-key-秘密"],
)
def test_provisioner_rejects_access_keys_seaweedfs_cannot_persist(
    monkeypatch: pytest.MonkeyPatch,
    access_key: str,
) -> None:
    monkeypatch.setattr(
        iam_module,
        "_build_iam_client",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must fail before client creation")),
    )

    with pytest.raises(ValueError, match="ASCII alphanumeric"):
        SeaweedIAMProvisioner(make_settings(s3_access_key_id=access_key), make_admin_settings())


def test_provisioner_rejects_secret_length_seaweedfs_cannot_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        iam_module,
        "_build_iam_client",
        lambda *_args: (_ for _ in ()).throw(AssertionError("must fail before client creation")),
    )

    with pytest.raises(ValueError, match="8 to 128"):
        SeaweedIAMProvisioner(
            make_settings(s3_secret_access_key="short"),
            make_admin_settings(),
        )


def test_admin_credentials_are_required_and_hidden_from_representation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "S3_ADMIN_ACCESS_KEY_ID",
        "s3_admin_access_key_id",
        "S3_ADMIN_SECRET_ACCESS_KEY",
        "s3_admin_secret_access_key",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError):
        S3AdminSettings(_env_file=None)

    admin = make_admin_settings(
        s3_admin_access_key_id="admin-key-not-for-repr",
        s3_admin_secret_access_key="admin-secret-not-for-repr",
    )
    rendered = repr(admin)
    assert "admin-key-not-for-repr" not in rendered
    assert "admin-secret-not-for-repr" not in rendered


def test_admin_storage_factory_selects_only_admin_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    fake_client = object()

    def build_client(
        _settings: Settings,
        *,
        access_key_id: str,
        secret_access_key: str,
    ) -> object:
        calls.append((access_key_id, secret_access_key))
        return fake_client

    monkeypatch.setattr(s3_module, "_build_s3_client", build_client)
    settings = make_settings()
    admin = make_admin_settings()

    S3BlobStorage.for_admin(settings, admin)

    assert calls == [
        (
            admin.s3_admin_access_key_id,
            admin.s3_admin_secret_access_key.get_secret_value(),
        )
    ]
