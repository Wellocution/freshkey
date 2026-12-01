# SPDX-License-Identifier: FSL-1.1-ALv2
"""A/B login roles acting as one owner; the idle login changes while the active stays valid.

An entry with `provider.admin.bridge_cluster` reads its admin URI from Crunchy Bridge with the API key at the store
location `providers.postgres_ab.bridge_api_key` names. `provider.usage_source: false` (older name `betterstack`) skips
the installation's usage source and leaves only pg_stat_activity samples, which `soak_only: true` must then accept.

https://www.postgresql.org/docs/current/sql-alterrole.html
https://www.postgresql.org/docs/current/sql-set-transaction.html
https://www.postgresql.org/docs/current/functions-info.html
https://www.postgresql.org/docs/current/sql-select.html
"""

import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from .. import installation
from ..gate import Usage, UsageReading, combine
from ..model import Location, SecretRecord
from ..secret import RotationError, Secret, shown
from ..store import resolved_value
from . import reads_usage_source
from .base import Minted, Provider, retry_until

ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
VERIFIER = re.compile(
    r"^SCRAM-SHA-256\$\d+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$"
)
LOG_TABLE = re.compile(r"^t[0-9]+_[a-z0-9_]+$")
BRIDGE_API = "https://api.crunchybridge.com"


def bridge_key() -> Location:
    """The store location of the Crunchy Bridge API key an `admin: {bridge_cluster}` entry reads its admin URI with."""
    found = ((installation.settings().get("providers") or {}).get("postgres_ab") or {}).get("bridge_api_key")
    if not found:
        raise RotationError("admin bridge_cluster needs providers.postgres_ab.bridge_api_key in the installation config")
    return Location.parse(found)


