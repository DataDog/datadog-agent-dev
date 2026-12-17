# How to use a Hyper-V virtual machine as a developer environment

-----

The `hyper-v` environment type turns a Hyper-V virtual machine you already have into a developer environment. Links that tools open inside the VM, such as the browser step of `ddtool auth login`, open in your host's default browser instead, and the sign-in redirect finds its way back into the VM.

`dda` never creates, powers off, or deletes the VM. Starting the environment turns the VM on if it is off.

## Before you start

- A Windows host with Hyper-V. The first start needs a terminal that is running as administrator when it has to create the virtual switch that gives the VM a fixed address. Once the switch exists, every command works for a member of the `Hyper-V Administrators` group, after you sign out and back in, so you can start the VM and go.
- A VM that has Windows as its operating system. It is started for you if it is off.
- A guest administrator user name and password. You are asked for them once and they are never stored.

## Start the environment

1. Run the command with the name of your VM. If you leave out `--vm`, you are asked to choose from a list.

    ```
    dda env dev start -t hyper-v --vm "Windows Server 2022"
    ```

    If the VM is off, `dda` starts it and waits for the guest to boot.

1. When prompted, enter the guest administrator user name and password.

    `dda` then prepares the VM. It makes sure an SSH server is running, creates a key just for this environment, installs a small helper that forwards links, and gives the VM a fixed address. When it prints `Environment ready`, you are done with the password. Later starts use the key and ask for nothing.

/// tip
To skip `-t hyper-v` on every command, run `dda config set env.dev.default-type hyper-v`.
///

## Choose the browser inside the VM

This step is only needed if the VM's user has already picked a default browser, which `dda` tells you when it happens. Windows protects that choice, so it has to be changed by hand once.

1. In the VM, open **Settings** > **Apps** > **Default apps** > **DDA Browser**.
1. Select **Set default**.

This makes **DDA Browser** the default for both `HTTP` and `HTTPS`.

Tools that read the `BROWSER` environment variable, such as Python's `webbrowser` module and the GitHub CLI, use the helper without this step.

## Check that it works

Open the VM's console with `dda env dev gui -t hyper-v`, or use a remote desktop connection. Then, in the VM's desktop session, open any link:

```
Start-Process https://example.com
```

The page opens in your host's browser. If it opens in the VM instead, see [troubleshooting](#troubleshooting).

/// note
Run this in the desktop session and not over SSH. A command run over SSH is not part of your desktop and does not behave like a link you click.
///

## Use the environment

