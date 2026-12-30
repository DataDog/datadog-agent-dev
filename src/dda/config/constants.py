# SPDX-FileCopyrightText: 2024-present Datadog, Inc. <dev@datadoghq.com>
#
# SPDX-License-Identifier: MIT
from __future__ import annotations

from enum import IntEnum


class Verbosity(IntEnum):
    SILENT = -3
    ERROR = -2
    WARNING = -1
    INFO = 0
    VERBOSE = 1
    DEBUG = 2
    TRACE = 3


class AppEnvVars:
    INTERACTIVE = "DDA_INTERACTIVE"
    QUIET = "DDA_QUIET"
    VERBOSE = "DDA_VERBOSE"
    NO_DYNAMIC_DEPS = "DDA_NO_DYNAMIC_DEPS"
    TELEMETRY_ENABLED = "DDA_TELEMETRY_ENABLED"
    TELEMETRY_API_KEY = "DDA_TELEMETRY_API_KEY"
    FEATURE_FLAGS_CLIENT_TOKEN = "DDA_FEATURE_FLAGS_CLIENT_TOKEN"  # noqa: S105
    FEATURE_FLAGS_CI_TOKEN_COMMAND = "DDA_FEATURE_FLAGS_CI_TOKEN_COMMAND"  # noqa: S105
    TELEMETRY_USER_MACHINE_ID = "DDA_TELEMETRY_USER_MACHINE_ID"
    ENV_TYPE = "DDA_ENV_TYPE"
    ENV_MANAGER = "DDA_ENV_MANAGER"
    # https://no-color.org
    NO_COLOR = "NO_COLOR"
    FORCE_COLOR = "FORCE_COLOR"


class ConfigEnvVars:
    DATA = "DDA_DATA_DIR"
    CACHE = "DDA_CACHE_DIR"
    CONFIG = "DDA_CONFIG"
