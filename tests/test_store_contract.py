# SPDX-License-Identifier: FSL-1.1-ALv2
import os

import pytest

from freshkey.model import Location
from freshkey.secret import Secret
from freshkey.store import StoreRouter
from freshkey.stores.env_file import EnvFileStore
from freshkey.testing import StoreContract

from freshkey.testing import FakeStore

A, B, OTHER = (
    Location.parse(text)
    for text in ("prod:/vendor:A", "prod:/vendor:B", "prod:/elsewhere:C")
)
FILE_TEXT = "# vendor keys\nexport A=alpha\n\nNOTE='not a secret'\nB=beta\n"


def env_files(root):
    (root / "prod").mkdir()
    (root / "prod" / "vendor.env").write_text(FILE_TEXT)
    (root / "prod" / "elsewhere.env").write_text("C=gamma\n")
    return EnvFileStore(root, {"prod": "prod", "staging": "staging"})


def edit_env_file(root):
    def outside_write(location, value):
        path = root / "prod" / f"{location.path.strip('/')}.env"
        text = path.read_text()
        path.write_text(
            "".join(
                f"{location.key}={value}\n" if line.startswith(f"{location.key}=") else line
                for line in text.splitlines(keepends=True)
            )
        )

    return outside_write


class TestEnvFileStore(StoreContract):
    refuses_concurrent_change = True

    @pytest.fixture
    def store(self, tmp_path):
        return env_files(tmp_path)

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, tmp_path):
        return edit_env_file(tmp_path)

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/vendor", "A"): Secret("x")}]

    def test_a_write_keeps_the_file_around_it_and_its_mode(self, store, tmp_path):
        path = tmp_path / "prod" / "vendor.env"
        path.chmod(0o640)
        [batch] = store.write_batches([{A: Secret("it's\nnew $HOME `id`")}])
        store.write(batch)
        assert path.read_text() == FILE_TEXT.replace("A=alpha", 'A="it\'s\\nnew \\$HOME \\`id\\`"')
        assert os.stat(path).st_mode & 0o777 == 0o640
        assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


class TestVersionedFake(StoreContract):
    refuses_concurrent_change = False

    @pytest.fixture
    def store(self):
        return FakeStore({str(A): "alpha", str(B): "beta", str(OTHER): "gamma"})

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, store):
        return store.put

    @pytest.fixture
    def unsupported_layout(self):
        return [{A: Secret("x"), OTHER: Secret("y")}]


class TestRouter(StoreContract):
    """The env-file store behind a router whose default is a versioned store with a topology."""

    refuses_concurrent_change = True

    @pytest.fixture
    def store(self, tmp_path):
        return StoreRouter(
            {"main": FakeStore({str(A): "alpha"}), "local": env_files(tmp_path)},
            "main",
        )

    @pytest.fixture
    def pair(self):
        return Location(A.env, A.path, A.key, "local"), Location(
            B.env, B.path, B.key, "local"
        )

    @pytest.fixture
    def other(self):
        return Location(OTHER.env, OTHER.path, OTHER.key, "local")

    @pytest.fixture
    def outside_write(self, tmp_path):
        return edit_env_file(tmp_path)

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("prod", "/vendor", "A", "nowhere"): Secret("x")}]
