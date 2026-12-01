# SPDX-License-Identifier: FSL-1.1-ALv2
"""Shared lifecycle for credentials a vendor API creates and deletes as separate resources, so old and new overlap."""

from datetime import datetime
from uuid import uuid4

import httpx

from ...gate import Usage, UsageReading
from ...model import Location
from ...store import resolved_value
from ...secret import RotationError
from ...providers import mint_intent
from ...providers.base import Provider


class ParallelResource(Provider):
    importable = False
    abandon_revokes = True
    host: str
    collection: str
    name_field: str

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.http = httpx.Client(base_url=self.host, timeout=30)
        self.timeout_s = float(credential.provider.get("verify_timeout_s", 60))

    def admin(self):
        return resolved_value(
            self.ctx.store,
            Location.parse(self.credential.provider["admin"]["location"]),
        )

    def request(self, method, path, **kwargs):
        try:
            return self.http.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise RotationError(
                f"{self.credential.module} {method} request failed"
            ) from None

    def api(self, method, path, **kwargs):
        return self.request(
            method,
            path,
            headers={"Authorization": f"Bearer {self.admin().reveal()}"},
            **kwargs,
        )

    def rows(self, collection=None, **filters):
        collection = collection or self.collection
        rows, page = [], 1
        while True:
            response = self.api(
                "GET", collection, params={**filters, "page": page, "per_page": 100}
            )
            if response.status_code != 200:
                raise RotationError(f"list resources returned {response.status_code}")
            body = response.json()
            rows.extend(body["data"])
            if not (body.get("pagination") or {}).get("next"):
                return rows
            page += 1
            if page > 1000:
                raise RotationError("resource pagination did not terminate")

    def resource_path(self, resource_id):
        return f"{self.collection}/{resource_id}"

    def get(self, resource_id):
        response = self.api("GET", self.resource_path(resource_id))
        if response.status_code != 200:
            raise RotationError(f"read resource returned {response.status_code}")
        return self.response_resource(response)

    def prior_resource(self, resource_id):
        response = self.api("GET", self.resource_path(resource_id))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RotationError(f"read prior resource returned {response.status_code}")
        return self.response_resource(response)

    def delete(self, resource_id):
        response = self.api("DELETE", self.resource_path(resource_id))
        if response.status_code not in (204, 404):
            raise RotationError(f"delete resource returned {response.status_code}")
        if self.api("GET", self.resource_path(resource_id)).status_code != 404:
            raise RotationError("resource still exists after delete")

    def give_back_intent(self, handle):
        if handle.get("resource_id"):
            return super().give_back_intent(handle)
        matches = self.mint_matches(handle["mint_name"])
        if not matches:
            # Vendor lists can lag a create, so an empty one is no proof it created nothing.
            return False
        for row in matches:
            self.delete(row["id"])
        return True

    def mint_payload(self, payload, name):
        return {**payload, self.name_field: name}

    def mint_matches(self, name):
        return [
            r for r in self.rows() if self.attributes(r).get(self.name_field) == name
        ]

    def create(self, payload):
        name = f"{self.resource_prefix}rotation-{self.credential.id.replace('/', '-')}-{uuid4().hex}"
        mint_intent.record(self, mint_intent.INTENT, {"mint_name": name})
        response = self.api(
            "POST", self.collection, json=self.mint_payload(payload, name)
        )
        if response.status_code != 201:
            if response.status_code in mint_intent.NOTHING_CREATED:
                mint_intent.record(self, mint_intent.CLEANED, {"mint_name": name})
                raise RotationError(
                    f"create resource rejected with {response.status_code}; no resource created"
                )
            raise RotationError(
                f"create resource returned {response.status_code}; the next run gives back what it may have created"
            )
        row = self.response_resource(response)
        return row, {"resource_id": str(row["id"]), "mint_name": name}

    @staticmethod
    def response_resource(response):
        return response.json()["data"]

    @staticmethod
    def attributes(row):
        return row["attributes"]

    def plan(self, old):
        return [
            f"POST {self.host}{self.collection} creates an overlapping credential",
            "verify replacement, propagate through the store, refresh every consumer",
            f"DELETE old resource {old['resource_id']} only after pickup and soak gates",
        ]

    def abandon(self, minted):
        if minted.handle["resource_id"] == self.identify({})["resource_id"]:
            raise RotationError("refuse to abandon the current credential")
        self.delete(minted.handle["resource_id"])
        return ["deleted abandoned replacement"]

    def usage(self, old, since: datetime):
        response = self.api("GET", self.resource_path(old["resource_id"]))
        signal = {200: Usage.UNKNOWN, 404: Usage.UNUSED}.get(
            response.status_code, Usage.FAILED
        )
        return UsageReading(
            signal,
            since,
            [
                "no documented per-credential usage timestamp; complete pickup inventory required"
            ],
        )
