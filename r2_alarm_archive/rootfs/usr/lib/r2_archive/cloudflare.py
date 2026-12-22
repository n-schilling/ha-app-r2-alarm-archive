"""The Cloudflare API with a read-only account token: R2 usage of the whole
account (GraphQL Analytics) and the lifecycle and lock rules of the bucket."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypedDict

import aiohttp

API = "https://api.cloudflare.com/client/v4"

# From developers.cloudflare.com/r2/pricing; everything else (DeleteObject,
# AbortMultipartUpload, ...) is free
CLASS_A = frozenset(
    {
        "ListBuckets",
        "PutBucket",
        "ListObjects",
        "PutObject",
        "CopyObject",
        "CompleteMultipartUpload",
        "CreateMultipartUpload",
        "LifecycleStorageTierTransition",
        "ListMultipartUploads",
        "UploadPart",
        "UploadPartCopy",
        "ListParts",
        "PutBucketEncryption",
        "PutBucketCors",
        "PutBucketLifecycleConfiguration",
    }
)
CLASS_B = frozenset(
    {
        "HeadBucket",
        "HeadObject",
        "GetObject",
        "UsageSummary",
        "GetBucketEncryption",
        "GetBucketLocation",
        "GetBucketCors",
        "GetBucketLifecycleConfiguration",
    }
)

USAGE_QUERY = """
query R2Usage($account: string!, $monthStart: Time!, $dayStart: Time!, $end: Time!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      operations: r2OperationsAdaptiveGroups(
        limit: 10000, filter: {datetime_geq: $monthStart, datetime_leq: $end}) {
        sum { requests }
        dimensions { actionType bucketName }
      }
      storage: r2StorageAdaptiveGroups(
        limit: 10000, filter: {datetime_geq: $dayStart, datetime_leq: $end}) {
        max { payloadSize metadataSize }
        dimensions { bucketName }
      }
    }
  }
}
"""


# The JSON of the API, as far as the app reads it. Every key may be missing
class ApiError(TypedDict, total=False):
    message: str


class Dimensions(TypedDict, total=False):
    actionType: str
    bucketName: str


class RequestSum(TypedDict, total=False):
    requests: int


class StorageMax(TypedDict, total=False):
    payloadSize: int
    metadataSize: int


class OperationsGroup(TypedDict, total=False):
    sum: RequestSum | None
    dimensions: Dimensions | None


class StorageGroup(TypedDict, total=False):
    max: StorageMax | None
    dimensions: Dimensions | None


class AccountUsage(TypedDict, total=False):
    operations: list[OperationsGroup] | None
    storage: list[StorageGroup] | None


class Viewer(TypedDict, total=False):
    accounts: list[AccountUsage]


class UsageData(TypedDict, total=False):
    viewer: Viewer


class RuleConditions(TypedDict, total=False):
    prefix: str


class RuleAge(TypedDict, total=False):
    maxAge: int  # seconds


class DeleteTransition(TypedDict, total=False):
    condition: RuleAge | None


class LifecycleRule(TypedDict, total=False):
    enabled: bool
    conditions: RuleConditions | None
    deleteObjectsTransition: DeleteTransition | None


class LockCondition(TypedDict, total=False):
    type: str  # Age, Date or Indefinite
    maxAgeSeconds: int
    date: str


class LockRule(TypedDict, total=False):
    enabled: bool
    prefix: str
    condition: LockCondition | None


class Token(TypedDict, total=False):
    status: str
    expires_on: str | None


class UsageAnswer(TypedDict, total=False):
    data: UsageData | None
    errors: list[ApiError] | None


class Rules[Rule](TypedDict, total=False):
    rules: list[Rule] | None


class RulesAnswer[Rule](TypedDict, total=False):
    success: bool
    errors: list[ApiError]
    result: Rules[Rule] | None


class TokenAnswer(TypedDict, total=False):
    success: bool
    errors: list[ApiError]
    result: Token | None


class CloudflareError(Exception):
    """The API could not be reached, refused the token or answered with errors."""


@dataclass(frozen=True)
class Usage:
    """R2 usage of the whole account in the current month."""

    class_a: int
    class_b: int
    storage_bytes: int  # all buckets, highest value of the last 24 hours
    # The share of the archive's own bucket in the figures above
    bucket_class_a: int = 0
    bucket_class_b: int = 0
    bucket_storage_bytes: int = 0


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def bucket_names(bucket: str, jurisdiction: str) -> set[str]:
    """How GraphQL may name the bucket: a bucket with a jurisdiction carries it as prefix."""
    return {bucket} if jurisdiction == "default" else {bucket, f"{jurisdiction}_{bucket}"}


def parse_usage(data: UsageAnswer, own: AbstractSet[str] = frozenset()) -> Usage:
    try:
        account = (data["data"] or {})["viewer"]["accounts"][0]
    except (KeyError, IndexError, TypeError) as err:
        raise CloudflareError(f"no R2 usage in the answer: {data.get('errors') or data}") from err
    ops = {"a": 0, "b": 0, "own_a": 0, "own_b": 0}
    for group in account.get("operations") or []:
        dims = group.get("dimensions") or {}
        requests = int((group.get("sum") or {}).get("requests") or 0)
        kind = (
            "a"
            if dims.get("actionType") in CLASS_A
            else "b"
            if dims.get("actionType") in CLASS_B
            else None
        )
        if kind:
            ops[kind] += requests
            if dims.get("bucketName") in own:
                ops["own_" + kind] += requests
    storage = own_storage = 0
    for stored in account.get("storage") or []:
        size = int((stored.get("max") or {}).get("payloadSize") or 0) + int(
            (stored.get("max") or {}).get("metadataSize") or 0
        )
        storage += size
        if (stored.get("dimensions") or {}).get("bucketName") in own:
            own_storage += size
    return Usage(ops["a"], ops["b"], storage, ops["own_a"], ops["own_b"], own_storage)


def rules_of[Rule](what: str, answer: RulesAnswer[Rule]) -> list[Rule]:
    if not answer.get("success", False):
        raise CloudflareError(f"{what} rules: {answer.get('errors')}")
    return list((answer.get("result") or {}).get("rules") or [])


class Cloudflare:
    def __init__(
        self,
        http: aiohttp.ClientSession,
        token: str,
        account_id: str,
        bucket: str,
        jurisdiction: str,
        api: str = API,
    ) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {token}"}
        if jurisdiction != "default":
            self._headers["cf-r2-jurisdiction"] = jurisdiction
        self._account = account_id
        self._bucket = bucket
        self._jurisdiction = jurisdiction
        self._api = api
        self._timeout = aiohttp.ClientTimeout(total=30)

    async def _json(self, method: str, url: str, body: dict[str, object] | None = None) -> Any:
        """The JSON of an answer; what it holds depends on the request, the
        caller gives it its type."""
        try:
            async with self._http.request(
                method, url, headers=self._headers, timeout=self._timeout, json=body
            ) as resp:
                if resp.status in (401, 403):
                    raise CloudflareError(
                        f"api_token refused (HTTP {resp.status}); it needs "
                        "Account Analytics Read and Workers R2 Storage Read"
                    )
                if resp.status != 200:
                    raise CloudflareError(f"{url}: HTTP {resp.status}")
                return await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise CloudflareError(f"{url}: {err or type(err).__name__}") from err

    async def usage(self, now: datetime) -> Usage:
        """`now` in UTC: the month counts from the 1st, 00:00 UTC."""
        variables = {
            "account": self._account,
            "monthStart": month_start(now).isoformat(),
            "dayStart": (now - timedelta(days=1)).isoformat(),
            "end": now.isoformat(),
        }
        data: UsageAnswer = await self._json(
            "POST", f"{self._api}/graphql", body={"query": USAGE_QUERY, "variables": variables}
        )
        if errors := data.get("errors"):
            raise CloudflareError(f"GraphQL: {errors[0].get('message', errors)}")
        return parse_usage(data, bucket_names(self._bucket, self._jurisdiction))

    def _bucket_url(self, what: str) -> str:
        return f"{self._api}/accounts/{self._account}/r2/buckets/{self._bucket}/{what}"

    async def lifecycle_rules(self) -> list[LifecycleRule]:
        answer: RulesAnswer[LifecycleRule] = await self._json("GET", self._bucket_url("lifecycle"))
        return rules_of("lifecycle", answer)

    async def lock_rules(self) -> list[LockRule]:
        answer: RulesAnswer[LockRule] = await self._json("GET", self._bucket_url("lock"))
        return rules_of("lock", answer)

    async def token_expiry(self) -> datetime | None:
        """When api_token expires, None when it never does. Any token may
        verify itself: an account token at the account, a user token at the
        user."""
        for url in (
            f"{self._api}/accounts/{self._account}/tokens/verify",
            f"{self._api}/user/tokens/verify",
        ):
            try:
                async with self._http.get(
                    url, headers=self._headers, timeout=self._timeout
                ) as resp:
                    if resp.status in (400, 401, 403, 404):
                        continue
                    if resp.status != 200:
                        raise CloudflareError(f"{url}: HTTP {resp.status}")
                    data: TokenAnswer = await resp.json()
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                raise CloudflareError(f"{url}: {err or type(err).__name__}") from err
            result = data.get("result") or {}
            if not data.get("success", False) or result.get("status") != "active":
                raise CloudflareError(
                    f"api_token not active: {result.get('status') or data.get('errors')}"
                )
            expires = result.get("expires_on")
            if not expires:
                return None
            try:
                return datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
            except ValueError as err:
                raise CloudflareError(f"api_token: unreadable expires_on {expires!r}") from err
        raise CloudflareError("api_token could not be verified")
