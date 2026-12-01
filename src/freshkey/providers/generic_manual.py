# SPDX-License-Identifier: FSL-1.1-ALv2
"""Dashboard-only providers: the operator follows a checklist; the engine handles the store, the gate and the record."""

import string
from collections.abc import Iterator
from datetime import datetime, timedelta

import httpx

from ..gate import Usage, UsageReading
from ..model import Location, SecretRecord
from ..secret import RotationError, Secret
from ..store import resolved_value
from .base import DisableThenDelete, Minted, Provider, require_https

PERSON_ATTESTED = "person-attested, not checked at the vendor"


class GenericManual(DisableThenDelete, Provider):
    """With `keys`, the credential is several values (a key id and its secret) read from the clipboard one key at a time."""

    needs_operator = True
    disabled_action = "manual-key-disabled"
    disabled_word = "disabled"
    disable_verb = "disabled"

    @property
    def disable_soak(self):
        minutes = self.credential.provider.get("post_disable_soak_minutes", 10)
        if type(minutes) is not int or not 10 <= minutes <= 18 * 60:
            raise RotationError("post_disable_soak_minutes must be 10 to 1080")
        return timedelta(minutes=minutes)

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.keys = list(credential.provider.get("keys") or [])
        self.http = httpx.Client(timeout=30)

    def rotated_keys(self) -> set[str] | None:
        return set(self.keys) or None

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        if self.keys:
            self.require_one_value_per_key(values)
        else:
            super().require_one_value(values)

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        if not self.keys:
            return super().identify(current)
        missing = [
            str(folder.with_key(key))
            for folder in sorted({loc.folder for loc in current})
            for key in self.keys
            if folder.with_key(key) not in current
        ]
        if missing:
            raise RotationError(
                f"{self.credential.id}: {', '.join(missing)} missing or a reference; every folder needs every key as a literal"
            )
        return {
            "value_fps": sorted({record.value.fp for record in current.values()}),
            "key_fps": {
                loc.key: record.value.fp for loc, record in sorted(current.items())
            },
        }

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        if not self.keys:
            return super().infisical_values(minted, current)
        return {location: minted.values[location.key] for location in current}

    def _checklist(self, phase: str) -> list[str]:
        steps = (self.credential.provider.get("steps") or {}).get(phase) or []
        if self.credential.runbook:
            steps = [*steps, f"runbook: {self.credential.runbook}"]
        return steps

    def plan(self, old: dict) -> list[str]:
        mint = [f"mint: {step}" for step in self._checklist("mint")] or [
            "mint: create a second key in the provider dashboard"
        ]
        verify = [f"verify: GET {check['url']} returns 200" for check in self._checks()]
        if self._unchecked_keys():
            verify.append(f"verify (operator): {self.credential.verify}")
        return [*mint, *verify]

    def mint(self, old: dict) -> Minted:
        for step in self._checklist("mint"):
            self.ctx.out(f"  - {step}")
        if not self.keys:
            self.ctx.operator.wait(
                "Create the new key in the dashboard and copy it to the clipboard (never paste it here)."
            )
            token = self.ctx.operator.read_clipboard()
            if token.fp in old["value_fps"]:
                raise RotationError("clipboard holds the current value, not a new one")
            return Minted({"token": token}, {"token_fp": token.fp})
        values = {}
        for key in self.keys:
            self.ctx.operator.wait(
                f"Copy the new {key} to the clipboard (never paste it here)."
            )
            value = self.ctx.operator.read_clipboard()
            if value.fp == old["key_fps"].get(key) or value.fp in {
                v.fp for v in values.values()
            }:
                self.ctx.operator.clear_clipboard()
                raise RotationError(
                    f"clipboard holds the current {key} or a value already read, not the new {key}"
                )
            values[key] = value
        return Minted(values, {"key_fps": {k: v.fp for k, v in values.items()}})

    def _checks(self) -> list[dict]:
        checks = self.credential.provider.get("verify_http") or []
        return checks if isinstance(checks, list) else [checks]

    @staticmethod
    def _named(check: dict) -> set[str]:
        templates = [
            check["url"],
            *(check.get("headers") or {}).values(),
            *(check.get("basic_auth") or []),
        ]
        return {
            field
            for template in templates
            for _, field, _, _ in string.Formatter().parse(template)
            if field
        }

    def _unchecked_keys(self) -> set[str]:
        """Rotated keys no HTTP check names; the operator confirms the entry's `verify` for them."""
        named = {field for check in self._checks() for field in self._named(check)}
        if self.keys:
            return set(self.keys) - named
        rotated = {loc.key for loc in self.credential.locations}
        return set() if rotated & named else rotated

    def _new_values(self, minted: Minted) -> dict[str, Secret]:
        if self.keys:
            return dict(minted.values)
        return {loc.key: minted.values["token"] for loc in self.credential.locations}

    def _fill(self, template: str, env: str, new: dict[str, Secret]) -> str:
        folder = next(loc.folder for loc in self.credential.locations if loc.env == env)
        resolved = {}
        for _, field, _, _ in string.Formatter().parse(template):
            if field and field not in resolved:
                value = new.get(field) or resolved_value(
                    self.ctx.store, folder.with_key(field)
                )
                resolved[field] = value.reveal()
        return template.format(**resolved)

    def _statuses(self, check: dict, values: dict[str, Secret]) -> Iterator[tuple[str, int]]:
        envs = {loc.env for loc in self.credential.locations}
        for env in sorted(envs & set(check.get("envs") or envs)):
            headers = {
                name: self._fill(template, env, values)
                for name, template in (check.get("headers") or {}).items()
            }
            auth = (
                tuple(self._fill(t, env, values) for t in check["basic_auth"])
                if check.get("basic_auth")
                else None
            )
            url = self._fill(check["url"], env, values)
            require_https(url, f"{self.credential.id}: verify_http url {check['url']}")
            yield env, self.http.get(url, headers=headers, auth=auth).status_code

    def _verify_http(self, check: dict, new: dict[str, Secret]) -> list[str]:
        lines = []
        for env, status in self._statuses(check, new):
            if status != 200:
                raise RotationError(
                    f"{env}: GET {check['url']} with the new value returned {status}"
                )
            lines.append(f"{env}: GET {check['url']} 200")
        return lines

    def verify(self, minted: Minted) -> list[str]:
        new = self._new_values(minted)
        lines = [
            line for check in self._checks() for line in self._verify_http(check, new)
        ]
        unchecked = self._unchecked_keys()
        if unchecked:
            self.ctx.out(
                f"Verify the new {', '.join(sorted(unchecked))}: {self.credential.verify}"
            )
            if not self.ctx.operator.confirm("Did the new key pass that check?"):
                raise RotationError("operator did not confirm the new key works")
            lines.append(f"operator confirmed {', '.join(sorted(unchecked))}")
        return lines

    def abandon(self, minted: Minted) -> list[str]:
        return ["delete the unwritten key in the dashboard"]

    def cleanup(self, minted: Minted) -> list[str]:
        self.ctx.operator.clear_clipboard()
        return ["clipboard cleared"]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        if not self.ctx.interactive:
            return UsageReading(Usage.UNKNOWN, since, ["no operator to answer"])
        answer = (
            self.ctx.ask_input(
                f"Does the dashboard show no use of the old key since {since:%Y-%m-%d %H:%M} UTC? "
                "[y = no use, n = in use, u = the dashboard has no usage data] "
            )
            .strip()
            .lower()
        )
        signal = {"y": Usage.UNUSED, "u": Usage.UNKNOWN}.get(answer, Usage.IN_USE)
        return UsageReading(signal, since, [f"operator answer: {signal.value}"])

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        fps = sorted({v.fp for v in prior_values.values()})
        for step in self._checklist("revoke"):
            self.ctx.out(f"  - {step}")
        if self.credential.provider.get("revoke_per_key"):
            self.require_one_value_per_key(prior_values)
            key_fps = {loc.key: value.fp for loc, value in prior_values.items()}
            if not self.keys or set(key_fps) != set(self.keys):
                raise RotationError("per-key retirement requires pinned prior values for every rotated key")
            soak = self.disable_soak

            def confirm(key, phase, question):
                if not self.ctx.operator.confirm(
                    f"{question} for {key} (pinned value fp {key_fps[key]})?"
                ):
                    raise RotationError(f"operator did not confirm {phase} for {key}; keep retirement pending")

            def disable(key):
                confirm(key, "identity", "Recorded separate old/new credential identity evidence per the runbook")
                confirm(key, "disable-health", "Disabled the exact old credential and verified its replacement and every affected reader's health")

            def delete(key):
                confirm(key, "identity-health", "Matched the exact disabled old row to the pinned identity and rechecked replacement and every affected reader's health")
                confirm(key, "delete-health", "Deleted the exact old credential, verified its absence and rechecked replacement and every affected reader's health")

            ids = {key: f"{key}:{key_fps[key]}" for key in self.keys}
            rollback = "re-enable the exact old dashboard row and restore pinned store/cache versions per the runbook"
            # Combined generations need every client reversible until all disable stages pass.
            for key, key_id in ids.items():
                if self.disabled_at(key_id) is None:
                    return self.disable_then_delete(key_id, True, lambda: disable(key), lambda: None, rollback)
            for key_id in ids.values():
                if self.ctx.now() - self.disabled_at(key_id) < soak:
                    raise RotationError(f"post-disable soak not over; keep retirement pending until {self._delete_due(self.disabled_at(key_id))}")
            evidence = []
            for key, key_id in ids.items():
                since = self.disabled_at(key_id)
                continuous = self.ctx.operator.confirm(f"Has the exact old {key} fp {key_fps[key]} remained disabled continuously since {since.isoformat()}?")
                if not continuous:
                    return self.disable_then_delete(key_id, True, lambda: disable(key), lambda: None, rollback)
                evidence += self.disable_then_delete(key_id, False, lambda: None, lambda: delete(key), rollback)
            return [f"{PERSON_ATTESTED}: {line}" for line in evidence]
        if not self.ctx.operator.confirm(
            f"Deleted the old key (fp {', '.join(fps)}) in the dashboard?"
        ):
            raise RotationError("operator did not confirm the revoke")
        return [f"{PERSON_ATTESTED}: revoked fp {', '.join(fps)} in the dashboard"]
