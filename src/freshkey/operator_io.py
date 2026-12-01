# SPDX-License-Identifier: FSL-1.1-ALv2
import hashlib
import subprocess

from .secret import RotationError, Secret


def read_clipboard() -> Secret:
    result = subprocess.run(["pbpaste"], capture_output=True, text=True)
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        raise RotationError("clipboard is empty")
    return Secret(value)


def clear_clipboard() -> None:
    subprocess.run(["pbcopy"], input="", text=True, check=True)


class TerminalOperator:
    """Asks through the context's `ask_input`, read live so a caller can redirect it; refuses in runner mode.

    Without a terminal a question counts as yes only when `approved` holds its `approval_step`, passed back through
    `freshkey --approve`; every other one, and every manual step (`interactive`, which only a person at a terminal can
    do), is kept in `unanswered`. The step is a public hash of the credential and question: a workflow guard that keeps
    an honest agent asking, not proof that a person said yes."""

    def __init__(
        self,
        ctx,
        step: str = "confirm",
        credential: str = "",
        approved: frozenset[str] = frozenset(),
    ):
        self.ctx = ctx
        self.step = step
        self.credential = credential
        self.approved = approved
        self.unanswered: list[dict] = []

    def approval_step(self, question: str) -> str:
        digest = hashlib.sha256(f"{self.credential}\n{question}".encode()).hexdigest()
        return f"{self.step}:{digest[:8]}"

    def confirm(self, question: str) -> bool | None:
        """None when nobody is at the terminal to answer and no approval names this question; the headless runner
        refuses instead of guessing."""
        if self.ctx.runner:
            raise RotationError(
                f"needs an operator, refused in runner mode: {question}"
            )
        if self.ctx.interactive:
            return self.ctx.ask_input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}
        step = self.approval_step(question)
        if step in self.approved:
            return True
        self.unanswered.append({"step": step, "action": question})
        return None

    def wait(self, message: str) -> None:
        if not self.ctx.interactive:
            self.unanswered.append(
                {"step": self.approval_step(message), "action": message, "interactive": True}
            )
            raise RotationError(f"needs an operator: {message}")
        self.ctx.ask_input(f"{message} Press Enter to continue. ")

    def read_clipboard(self) -> Secret:
        return read_clipboard()

    def clear_clipboard(self) -> None:
        clear_clipboard()
