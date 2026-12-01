# SPDX-License-Identifier: FSL-1.1-ALv2
"""Two Heroku Postgres custom credentials used in turn: the idle one gets a fresh password from Heroku, consumers move
to it, and the one they left gets another fresh password that nobody holds. The default owner stays for migrations.

https://devcenter.heroku.com/articles/heroku-postgresql-credentials (create, rotate, attach, destroy; custom
credentials start with CONNECT only and need explicit grants; production plans only)
Heroku documents these through the CLI and Dashboard only, so the engine drives the CLI.
"""

import re
from datetime import datetime
from urllib.parse import unquote, urlsplit

import psycopg

from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...providers.base import Minted, Provider, retry_until
from ...providers.postgres_ab import ROLE_NAME, run_tx, with_credentials
from ...secret import RotationError, Secret, shown
from ...store import resolved_value
from .heroku_authorization import heroku

URL = re.compile(r"postgres(?:ql)?://\S+")


class HerokuPgCredential(Provider):
    importable = False

    @classmethod
    def permissions(cls, credential, reg):
        engine = credential.provider
        granted = super().permissions(credential, reg)
        granted.only_keys(
            {
                engine.get("user_key", "DB_USER"),
                engine.get("password_key", "DB_PASSWORD"),
            }
        )
        granted.clis.add("heroku")
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        missing = [k for k in ("app", "credentials", "admin", "heroku_token") if k not in engine]
        if missing:
            raise RotationError(
                f"{credential.id}: heroku_pg_credential needs provider.{', provider.'.join(missing)}"
            )
        self.app = engine["app"]
        self.database = engine.get("database", "DATABASE")
        self.names = tuple(engine["credentials"])
        if len(self.names) != 2 or self.names[0] == self.names[1] or not all(
            ROLE_NAME.match(n) for n in self.names
        ):
            raise RotationError("heroku_pg_credential needs two distinct plain credential names")
        admin = engine["admin"]
        if not isinstance(admin, dict) or "location" not in admin:
            raise RotationError("admin needs `location: env:/path:KEY` of an owner URL")
        self.admin = Location.parse(admin["location"])
        self.token_location = Location.parse(engine["heroku_token"])
        self.user_key = engine.get("user_key", "DB_USER")
        self.password_key = engine.get("password_key", "DB_PASSWORD")
        self.verify_sql = engine.get("verify_sql")
        self.verify_timeout = float(engine.get("verify_timeout_s", 300))
        self.samples = int(engine.get("activity_samples", 3))

    def rotated_keys(self) -> set[str] | None:
        return {self.user_key, self.password_key}

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        self.require_one_value_per_key(values)

    def _cli(self, *args: str) -> str:
        token = resolved_value(self.ctx.store, self.token_location)
        return heroku(*args, token=token)

    def _url(self, name: str) -> Secret:
        out = self._cli("pg:credentials:url", self.database, "-a", self.app, "--name", name)
        found = URL.findall(out)
        if len(found) != 1:
            raise RotationError(f"pg:credentials:url --name {name} printed {len(found)} connection URLs, not one")
        return Secret(found[0])

    def _state(self, name: str) -> str | None:
        listing = self._cli("pg:credentials", self.database, "-a", self.app)
        found = re.search(rf"^\s*{re.escape(name)}\s+(\S+)", listing, re.MULTILINE)
        return found.group(1) if found else None

    def _settled_url(self, name: str, superseded: Secret) -> Secret:
        # Rotate returns while Heroku is still replacing the password, up to about 2 minutes: a URL read before the
        # credential is active logs in at first, then dies.
        def changed() -> Secret | None:
            if self._state(name) != "active":
                return None
            url = self._url(name)
            return None if url.reveal() == superseded.reveal() else url

        url = retry_until(self.verify_timeout, changed, lambda found: found is not None)
        if url is None:
            raise RotationError(f"{name} did not settle on a new password in {self.verify_timeout:.0f}s")
        return url

    @staticmethod
    def _user(url: Secret) -> str:
        return unquote(urlsplit(url.reveal()).username or "")

    def _connect(self, url: Secret) -> psycopg.Connection:
        return psycopg.connect(url.reveal(), autocommit=True, connect_timeout=10, sslmode="require")

    def _sessions(self, user: str) -> int:
        with self._connect(resolved_value(self.ctx.store, self.admin)) as conn:
            counts = [
                run_tx(conn, [("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (user,))], read_only=True)[0][0]
                for _ in range(self.samples)
            ]
        return max(counts)

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        users = {r.value.reveal() for loc, r in current.items() if loc.key == self.user_key}
        if len(users) != 1:
            raise RotationError(f"{self.credential.id}: every folder needs {self.user_key} and {self.password_key}")
        [user] = users
        by_user = {self._user(self._url(name)): name for name in self.names}
        if user not in by_user:
            raise RotationError(
                f"{self.user_key} is not the user of {' or '.join(self.names)}; cut consumers over to the pair first"
            )
        old_name = by_user[user]
        return {
            "old_credential": old_name,
            "old_user": user,
            "new_credential": self.names[1] if old_name == self.names[0] else self.names[0],
            "value_fps": sorted({r.value.fp for r in current.values()}),
        }

    def plan(self, old: dict) -> list[str]:
        return [
            f"mint: heroku pg:credentials:rotate {self.database} --name {old['new_credential']} -a {self.app} (idle; no --force)",
            f"verify: log in with the new {old['new_credential']} URL and run the privilege probe",
            f"propagate: {self.user_key} and {self.password_key} together, one batch per env",
            f"revoke: once no session uses {old['old_user']}, rotate {old['old_credential']} so its password is one nobody holds",
        ]

    def preflight(self, old: dict) -> list[str]:
        idle_user = self._user(self._url(old["new_credential"]))
        if sessions := self._sessions(idle_user):
            raise RotationError(
                f"idle credential {old['new_credential']} has {sessions} live session(s); a consumer still uses it"
            )
        return [f"preflight ok: {old['new_credential']} is idle; {old['old_credential']} serves {self.user_key}"]

    def mint(self, old: dict) -> Minted:
        name = old["new_credential"]
        superseded = self._url(name)
        self._cli("pg:credentials:rotate", self.database, "-a", self.app, "--name", name, "--confirm", self.app)
        url = self._settled_url(name, superseded)
        return Minted(
            {"user": Secret(self._user(url)), "password": Secret(unquote(urlsplit(url.reveal()).password or "")), "url": url},
            {"credential": name, "user": self._user(url)},
        )

    def _login(self, url: Secret) -> str:
        with self._connect(url) as conn:
            [(user,)] = run_tx(conn, ["SELECT current_user"], read_only=True)
            if self.verify_sql:
                run_tx(conn, [self.verify_sql], read_only=True)
        return user

    def verify(self, minted: Minted) -> list[str]:
        try:
            user = retry_until(
                self.verify_timeout, lambda: self._login(minted.values["url"]), retry_on=(psycopg.OperationalError,)
            )
        except psycopg.OperationalError as error:
            raise RotationError(f"login as {minted.handle['credential']} failed: {shown(error)}") from None
        if user != minted.handle["user"]:
            raise RotationError(f"new URL logs in as {user}, not {minted.handle['user']}")
        return [f"login ok as {user}" + (" and the privilege probe passed" if self.verify_sql else "")]

    abandon_revokes = True
    reused_handle_keys = ("credential",)

    def abandon(self, minted: Minted) -> list[str]:
        name = minted.handle["credential"]
        self._cli("pg:credentials:rotate", self.database, "-a", self.app, "--name", name, "--confirm", self.app)
        return [f"rotated {name} again so the unverified password is void"]

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        values = {self.user_key: minted.values["user"], self.password_key: minted.values["password"]}
        return {location: values[location.key] for location in current}

    def health(self) -> list[str]:
        user_locs = [x for x in self.credential.locations if x.key == self.user_key]
        if not user_locs:
            return []
        user_loc = user_locs[0]
        user = resolved_value(self.ctx.store, user_loc).reveal()
        name = next((n for n in self.names if self._user(self._url(n)) == user), None)
        if name is None:
            raise RotationError(f"{user_loc} is not the user of either pair credential")
        return [f"{name}: " + self._login(self._url(name))]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        try:
            sessions = self._sessions(old["old_user"])
        except (psycopg.Error, RotationError) as error:
            return UsageReading(Usage.FAILED, since, [f"pg_stat_activity failed: {shown(error)[:120]}"])
        evidence = [f"{old['old_user']}: {sessions} live session(s) in {self.samples} samples"]
        return UsageReading(Usage.IN_USE if sessions else Usage.UNKNOWN, since, evidence)

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        pinned = {v.reveal() for loc, v in prior_values.items() if loc.key == self.user_key}
        if pinned != {old["old_user"]}:
            raise RotationError(f"pinned prior versions do not hold {old['old_user']}; not rotating it")
        served = {
            self.ctx.store.get_secret(loc).value.reveal()
            for loc in self.credential.locations
            if loc.key == self.user_key
        }
        if old["old_user"] in served:
            raise RotationError(f"the store serves {old['old_user']} again; it stays valid")
        [password] = {v.reveal() for loc, v in prior_values.items() if loc.key == self.password_key}
        name = old["old_credential"]
        # A rerun may find the credential under a fresh username; only one outside the pair or the served one is refused.
        if name not in self.names or self._user(self._url(name)) in served:
            raise RotationError(f"credential {name} is not the unserved one of {list(self.names)}; not rotating it")
        self._cli("pg:credentials:rotate", self.database, "-a", self.app, "--name", name, "--confirm", self.app)
        old_url = with_credentials(
            resolved_value(self.ctx.store, self.admin), old["old_user"], Secret(password)
        )

        def refused() -> bool:
            try:
                self._login(old_url)
            except psycopg.OperationalError:
                return True
            return False

        if not retry_until(self.verify_timeout, refused, lambda done: done):
            raise RotationError(
                f"rotated {name}, but the old password of {old['old_user']} still logs in after {self.verify_timeout:.0f}s"
            )
        return [f"rotated {name}: the old password of {old['old_user']} no longer logs in"]
