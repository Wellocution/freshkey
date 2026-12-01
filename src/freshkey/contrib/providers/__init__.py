# SPDX-License-Identifier: FSL-1.1-ALv2
"""Vendor provider modules beyond the first-party set (`freshkey.providers` entry points), each a light spec whose
class loads only when an entry is rotated."""

from ...consumers import missing_pickups
from ...plugins import ProviderSpec, always


def modal_pickup_blocker(credential) -> str | None:
    if missing := missing_pickups(credential.consumers):
        return "Modal requires explicit pickup signals: " + ", ".join(missing)
    return None


def _vendor(module: str, cls: str, **traits) -> ProviderSpec:
    return ProviderSpec(f"freshkey.contrib.providers.{module}:{cls}", **traits)


BETTERSTACK_CONNECTION = _vendor("betterstack", "BetterStackConnection", window=True, usage_unknown=always)
GITHUB_APP_KEY = _vendor("github_app_key", "GitHubAppKey")
HEROKU_AUTHORIZATION = _vendor(
    "heroku_authorization", "HerokuAuthorization", window=True, usage_unknown=always, vendor="heroku"
)
HEROKU_PG_CREDENTIAL = _vendor("heroku_pg_credential", "HerokuPgCredential", window=True, usage_unknown=always)
HUGGINGFACE = _vendor("huggingface", "HuggingFace", vendor="huggingface")
MAILGUN_KEY = _vendor("mailgun_key", "MailgunKey", window=True, usage_unknown=always)
MAILGUN_SIGNING_KEY = _vendor("mailgun_signing_key", "MailgunSigningKey", window=True, usage_unknown=always)
MODAL_SERVICE_USER = _vendor(
    "modal_service_user", "ModalServiceUser", window=True, usage_unknown=always, config_blocker=modal_pickup_blocker
)
OPENAI_PROJECT_KEY = _vendor("openai_project_key", "OpenAIProjectKey", window=True, usage_unknown=always)
SSH_AUTHORIZED_KEY = _vendor("ssh_authorized_key", "SshAuthorizedKey", window=True)
TURNSTILE_WIDGET_SECRET = _vendor(
    "turnstile_widget_secret", "TurnstileWidgetSecret", window=True, usage_unknown=always
)
TWILIO_AUTH_TOKEN = _vendor("twilio_auth_token", "TwilioAuthToken", window=True, usage_unknown=always)
