"""Least-privilege application identity provisioning for local SeaweedFS.

SeaweedFS 4.41 exposes an AWS-compatible embedded IAM API on its S3 endpoint.
This module is used only by ``oz storage init``; data-plane commands never
construct an IAM client or load the administrator credential.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, cast
from urllib.parse import unquote, urlencode
from xml.etree import ElementTree

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError

from oz.config import S3AdminSettings, Settings

_IAM_API_VERSION = "2010-05-08"
_APPLICATION_POLICY_NAME = "oz-kernel-data-plane-v2"
_SUPERSEDED_POLICY_NAMES = ("oz-kernel-data-plane-v1",)


class SeaweedIAMProvisioningError(RuntimeError):
    """Raised when SeaweedFS cannot converge on the configured application identity."""


class SeaweedIAMProvisioner:
    """Idempotently provision a non-destructive SeaweedFS data-plane identity."""

    def __init__(self, settings: Settings, admin_settings: S3AdminSettings) -> None:
        if settings.s3_access_key_id == admin_settings.s3_admin_access_key_id:
            raise ValueError("S3 application and administrator access keys must be distinct")
        _validate_caller_supplied_credentials(settings)
        self._settings = settings
        self._admin = admin_settings
        self._iam = _build_iam_client(settings, admin_settings)

    def provision(self) -> None:
        """Create the user/key and attach the exact managed data-plane policy."""

        self._ensure_user()
        self._ensure_application_access_key()
        policy_arn = self._ensure_managed_policy()
        self._iam.attach_user_policy(
            UserName=self._settings.s3_application_user,
            PolicyArn=policy_arn,
        )
        self._detach_superseded_policies()

    def _detach_superseded_policies(self) -> None:
        """Remove older OZ policy attachments without deleting policy records."""

        for policy_name in _SUPERSEDED_POLICY_NAMES:
            try:
                self._iam.detach_user_policy(
                    UserName=self._settings.s3_application_user,
                    PolicyArn=_managed_policy_arn(policy_name),
                )
            except ClientError as exc:
                if _error_code(exc) not in {"NoSuchEntity", "NoSuchEntityException"}:
                    raise

    def _ensure_user(self) -> None:
        try:
            self._iam.create_user(UserName=self._settings.s3_application_user)
        except ClientError as exc:
            if _error_code(exc) != "EntityAlreadyExists":
                raise

    def _ensure_application_access_key(self) -> None:
        if self._application_access_key_exists():
            return
        response = self._post_iam_action(
            {
                "Action": "CreateAccessKey",
                "Version": _IAM_API_VERSION,
                "UserName": self._settings.s3_application_user,
                # SeaweedFS 4.41 intentionally extends CreateAccessKey with
                # caller-supplied credentials. This keeps secrets operator-owned.
                "AccessKeyId": self._settings.s3_access_key_id,
                "SecretAccessKey": self._settings.s3_secret_access_key.get_secret_value(),
            }
        )
        if response.status_code < 400:
            return
        error_code = _xml_value(response.content, "Code")
        if error_code == "EntityAlreadyExists" and self._application_access_key_exists():
            return
        raise SeaweedIAMProvisioningError(
            f"SeaweedFS CreateAccessKey failed with {error_code or response.status_code}"
        )

    def _application_access_key_exists(self) -> bool:
        response = self._iam.list_access_keys(UserName=self._settings.s3_application_user)
        return any(
            item.get("AccessKeyId") == self._settings.s3_access_key_id
            for item in response.get("AccessKeyMetadata", [])
        )

    def _ensure_managed_policy(self) -> str:
        """Create the exact managed policy or verify the existing one.

        SeaweedFS inline policies are projected to coarse legacy actions. In
        particular, both PutObject and DeleteObject collapse to ``Write``.
        Attaching a managed policy selects the advanced policy engine and keeps
        those permissions distinct.
        """

        desired = application_policy(self._settings)
        serialized = _canonical_policy(desired)
        policy_arn = _managed_policy_arn(_APPLICATION_POLICY_NAME)
        try:
            response = self._iam.create_policy(
                PolicyName=_APPLICATION_POLICY_NAME,
                PolicyDocument=serialized,
            )
        except ClientError as exc:
            if _error_code(exc) != "EntityAlreadyExists":
                raise
        else:
            returned_arn = response.get("Policy", {}).get("Arn")
            if isinstance(returned_arn, str) and returned_arn:
                policy_arn = returned_arn

        version = self._iam.get_policy_version(
            PolicyArn=policy_arn,
            VersionId="v1",
        )
        stored = version.get("PolicyVersion", {}).get("Document")
        if _canonical_policy(_parse_policy_document(stored)) != serialized:
            raise SeaweedIAMProvisioningError(
                "existing SeaweedFS application policy differs from the expected policy"
            )
        return policy_arn

    def _post_iam_action(self, form: dict[str, str]) -> httpx.Response:
        body = urlencode(form)
        request = AWSRequest(
            method="POST",
            url=f"{self._settings.s3_endpoint_url}/",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        SigV4Auth(
            Credentials(
                access_key=self._admin.s3_admin_access_key_id,
                secret_key=self._admin.s3_admin_secret_access_key.get_secret_value(),
            ),
            "iam",
            self._settings.s3_region,
        ).add_auth(request)
        with httpx.Client(
            timeout=self._settings.oz_http_timeout_seconds,
            trust_env=False,
        ) as client:
            return client.post(
                str(request.url),
                content=body,
                headers=dict(request.headers.items()),
            )


def application_policy(settings: Settings) -> dict[str, Any]:
    """Return the exact SeaweedFS/AWS-style policy for the application key."""

    bucket_arns = [f"arn:aws:s3:::{bucket}" for bucket in settings.required_buckets]
    raw_object_arns = [
        f"arn:aws:s3:::{bucket}/*"
        for bucket in (
            settings.s3_bucket_public_raw,
            settings.s3_bucket_restricted_raw,
        )
    ]
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InspectConfiguredBuckets",
                "Effect": "Allow",
                "Action": ["s3:GetBucketLocation", "s3:ListBucket"],
                "Resource": bucket_arns,
            },
            {
                "Sid": "ReadAndConditionallyCreateRawObjects",
                "Effect": "Allow",
                # The policy grants PutObject. S3BlobStorage additionally sends
                # If-None-Match: * on every write and exposes no overwrite API.
                "Action": ["s3:GetObject", "s3:PutObject"],
                "Resource": raw_object_arns,
            },
            {
                "Sid": "DenyRawDeletion",
                "Effect": "Deny",
                "Action": ["s3:DeleteObject", "s3:DeleteObjectVersion"],
                "Resource": raw_object_arns,
            },
            {
                "Sid": "DenyBucketMutation",
                "Effect": "Deny",
                "Action": [
                    "s3:DeleteBucket",
                    "s3:DeleteBucketPolicy",
                    "s3:PutBucketPolicy",
                ],
                "Resource": bucket_arns,
            },
        ],
    }


def _validate_caller_supplied_credentials(settings: Settings) -> None:
    """Fail before mutation when credentials violate SeaweedFS 4.41 rules."""

    access_key = settings.s3_access_key_id
    if not (4 <= len(access_key) <= 128 and access_key.isascii() and access_key.isalnum()):
        raise ValueError(
            "SeaweedFS application access key must be 4 to 128 ASCII alphanumeric characters"
        )
    secret_length = len(settings.s3_secret_access_key.get_secret_value())
    if not 8 <= secret_length <= 128:
        raise ValueError("SeaweedFS application secret key must be 8 to 128 characters")


def _managed_policy_arn(policy_name: str) -> str:
    # SeaweedFS 4.41's embedded IAM uses this documented AWS-compatible shape.
    return f"arn:aws:iam:::policy/{policy_name}"


def _parse_policy_document(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    if isinstance(value, str):
        try:
            parsed = json.loads(unquote(value))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SeaweedIAMProvisioningError(
                "SeaweedFS returned an unreadable application policy"
            ) from exc
        if isinstance(parsed, dict):
            return cast(dict[str, Any], parsed)
    raise SeaweedIAMProvisioningError("SeaweedFS returned an unreadable application policy")


def _canonical_policy(policy: dict[str, Any]) -> str:
    """Canonicalize IAM's scalar-or-list fields before drift comparison."""

    normalized = deepcopy(policy)
    statements = normalized.get("Statement")
    if isinstance(statements, dict):
        statements = [statements]
        normalized["Statement"] = statements
    if isinstance(statements, list):
        for statement in statements:
            if not isinstance(statement, dict):
                continue
            for key in ("Action", "NotAction", "Resource", "NotResource"):
                value = statement.get(key)
                if isinstance(value, str):
                    statement[key] = [value]
                elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                    statement[key] = sorted(value)
        statements.sort(
            key=lambda statement: json.dumps(statement, separators=(",", ":"), sort_keys=True)
        )
    return json.dumps(normalized, separators=(",", ":"), sort_keys=True)


def _build_iam_client(
    settings: Settings,
    admin_settings: S3AdminSettings,
) -> BaseClient:
    return cast(
        BaseClient,
        boto3.client(
            "iam",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=admin_settings.s3_admin_access_key_id,
            aws_secret_access_key=(admin_settings.s3_admin_secret_access_key.get_secret_value()),
            config=Config(
                signature_version="v4",
                retries={"max_attempts": 4, "mode": "standard"},
                connect_timeout=min(settings.oz_http_timeout_seconds, 60),
                read_timeout=settings.oz_http_timeout_seconds,
            ),
        ),
    )


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _xml_value(payload: bytes, name: str) -> str | None:
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError:
        return None
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == name:
            return element.text
    return None
