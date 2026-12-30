# Telemetry reference

Set `DDA_TELEMETRY_ENABLED=0` before launching DDA to suppress telemetry and its credential lookup from the first command. This does not change saved consent. Enabling telemetry in the environment cannot override a saved opt-out.

-----

::: dda.telemetry.manager.TelemetryManager
    options:
      members:
      - enabled
      - log
      - trace

::: dda.telemetry.writers.log.LogTelemetryWriter
    options:
      members:
      - write

::: dda.telemetry.writers.trace.TraceTelemetryWriter
    options:
      members:
      - span
