# Browser forwarding

-----

When a command inside a developer environment opens a URL, for example `ddtool auth login`, `dda` forwards it to your host's default browser. It also handles the sign-in redirect that has to come back to a service running inside the environment.

This works for [Linux containers](#linux-containers) and [Hyper-V virtual machines](hyper-v.md).

## How it works

One **browser proxy** runs on the host and is shared by every developer environment. Each environment has a small helper that sends the links it is asked to open to the proxy over HTTP. The proxy opens them in the host's default browser.

```
Environment                            Host
──────────────────────────────         ──────────────────────────────────────
tool opens a URL
  └─ helper
       └─ HTTP → proxy  ────────────► 1. detect OAuth redirect_uri → localhost:{port}
                                       2. set up an SSH tunnel for the callback port
                                       3. open the URL in the host browser
                                            │
Sign-in redirects to                        │ SSH tunnel
  localhost:{callback_port}   ◄─────────────┘
  (forwarded into the environment)
```

For sign-in flows, the proxy looks for a `redirect_uri` that points at `localhost`. It opens an SSH tunnel for that port before it opens the browser, so the redirect from the identity provider reaches the service waiting inside the environment.

### Linux containers

Each container has a small `xdg-open` script mounted at `/usr/local/bin/xdg-open`. It reaches the proxy through `host.docker.internal`, and the proxy tunnels back to the container's SSH port.

### Hyper-V virtual machines

The VM has a helper registered as a browser named **DDA Browser** and as `BROWSER`. It reaches the proxy over the virtual network. See [how to use a Hyper-V virtual machine](hyper-v.md).

### Security

Requests from a VM carry a token that `dda` generated for that environment. The proxy maps the token to a fixed SSH destination, so a request with a token can never choose where the proxy connects, and requests with an unknown token are rejected. Requests from containers carry no token and are accepted from any address that can reach the proxy's port. The proxy only opens `http` and `https` links.

## Manage the proxy

You rarely need to, because starting an environment starts the proxy when it is not running. These commands are for checking on it or recovering it:

```
dda self browser-proxy status
dda self browser-proxy start
dda self browser-proxy stop
dda self browser-proxy log
```

`status` shows whether the proxy is answering, its process IDs, and the environments registered with it. The port is fixed, because each environment has it built in.

## Lifecycle

The proxy keeps running when an environment stops, so the other environments are unaffected. Stopping or removing an environment only removes its own registration.

On Windows, starting a Hyper-V environment also adds a scheduled task that starts the proxy when you sign in, so it comes back after a restart. Removing the last Hyper-V environment removes the task.
