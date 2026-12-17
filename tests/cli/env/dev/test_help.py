# SPDX-FileCopyrightText: 2026-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

import pytest


@pytest.mark.parametrize("env_type", ["linux-container"])
def test_start_help_lists_the_options_of_the_type(dda, env_type):
    result = dda("env", "dev", "start", "-t", env_type, "--help")

    result.check_exit_code(0)
    assert "--image" in result.output
    assert "--clone" in result.output


def test_help_works_for_a_type_that_is_not_the_default(dda):
    result = dda("env", "dev", "stop", "--help")

    result.check_exit_code(0)
    assert "Usage" in result.output
