# SPDX-License-Identifier: FSL-1.1-ALv2
from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("freshkey")
except PackageNotFoundError:
    __version__ = "0+unknown"
