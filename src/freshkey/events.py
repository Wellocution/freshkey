# SPDX-License-Identifier: FSL-1.1-ALv2
from dataclasses import asdict, dataclass, field

import httpx

from .interfaces import SecretStore
from .model import Location
from .secret import RotationError, require_https


@dataclass(frozen=True)
class RotationEvent:
    """Value-free: a credential or unit id, the step, its outcome, the gate or failure reason and value fingerprints.
    `credential` is None for the event that closes a whole window; `seconds` is how long that window ran."""

    credential: str | None
    step: str
    outcome: str
    mode: str
    reason: str = ""
    env: str | None = None
    actions: tuple[str, ...] = ()
    fingerprints: dict[str, str] = field(default_factory=dict)
    seconds: float | None = None

    def fields(self) -> dict:
        return {**asdict(self), "actions": list(self.actions)}


@dataclass
class SlackWebhookSink:
    """Posts the run's summary text; its events are left to structured sinks."""

    store: SecretStore
    webhook: Location

    def event(self, event: RotationEvent) -> None:
        return None

    def summary(self, text: str) -> None:
        url = self.store.get_secret(self.webhook).value
        require_https(url.reveal(), f"Slack webhook {self.webhook}")
        try:
            response = httpx.post(url.reveal(), json={"text": text}, timeout=30)
        except httpx.HTTPError as error:
            raise RotationError(f"Slack webhook unreachable: {type(error).__name__}") from None
        if not 200 <= response.status_code < 300:
            raise RotationError(f"Slack webhook returned {response.status_code}")


@dataclass
class SlackBotSink:
    """Posts the summary to one channel as a Slack app's bot (`chat.postMessage`); its events are left to structured
    sinks."""

    store: SecretStore
    token: Location
    channel: str

    def event(self, event: RotationEvent) -> None:
        return None

    def summary(self, text: str) -> None:
        token = self.store.get_secret(self.token).value
        try:
            response = httpx.post(
                "https://slack.com/api/chat.postMessage",
                headers={"Authorization": f"Bearer {token.reveal()}"},
                json={"channel": self.channel, "text": text, "unfurl_links": False},
                timeout=30,
            )
            answer = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise RotationError(f"Slack chat.postMessage failed: {type(error).__name__}") from None
        if not answer.get("ok"):
            raise RotationError(f"Slack refused the message: {answer.get('error')}")


def from_settings(store: SecretStore, config: dict) -> SlackWebhookSink:
    return SlackWebhookSink(store, Location.parse(config["webhook"]))


def slack_bot(store: SecretStore, config: dict) -> SlackBotSink:
    """`token`: the store location of the bot token; `channel`: the channel id to post in."""
    return SlackBotSink(store, Location.parse(config["token"]), config["channel"])
