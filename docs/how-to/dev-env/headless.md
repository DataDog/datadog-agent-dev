# Run a headless Linux development container

Use a headless image when the container engine is the only available connection. Configure the environment before creating it.

```toml
[envs.linux-container]
headless = true
image = "example.org/team/dev:headless"
shell = "bash"
```

Run `dda env dev start` from the checkout. Use `dda env dev run -- <command> [args...]` to pass literal arguments. For shell expansion, explicitly run a shell such as `bash -c`. Use `dda env dev shell` to enter the configured shell. The environment retains its settings on restart. To change them, remove the stopped environment and create it again.

DDA saves the settings as soon as it creates the container. If initialization stalls, use `dda env dev stop` to stop it or `dda env dev stop -r` to remove it. If the container was removed outside DDA, the next start uses the current configuration and command-line options.

Headless containers use native init and exec. They mount local repositories and an instance directory for file transfers. Their data and cache volumes are separate from the SSH environment. DDA skips remote cloning, SSH editor support, shared shell files, host credential mounts, browser forwarding, socket forwarding, proxy inheritance and port publishing. Explicit mounts still apply. SSH remains the default for ordinary environments.

After you remove a container, `dda env dev cache size` and `dda env dev cache remove` still use that instance's last engine, mode and architecture. Creating a new container for the instance changes which cache these commands manage.

## Image requirements

The image must provide the `dd` user, the selected shell, and the tools on the container's default `PATH`. Its entrypoint must honor `HOST_UID` and `HOST_GID` when supplied, initialize the mounted directories, and stay running. After successful initialization on **each** start, write `ready` to `/run/dda/ready`. DDA mounts a fresh tmpfs at `/run/dda` and checks the file as `dd`. Exit with a nonzero status and a diagnostic on initialization failure.

For automated callers, set `DDA_INTERACTIVE=0` and `DDA_TELEMETRY_ENABLED=0` on the host before the first command. Configure the image independently.
