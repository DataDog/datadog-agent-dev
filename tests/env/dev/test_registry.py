# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import click
import pytest

from dda.env import dev


def test_a_type_that_does_not_exist_yet_explains_it():
    with pytest.raises(click.UsageError, match="`windows-cloud` developer environment is not available yet"):
        dev.get_dev_env("windows-cloud")


def test_an_unknown_type_is_an_error():
    with pytest.raises(ValueError, match="Unknown developer environment: nope"):
        dev.get_dev_env("nope")
