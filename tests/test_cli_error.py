# SPDX-License-Identifier: FSL-1.1-ALv2
from freshkey.secret import cli_error

SECRET = "as-synthetic-wrapped-secret"


def test_values_wrapped_or_escaped_and_token_shapes_are_redacted_while_error_codes_stay_readable():
    stderr = (
        "\x1b[31m╭─ Error ─╮\x1b[0m\n"
        "│ token as-synthetic-wr\n│ apped-secret rejected │\n"
        "MODAL_TOKEN_ID was x_ak-synthetic_id and url token%3Dwk-synthetic, key 0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d\n"
        "An error occurred (InvalidClientTokenId) when calling the GetCallerIdentity operation\n"
    )
    text = cli_error(stderr, [SECRET])
    assert "\x1b" not in text and "│" not in text
    assert "synthetic" not in text and "apped-secret" not in text and "4e5f" not in text
    assert "(InvalidClientTokenId) when calling the GetCallerIdentity operation" in text


def test_redaction_runs_before_the_text_is_cut_to_its_tail():
    text = cli_error("ok " * 50 + SECRET + " ok" * 97, [SECRET])
    assert len(text) == 300 and SECRET[-9:] not in text