def scram_verifier(
    password: str, iterations: int = 4096, salt: bytes | None = None
) -> str:
    """RFC 5802 / RFC 7677 verifier in Postgres's pg_authid format, so only this string ever reaches the server."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode()

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def run_tx(conn: psycopg.Connection, statements: list, read_only: bool) -> list[tuple]:
    """Every statement inside BEGIN; SET LOCAL statement_timeout; ...; COMMIT."""
    rows: list[tuple] = []
    with conn.cursor() as cur:
        cur.execute("BEGIN READ ONLY" if read_only else "BEGIN")
        try:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            for statement in statements:
                query, params = (
                    statement if isinstance(statement, tuple) else (statement, None)
                )
                cur.execute(query, params)
                if cur.description:
                    rows.extend(cur.fetchall())
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
    return rows


def with_credentials(url: Secret, user: str, password: Secret) -> Secret:
    parts = urlsplit(url.reveal())
    if parts.scheme not in {"postgres", "postgresql"} or not parts.hostname:
        raise RotationError("DATABASE_URL is not a postgres:// URL with a host")
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    netloc = f"{quote(user, safe='')}:{quote(password.reveal(), safe='')}@{host}"
    if parts.port:
        netloc += f":{parts.port}"
    return Secret(
        urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    )


def folder_locations(credential) -> list[Location]:
    """`provider.folder` picks the one folder a rotation writes when several hold the pair."""
    folder = credential.provider.get("folder")
    if not folder:
        return credential.locations
    return [loc for loc in credential.locations if loc.folder == parse_folder(folder)]


def parse_folder(text: str) -> Location:
    """`provider.folder`, `env:/path` or `store:env:/path`."""
    return Location.parse(f"{text}:_").folder


class PostgresAB(Provider):
    rollback_leaves_new_idle = True
    revoke_needs_old_value = False

    @classmethod
    def permissions(cls, credential, reg):
        engine = credential.provider
        granted = super().permissions(credential, reg)
        user_key = engine.get("user_key", "DB_USER")
        written = {
            user_key,
            engine.get("password_key", "DB_PASSWORD"),
            engine.get("url_key", "DATABASE_URL"),
        }
        granted.rotates = [
            loc for loc in folder_locations(credential) if loc.key in written
        ]
        if "bridge_cluster" in (engine.get("admin") or {}):
            granted.reads.add(bridge_key())
        if reads_usage_source(engine):
            granted.reads |= installation.usage_source_logins()
        for location in folder_locations(credential):
            if location.key == user_key:
                for key in (
                    engine.get("host_key", "DB_HOST"),
                    engine.get("database_key", "DB_DATABASE"),
                ):
                    granted.reads.add(location.with_key(key))
        if engine.get("adopt"):
            granted.reads |= cls.cluster_logins(credential, reg)
        return granted

    @staticmethod
    def cluster_logins(credential, reg) -> set[Location]:
        """Adopted-role revoke checks every login folder on the cluster, including non-window entries."""
        logins = set()
        for other in reg.credentials:
            engine = other.provider
            if engine.get("module") != "postgres_ab" or engine.get(
                "admin"
            ) != credential.provider.get("admin"):
                continue
            locations = folder_locations(other.require_valid())
            user_key = engine.get("user_key", "DB_USER")
            key = (
                user_key
                if any(loc.key == user_key for loc in locations)
                else engine.get("url_key", "DATABASE_URL")
            )
            logins.update(loc for loc in locations if loc.key == key)
        return logins

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        missing = [key for key in ("roles", "owner", "admin") if key not in engine]
        if missing:
            raise RotationError(
                f"{credential.id}: postgres_ab needs provider.{', provider.'.join(missing)}"
            )
        self.roles = tuple(engine["roles"])
        self.owner = engine["owner"]
        for role in (*self.roles, self.owner):
            if not ROLE_NAME.match(role):
                raise RotationError(
                    f"role name {role!r} is not a plain lowercase identifier"
                )
        if len(self.roles) != 2 or self.roles[0] == self.roles[1]:
            raise RotationError("postgres_ab needs exactly two distinct roles")
        self.adopt = engine.get("adopt")
        if self.adopt is not None and (
            not ROLE_NAME.match(self.adopt) or self.adopt in self.roles
        ):
            raise RotationError(
                f"provider.adopt {self.adopt!r} must be a plain role name outside the pair"
            )
        self.user_key = engine.get("user_key", "DB_USER")
        self.password_key = engine.get("password_key", "DB_PASSWORD")
        self.url_key = engine.get("url_key", "DATABASE_URL")
        self.host_key = engine.get("host_key", "DB_HOST")
        self.database_key = engine.get("database_key", "DB_DATABASE")
        self.pooler_port = int(engine.get("pooler_port", 5432))
        self.sslmode = engine.get("sslmode", "require")
        self.admin = engine["admin"]
        self.replica_host = engine.get("replica_host")
        self.reads_usage = bool(reads_usage_source(engine))
        self.soak_only = engine.get("soak_only", False)
        if not isinstance(self.soak_only, bool) or (
            self.soak_only and self.reads_usage
        ):
            raise RotationError(
                "soak_only must be boolean and requires usage_source: false"
            )
        self.verify_timeout = float(engine.get("verify_timeout_s", 120))
        self.samples = int(engine.get("activity_samples", 3))
        if "betterstack_tables" in engine:
            self.log_tables = tuple(engine["betterstack_tables"])
        else:
            self.log_tables = installation.usage_source_tables() if self.reads_usage else ()
        if self.log_tables and (
            len(self.log_tables) != 2
            or not all(LOG_TABLE.match(table) for table in self.log_tables)
        ):
            raise RotationError(
                "provider.betterstack_tables needs [hot table, cold table], each t<team>_<source>"
            )
        keys_by_folder: dict[Location, set[str]] = {}
        for loc in credential.locations:
            keys_by_folder.setdefault(loc.folder, set()).add(loc.key)
        pair = {self.user_key, self.password_key}
        candidates = sorted(
            folder
            for folder, keys in keys_by_folder.items()
            if pair <= keys or (self.url_key in keys and not pair & keys)
        )
        if "folder" in engine:
            candidates = [folder for folder in candidates if folder == parse_folder(str(engine["folder"]))]
        if len(candidates) != 1:
            raise RotationError(
                f"postgres_ab needs exactly one env:folder holding {self.user_key} and {self.password_key}"
                f" (or only {self.url_key}); set provider.folder to pick one,"
                f" got {', '.join(map(str, candidates or sorted(keys_by_folder)))}"
            )
        [self.folder] = candidates
        self.url_only = not pair <= keys_by_folder[self.folder]

    def _loc(self, key: str) -> Location:
        return self.folder.with_key(key)

    def _admin_uri(self) -> Secret:
        if "location" in self.admin:
            return resolved_value(
                self.ctx.store, Location.parse(self.admin["location"])
            )
        if "bridge_cluster" in self.admin:
            api_key = resolved_value(self.ctx.store, bridge_key())
            response = httpx.get(
                f"{BRIDGE_API}/clusters/{self.admin['bridge_cluster']}/roles/postgres",
                headers={"Authorization": f"Bearer {api_key.reveal()}"},
                timeout=30,
            )
            if response.status_code != 200:
                raise RotationError(
                    f"Bridge role lookup returned {response.status_code}"
                )
            return Secret(response.json()["uri"])
        raise RotationError(
            "admin needs `location: env:/path:KEY` or `bridge_cluster: <id>`"
        )

    def _admin_connect(self, host: str | None = None) -> psycopg.Connection:
        try:
            params = conninfo_to_dict(self._admin_uri().reveal())
        except psycopg.ProgrammingError:
            source = self.admin.get("location") or f"bridge cluster {self.admin.get('bridge_cluster')}"
            raise RotationError(f"the admin URI from {source} does not parse; percent-encode its password") from None
        if host:
            params["host"] = host
        return psycopg.connect(**params, autocommit=True, connect_timeout=15)

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        """User, password and URL are distinct values of one role by design; identify pins them to one folder."""

    def _credential_keys(self) -> tuple[str, ...]:
        return (self.url_key,) if self.url_only else (self.user_key, self.password_key)

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        outside = sorted(
            str(loc) for loc in current if loc.folder != self.folder
        )
        if outside:
            raise RotationError(
                f"{', '.join(outside)} hold literals outside {self.folder}; make them ${{...}} references to it first"
            )
        references = [
            str(self._loc(key))
            for key in self._credential_keys()
            if self._loc(key) not in current
        ]
        if references:
            raise RotationError(
                f"{', '.join(references)} hold a ${{...}} reference; rotate the folder that holds the literal role and password"
            )
        if self.url_only:
            url = urlsplit(current[self._loc(self.url_key)].value.reveal())
            user, password = unquote(url.username or ""), unquote(url.password or "")
        else:
            user = current[self._loc(self.user_key)].value.reveal()
            password = current[self._loc(self.password_key)].value.reveal()
        rewritten = {
            self._loc(key) for key in (self.user_key, self.password_key, self.url_key)
        }
        stale = sorted(
            str(loc)
            for loc, record in current.items()
            if loc not in rewritten
            and password
            and (
                password in record.value.reveal()
                or quote(password, safe="") in record.value.reveal()
            )
        )
        if stale:
            raise RotationError(
                f"{', '.join(stale)} hold a literal copy of the current password that the flip would leave stale;"
                f" make each a ${{...}} reference to {self._loc(self._credential_keys()[-1])} first"
            )
        if user == self.adopt:
            return {"old_role": user, "new_role": self.roles[0]}
        if user not in self.roles:
            raise RotationError(
                f"{self.user_key} is {user!r}, not one of {list(self.roles)}; cut over to the A/B pair first"
                " (provider.adopt names a legacy role the first rotation may move off)"
            )
        idle = self.roles[1] if user == self.roles[0] else self.roles[0]
        return {"old_role": user, "new_role": idle}

    def imported_keys(self) -> set[str]:
        return {self.user_key, self.password_key, self.url_key}

    def imported_handle(self, old_authorization_id: str | None) -> dict:
        """Records a by-hand move off the adopted legacy role, so revoke retires it behind the same gates as a rotation."""
        if old_authorization_id:
            raise RotationError("postgres_ab takes no --old-authorization-id")
        if self.adopt is None:
            raise RotationError(
                "postgres_ab imports only a by-hand move off provider.adopt; set adopt to the legacy role first"
            )
        user = self._folder_user()
        if user not in self.roles:
            raise RotationError(
                f"{self.folder} logs in as {user!r}, not one of {list(self.roles)}; nothing moved off {self.adopt}"
            )
        with self._admin_connect() as conn:
            rows = run_tx(
                conn,
                [
                    (
                        "SELECT coalesce(rolconfig, '{}') FROM pg_roles WHERE rolname = %s",
                        (self.adopt,),
                    )
                ],
                read_only=True,
            )
        if not rows or "pgaudit.log=all" not in rows[0][0]:
            raise RotationError(
                f"adopted role {self.adopt} lacks SET pgaudit.log = 'all', so the usage gate could not see it still in use"
            )
        return {"old_role": self.adopt, "new_role": user}

    def plan(self, old: dict) -> list[str]:
        flipped = [
            key
            for key in (self.user_key, self.password_key, self.url_key)
            if self._loc(key) in set(self.credential.locations)
        ]
        return [
            f"set a new SCRAM verifier on idle role {old['new_role']} (client-side; no plaintext reaches the server)",
            f"verify login as {old['new_role']} on port {self.pooler_port}: session_user={old['new_role']}, current_user={self.owner}",
            f"flip {self.folder} {'/'.join(flipped)} to {old['new_role']} in one batch",
            f"leave {old['old_role']} valid until usage and consumer gates pass after {self.credential.soak}",
        ]

    def preflight(self, old: dict) -> list[str]:
        with self._admin_connect() as conn:
            rows = run_tx(
                conn,
                [
                    (
                        "SELECT r.rolname, r.rolcanlogin, pg_has_role(r.oid, o.oid, 'MEMBER'), coalesce(r.rolconfig, '{}'),"
                        " (SELECT count(*) FROM pg_stat_activity a WHERE a.usename = r.rolname)"
                        " FROM pg_roles r CROSS JOIN pg_roles o WHERE o.rolname = %s AND r.rolname = ANY(%s)",
                        (self.owner, [*self.roles, old["old_role"]]),
                    )
                ],
                read_only=True,
            )
        found = {row[0]: row for row in rows}
        problems = []
        for role in self.roles:
            if role not in found:
                problems.append(f"{role} does not exist")
                continue
            _, can_login, member, config, sessions = found[role]
            if not can_login:
                problems.append(f"{role} cannot log in")
            if not member:
                problems.append(f"{role} is not a member of {self.owner}")
            if f"role={self.owner}" not in config:
                problems.append(
                    f"{role} lacks ALTER ROLE ... SET role = '{self.owner}'"
                )
            if "pgaudit.log=all" not in config:
                problems.append(f"{role} lacks SET pgaudit.log = 'all'")
            if role == old["new_role"] and sessions:
                problems.append(
                    f"idle role {role} has {sessions} live session(s); a consumer still uses it"
                )
        if old["old_role"] not in self.roles:
            config = found[old["old_role"]][3] if old["old_role"] in found else []
            if "pgaudit.log=all" not in config:
                problems.append(
                    f"adopted role {old['old_role']} lacks SET pgaudit.log = 'all', so the usage gate could not see it still in use"
                )
        if problems:
            raise RotationError("preflight: " + "; ".join(problems))
        return [
            f"preflight ok: {', '.join(self.roles)} log in, are members of {self.owner}, run as it with pgaudit=all; {old['new_role']} idle"
        ]

    def _set_random_verifier(self, role: str) -> Secret:
        password = Secret(secrets.token_urlsafe(32))
        verifier = scram_verifier(password.reveal())
        if not VERIFIER.match(verifier):
            raise RotationError("generated verifier has an unexpected shape")
        with self._admin_connect() as conn:
            run_tx(
                conn,
                [
                    sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(verifier)
                    )
                ],
                read_only=False,
            )
        return password

    def mint(self, old: dict) -> Minted:
        password = self._set_random_verifier(old["new_role"])
        return Minted({"password": password}, {"role": old["new_role"]})

    def _login_target(self) -> dict:
        if self.url_only:
            url = urlsplit(
                self.ctx.store.get_secret(self._loc(self.url_key)).value.reveal()
            )
            return {
                "host": url.hostname,
                "port": self.pooler_port,
                "dbname": url.path.lstrip("/"),
                "sslmode": self.sslmode,
            }
        return {
            "host": resolved_value(
                self.ctx.store, self._loc(self.host_key)
            ).reveal(),
            "port": self.pooler_port,
            "dbname": resolved_value(
                self.ctx.store, self._loc(self.database_key)
            ).reveal(),
            "sslmode": self.sslmode,
        }

    def verify(self, minted: Minted) -> list[str]:
        role = minted.handle["role"]
        target = self._login_target()

        def login() -> tuple[str, str]:
            with psycopg.connect(
                **target,
                user=role,
                password=minted.values["password"].reveal(),
                autocommit=True,
                connect_timeout=10,
            ) as conn:
                [row] = run_tx(
                    conn, ["SELECT session_user, current_user"], read_only=True
                )
                if probe := self.credential.provider.get("verify_sql"):
                    run_tx(conn, [probe], read_only=True)
            return row

        try:
            session_user, current_user = retry_until(
                self.verify_timeout, login, retry_on=(psycopg.OperationalError,)
            )
        except psycopg.OperationalError as error:
            raise RotationError(
                f"login as {role} on port {target['port']} failed: {shown(error)}"
            ) from None
        if (session_user, current_user) != (role, self.owner):
            raise RotationError(
                f"session runs as session_user={session_user}, current_user={current_user}; expected {role}/{self.owner}"
            )
        return [
            f"login ok on port {target['port']}: session_user={session_user}, current_user={current_user}"
        ]

    def health(self) -> list[str]:
        if not self.credential.provider.get("verify_sql"):
            return []
        if self.url_only:
            url = urlsplit(
                resolved_value(self.ctx.store, self._loc(self.url_key)).reveal()
            )
            role = unquote(url.username or "")
            password = Secret(unquote(url.password or ""))
        else:
            role = self._folder_user()
            password = resolved_value(self.ctx.store, self._loc(self.password_key))
        if role not in self.roles:
            raise RotationError("health probe requires an active A/B login")
        return self.verify(Minted({"password": password}, {"role": role}))

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        role, password = minted.handle["role"], minted.values["password"]
        values = (
            {}
            if self.url_only
            else {
                self._loc(self.user_key): Secret(role),
                self._loc(self.password_key): password,
            }
        )
        url = self._loc(self.url_key)
        if url in current:
            values[url] = with_credentials(current[url].value, role, password)
        return values

    def _sessions(self, role: str, host: str | None) -> int:
        counts = []
        with self._admin_connect(host) as conn:
            for sample in range(self.samples):
                if sample:
                    time.sleep(1)
                [(count,)] = run_tx(
                    conn,
                    [
                        (
                            "SELECT count(*) FROM pg_stat_activity WHERE usename = %s",
                            (role,),
                        )
                    ],
                    read_only=True,
                )
                counts.append(count)
        return max(counts)

    def _pgaudit_lines(self, role: str, since: datetime) -> int:
        logs = installation.usage_source(self.ctx.store, self.log_tables)
        return logs.count(f"[user={role},", since)

    def usage(self, old: dict, since: datetime) -> UsageReading:
        """pg_stat_activity is an instant sample, so only the pgaudit count can cover the soak window."""
        role = old["old_role"]
        readings, evidence = [], []
        sources = [
            ("primary pg_stat_activity", False, lambda: self._sessions(role, None))
        ]
        if self.replica_host:
            replica = resolved_value(
                self.ctx.store, Location.parse(self.replica_host)
            ).reveal()
            sources.append(
                (
                    "replica pg_stat_activity",
                    False,
                    lambda: self._sessions(role, replica),
                )
            )
        if self.reads_usage:
            sources.append(
                (
                    f"pgaudit lines since {since.isoformat()}",
                    True,
                    lambda: self._pgaudit_lines(role, since),
                )
            )
        covered_since = self.ctx.now()
        for name, covers_window, read in sources:
            try:
                count = read()
            except (RotationError, psycopg.Error, httpx.HTTPError) as error:
                readings.append((name, Usage.FAILED))
                evidence.append(f"{name}: failed ({shown(error)[:120]})")
                continue
            readings.append((name, Usage.IN_USE if count else Usage.UNUSED))
            evidence.append(f"{name}: {count} for {role}")
            if covers_window:
                covered_since = since
        signal = combine(readings)
        if self.soak_only:
            covered_since = since
            evidence.append(
                "soak-only: no historical audit coverage; zero sessions is only an instant sample"
            )
            if signal is Usage.UNUSED:
                signal = Usage.UNKNOWN
        return UsageReading(signal, covered_since, evidence)

    def _folder_user(self) -> str:
        if self.url_only:
            url = resolved_value(self.ctx.store, self._loc(self.url_key)).reveal()
            return unquote(urlsplit(url).username or "")
        return resolved_value(self.ctx.store, self._loc(self.user_key)).reveal()

    def _folders_serving(self, role: str) -> list[str]:
        """Every postgres_ab entry on this cluster whose folder still logs in as `role`; several entries can adopt one
        legacy role, and retiring it under one that has not moved off would cut the others.
        """
        if self.ctx.registry is None:
            raise RotationError(
                f"revoking adopted role {role} needs the registry, to check no other folder on the cluster still serves it"
            )
        serving = []
        for found in self.ctx.registry.credentials:
            if (
                found.provider.get("module") != "postgres_ab"
                or found.provider.get("admin") != self.admin
            ):
                continue
            other = PostgresAB(found.require_valid(), self.ctx)
            if other._folder_user() == role:
                serving.append(f"{found.id} ({other.folder})")
        return serving

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        # The journaled roles are writable outside the engine: never reset the served role or one outside this entry.
        old_role, new_role = old["old_role"], old["new_role"]
        if self._folder_user() != new_role or new_role not in self.roles or old_role == new_role:
            raise RotationError(
                f"propagated login no longer matches the new role: {self.folder} must log in as {new_role!r}, "
                f"one of {list(self.roles)} other than the old role {old_role!r}"
            )
        if old_role not in {*self.roles, *([self.adopt] if self.adopt else [])}:
            raise RotationError(
                f"old role {old_role!r} is neither one of {list(self.roles)} nor provider.adopt; "
                "keep adopt configured until its revoke closes"
            )
        if self.credential.provider.get("verify_sql"):
            self.health()
        if old_role not in self.roles:
            serving = self._folders_serving(old_role)
            if serving:
                raise RotationError(
                    f"adopted role {old_role} still serves {', '.join(serving)}; rotate those onto their pairs first"
                )
        self._set_random_verifier(old_role)
        return [f"{old_role}: password replaced with a discarded random verifier"]
