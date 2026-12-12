# SPDX-License-Identifier: FSL-1.1-ALv2
"""Vendor provider modules beyond the first-party set (`freshkey.providers` entry points), each a light spec whose
class loads only when an entry is rotated."""

import re

from ...consumers import missing_pickups
from ...plugins import ProviderSpec, always
from ...secret import RotationError

ARGV_NAME = re.compile(r"[^-\s]\S*")


def argv_problem(what: str, value) -> str | None:
    """Why `value` cannot be one argv word that ssh or aws never reads as an option, or None."""
    text = str(value)
    if ARGV_NAME.fullmatch(text) and text.isprintable():
        return None
    return f"{what} {text!r} must not start with - or hold whitespace or control characters"


def argv_name(what: str, value) -> str:
    if problem := argv_problem(what, value):
        raise RotationError(problem)
    return str(value)


def ssh_authorized_key_blocker(credential) -> str | None:
    missing = [key for key in ("instance", "address") if key not in credential.provider]
    if missing:
        return f"ssh_authorized_key needs provider.{', provider.'.join(missing)}"
    return next(
        (
            problem
            for key in ("instance", "address")
            if (problem := argv_problem(f"ssh_authorized_key: provider.{key}", credential.provider[key]))
        ),
        None,
    )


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
SSH_AUTHORIZED_KEY = _vendor(
    "ssh_authorized_key", "SshAuthorizedKey", window=True, config_blocker=ssh_authorized_key_blocker
)
TURNSTILE_WIDGET_SECRET = _vendor(
    "turnstile_widget_secret", "TurnstileWidgetSecret", window=True, usage_unknown=always
)
TWILIO_AUTH_TOKEN = _vendor("twilio_auth_token", "TwilioAuthToken", window=True, usage_unknown=always)