These are the same commands as for any other [developer environment](../../reference/cli/commands.md#dda-env-dev).

| Command | What it does |
| --- | --- |
| `dda env dev status -t hyper-v` | Shows whether the environment is started and its address. |
| `dda env dev shell -t hyper-v` | Opens an SSH shell in the VM. |
| `dda env dev run -t hyper-v -- <command>` | Runs a command in the VM. |
| `dda env dev gui -t hyper-v` | Opens the VM's console in Virtual Machine Connection. This needs no network access to the VM. |
| `dda env dev stop -t hyper-v` | Stops forwarding links. The VM keeps running. |
| `dda env dev remove -t hyper-v` | Removes the environment from the host, including its key and its link forwarding. The VM keeps running, and what `dda` changed inside it [stays](#what-changes-in-the-vm). |

/// note
This type does not manage your code. It does not offer the `--repo` and `--clone` options, and `dda env dev code` and `cache` are not available for it. Clone any repositories inside the VM yourself.
///

After a restart of your computer or the VM, run `dda env dev start -t hyper-v`. It turns the VM on if needed, finds it again, refreshes what it set up, and asks for no password. If `status` still shows the environment as started, which happens when the VM kept running, run `dda env dev stop -t hyper-v` first.

## Move to a different VM

An environment is tied to the VM it was created for, and options given on the command line cannot be changed afterwards, so use a different VM by removing the environment and creating a new one.

1. Stop and remove the environment. This needs it to be started, and if it is already stopped use `dda env dev remove -t hyper-v` instead.

    ```
    dda env dev stop -t hyper-v -r
    ```

1. Create the environment for the other VM.

    ```
    dda env dev start -t hyper-v --vm "Build VM"
    ```

To keep both VMs instead, give each environment its own ID with `--id`. Environments with different IDs share the same link forwarding, and every command that follows must name the one you mean.

```
dda env dev start -t hyper-v --id build --vm "Build VM"
dda env dev status -t hyper-v --id build
```

## What changes in the VM

Starting an environment changes the VM. Removing the environment undoes only the network adapter that `dda` attached, and the virtual switch it created when no VM uses it any more, and nothing else.

- OpenSSH server is installed if it is missing, set to start automatically, and allowed through the VM's firewall.
- A key that is made for the environment, named `dda-<ID>`, is added to the administrators' authorized keys.
- A helper is added in `C:\ProgramData\dda`, together with its registration as the browser named **DDA Browser** and as the `BROWSER` environment variable.
- The VM gets a fixed address on the [virtual switch](#choose-the-virtual-switch), and a network adapter on that switch if it had none. A generation 1 VM has to be turned off for the adapter to be added, because Hyper-V cannot add one to a running VM of that kind.

Because the helper stays behind, a link opened in the VM after the environment is removed is not forwarded and does nothing.

/// tip
Before you start an environment for a VM that matters, take a Hyper-V checkpoint of it. Reverting to the checkpoint removes every change above.
///

## Forward only some links

By default every link is forwarded. To forward only sign-in pages, list their hosts when you start the environment.

```
dda env dev start -t hyper-v --forward-host sso.example.com --forward-host "*.awsapps.com"
```

A pattern is either an exact host or `*.domain` for any subdomain of the domain, which does not include the bare domain itself. Links that do not match open in the VM's own browser, and `*` forwards everything again.

To make the setting permanent, add it to your `dda` configuration:

```toml
[envs.hyper-v]
forward_host = ["sso.example.com", "*.awsapps.com"]
```

Run `dda env dev start -t hyper-v` to apply a change in the configuration, after `dda env dev stop -t hyper-v` if the environment is started.

## Choose the virtual switch

The VM needs an address that does not change, so `dda` connects it to an Internal virtual switch with a fixed address. You usually do not need to do anything:

- If the VM is already on an Internal switch with a fixed address, such as one you set up by hand, `dda` uses it as it is.
- Otherwise `dda` creates a switch named `dda` and attaches the VM to it.

To use a particular switch, name it. It is created if it does not exist.

```
dda env dev start -t hyper-v --switch Lab
```

Switches that `dda` creates are marked `Managed by dda` in their Hyper-V notes, and any environment may remove one when it is removed or moved to another switch and no VM uses the switch any more. A switch you created is never removed, and `dda` only detaches an adapter that it attached itself.

## Options

| Option | Configuration key | Purpose |
| --- | --- | --- |
| `--vm` | `vm` | The VM to use. You are asked when omitted. |
| `--switch` | `switch` | The Internal switch that gives the VM a fixed address. |
| `--forward-host` | `forward_host` | A host pattern to forward. May be given several times. |

Options given on the command line only take effect when the environment is first created. To change one later, set it in the configuration file as shown above.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `Hyper-V denied access` | Run the command in an administrator terminal, or add your user to the `Hyper-V Administrators` group and sign out and back in. |
| A link opens in the VM instead of on the host | Check that **DDA Browser** is the default browser in the VM, which you set with **Set default** under **Settings** > **Apps** > **Default apps** > **DDA Browser**, and that the link's host is not left out by `--forward-host`. |
| Nothing opens and nothing is logged | Check that the proxy is running with `dda self browser-proxy status`. `dda self browser-proxy start` starts it. If it is running, your firewall may be blocking the VM. `dda` does not add a firewall rule, so allow inbound TCP on the proxy's port, which `status` shows, for the VM's switch. |
| You want to see what the proxy received | Run `dda self browser-proxy log`. |
| `ddtool` prints a code instead of opening a browser | `ddtool` chooses a mode that needs no browser when it runs over SSH. Run it in the VM's desktop session, or add `--mode auth-code`. |
| Links stopped being forwarded after a restart | Run `dda env dev start -t hyper-v`, after `dda env dev stop -t hyper-v` if `status` shows the environment as started. |
| A generation 1 VM cannot get the fixed address | Turn the VM off and run `dda env dev start -t hyper-v` again, because Hyper-V can only add a network adapter to a generation 1 VM that is off. |

For how links get from the VM to your browser, see [browser forwarding](browser-forwarding.md).
