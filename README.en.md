# NativeLab

[Português](README.md) | [English](README.en.md)

**Current platform: Linux only.** Isolation depends on user, PID, IPC, network,
and UTS namespaces, as well as bubblewrap.

> [!CAUTION]
> **NativeLab is an experimental, unaudited, and potentially dangerous proof
> of concept. Do not treat it as a security boundary for malware, unknown
> installers, hostile dependencies, or valuable data.**

## Why NativeLab exists

NativeLab started from a practical problem in using coding agents for
development and testing.

An agent may be sandboxed while editing a project, but real development
workflows frequently require processes that outlive a single command:

- Vite/Astro development servers;
- browser automation with Playwright;
- GUI applications under Xvfb;
- test databases and local services;
- native applications that need to communicate over localhost.

A common solution is to start these processes outside the agent sandbox. This
creates an authority gap:

```text
sandboxed agent
    |
    | modifies project files
    v
user approves "npm run dev" outside the sandbox
    |
    v
dev server / hot reload executes project code
with the user's normal host permissions
```

This is especially undesirable when project contents may be untrusted or
influenced by external input. A prompt injection, malicious dependency,
generated file, or compromised repository could affect code that is later
executed through an apparently legitimate development action. Approval is also
weak evidence of intent: starting a development server is a normal and expected
action during testing.

NativeLab moves the development workload into a persistent sandbox:

```text
                 NativeLab session
             ┌────────────────────────┐
Codex ───────►│ dev server             │
              │ browser / Playwright   │
              │ Xvfb / native app      │
              │ test processes         │
              │ private localhost      │
             └────────────────────────┘
                        │
                 no host network
                 no real user home
                 restricted filesystem
```

Processes inside the same session can communicate normally, including through
localhost, while remaining isolated from the host and the Internet. The
intended property is roughly:

```text
Authority(workload) <= Authority(NativeLab session)
```

Running another test process should not implicitly grant additional host
authority. Operations that genuinely expand authority — such as exposing
another host directory or enabling external networking — belong in trusted
NativeLab policy rather than project-controlled configuration.

This motivation drives the project's main design decisions:

| Decision | Intended property |
| --- | --- |
| host-only configuration | the project cannot grant powers to itself |
| current workspace RW | development remains functional |
| other trusted projects RO | references and dependencies without modification |
| real HOME absent | browsers and applications do not inherit personal credentials |
| private `/run` | desktop-session sockets and agents are not exposed |
| private localhost | Vite and Playwright communicate without reaching the host |
| no Internet | the process under test receives no implicit egress |

### Threat model

The primary goal is to prevent accidental capability escalation and capability
laundering in agent-driven development workflows. NativeLab is not intended to
be a hardened virtual-machine boundary for running arbitrary malware.

The design deliberately prefers:

```text
"this program does not work inside the sandbox"
```

over:

```text
"run it outside the sandbox so the test works"
```

The latter fallback is exactly what NativeLab was created to avoid.

### Example workflow

```text
Codex
  ├─ native-lab run -- bash -c 'cd web && npm run dev'
  │      └─ Astro/Vite :4321
  │
  └─ Playwright MCP
         └─ native-lab run playwright-mcp
                └─ Chromium
                     └─ http://localhost:4321
```

Both commands enter the workspace's same persistent `bubblewrap` session, so
they share the same namespaces and private localhost. They enter through
OpenSSH over a Unix socket:

```text
native-lab run npm run dev
                    │
                    │ same session / 127.0.0.1
                    ▼
native-lab run npx @playwright/mcp ...
```

SSH transports stdin, stdout, stderr, EOF, and exit status. There is no custom
daemon protocol, pipe multiplexer, or tmux.

## The security warning, without euphemisms

This PoC substantially reduces what a process can see, but it still shares the
kernel and several selected host resources. A bug in the kernel, bubblewrap,
the parser, the scripts, or the mount composition can break its assumptions.

In particular:

- the current workspace is persistent and read-write; executed code can modify
  or delete nearly any file in it, except for masked metadata;
- `.env`, `*.pem`, `*.key`, and other secrets in the current workspace are
  deliberately accessible;
- `~/.npm-global` and `~/.npm`, when present, are mounted read-only. This
  prevents sandbox persistence but allows reading and executing content that
  already exists in those directories;
- `extra_read_only` can expose any data the user places there;
- `/etc` is a read-only view of the host and may contain information readable
  by the user;
- trusted projects are filtered by names/globs, not by content classification.
  A secret with an unexpected name remains visible;
- read-only access prevents writes from the sandbox but does not create an
  immutable snapshot. A host process may still change a mounted source during
  the session;
- lack of Internet access reduces exfiltration paths, but data can still be
  written to the workspace, sent to another process on the session's localhost,
  or printed;
- the shared control plane is writable by the sandbox itself. Code inside it
  can take down the socket, destroy ephemeral keys, or cause denial of service;
- there are no cgroups, quotas, CPU/memory/process limits, custom seccomp,
  custom Landlock, pidfd, or fork-bomb protection;
- there is no VM isolation: every process uses the host kernel;
- the implementation is shell + Python and has not received a security audit.

Use it only with disposable or version-controlled workspaces, keep backups, and
run only code whose risk you accept. Failure to create any essential property
aborts startup; there is no fallback to direct host execution.

## Filesystem policy v4

The root is no longer `--ro-bind / /`. It starts empty with `--tmpfs /`, and
only explicitly allowed sources are mounted:

| View inside the session | Policy |
| --- | --- |
| `/bin`, `/sbin`, `/usr`, `/etc`, `/lib`, `/lib64` | host RO, when present |
| `/nix/store`, `/run/current-system/sw` | host RO, when present |
| `~/.npm-global`, `~/.npm` | host RO, when present |
| canonical current workspace | host RW |
| `.git`, `.agents`, `.codex` in the workspace | DENY |
| imported trusted projects | host RO with additional masks |
| remainder of the real HOME | not mounted |
| HOME's logical pathname | private RW tmpfs |
| `/tmp`, `/run`, `/dev/shm` | private RW |
| `/proc` | new procfs for the PID namespace |
| `/dev` | minimal set created by bubblewrap |
| `/var`, `/home`, and other trees | absent unless explicitly mounted |

HOME keeps the pathname returned by `getpwuid(3)`, for example
`/home/fabio`, but its contents start private and empty. The npm mounts are
applied on top of this HOME. Therefore symlinks such as
`~/.npm-global/bin/npm -> ../lib/node_modules/...` continue to work without
exposing the rest of HOME.

`XDG_RUNTIME_DIR` inside the session is `/run/user/$UID`, privately created
with mode `0700`. It is not the host's `$XDG_RUNTIME_DIR`. Therefore D-Bus,
Wayland, PipeWire/PulseAudio, gpg-agent, ssh-agent, and host X11 sockets do not
cross the boundary. `/dev/shm` is also private, allowing a browser/Xvfb to run
without sharing the host's POSIX memory.

### Current workspace

The result of `realpath "$PWD"` is the only persistent RW root. Secrets that
belong to the active work remain available:

```text
.env                 accessible
cert.pem              accessible
private.key           accessible
.git                  denied
.agents               denied
.codex                denied
```

For existing protected paths, NativeLab validates type and identity and
applies an opaque mount. Symlinks at these locations cause startup to fail
closed.

When `.git`, `.agents`, or `.codex` does not yet exist, bubblewrap needs a real
mountpoint beneath the RW bind. The solution chosen for this PoC is visible on
the host: NativeLab creates an **empty temporary directory** with that name and
keeps it for the duration of the session. Inside the sandbox it is covered by a
mode `000`, read-only tmpfs, so it cannot be read or receive persistent content.

Ownership of these placeholders is recorded under
`$XDG_RUNTIME_DIR/native-lab/synthetic-mounts/`. `stop` removes a placeholder
only if it is still empty, has the expected identity, and has no other active
holder. Multiple sessions are reference-counted. After `SIGKILL`, the next
policy resolution discards markers for dead PIDs and recovers the state. If the
path changed type or gained content, NativeLab fails closed and does not delete
it.

Operational consequence: while a session is alive, host tools will see these
empty directories in the workspace. This is an accepted and documented PoC
limitation, not an invisible implementation detail.

### Trusted Codex projects

By default, NativeLab reads the configured global config and recognizes this
format:

```toml
[projects."/mnt/projects/Projects/project-a"]
trust_level = "trusted"

[projects."/mnt/projects/Projects/project-b"]
trust_level = "untrusted"
```

Only tables under `projects` whose `trust_level` is exactly `"trusted"` are
imported. Paths are expanded, canonicalized, deduplicated, and must exist. The
current workspace retains RW precedence. `/`, HOME, and any ancestor that
would expose all of HOME are ignored with a warning.

Each imported project is RO. The following paths are denied:

```text
.git
.agents
.codex
```

There are no default extension-based blocks: certificates, test keys and `.env`
in trusted projects remain readable, read-only. The user’s `.ssh` and `.gnupg`
are excluded from the isolated HOME by default. With no configured globs,
there is no recursive sensitive-file scan.

`filesystem.trusted_project_allow_paths` accepts absolute or `~/` paths to
files and directories exempt from configured deny globs. Directories include
their descendants; exceptions neither grant write access nor remove project
root metadata protection. Example:

```toml
[filesystem]
extra_trusted_project_deny_globs = ["**/*.key"]
trusted_project_allow_paths = ["/path/project/tests/certs"]
```

Configured glob matches are expanded on the host before `bwrap` with `rg --files --hidden
--no-ignore`. A match that is a symlink or another unexpected object aborts the
session. There is no silent fallback that broadens access.

## Trusted configuration

The only NativeLab config it looks for is:

```text
${XDG_CONFIG_HOME:-$HOME/.config}/native-lab/config.toml
```

Workspace configuration is not read, there is no `--config`, and
`NATIVE_LAB_CONFIG` does not exist. When present, the file must be regular,
owned by the user, not be a symlink, and not be writable by group/others.

Equivalent defaults:

```toml
version = 1

[codex]
import_trusted_projects = true
config_path = "~/.codex/config.toml"

[filesystem]
extra_read_only = []
extra_trusted_project_deny_globs = []
trusted_project_allow_paths = []
```

`extra_read_only` adds paths to the defaults; it does not replace them. There
is no `extra_read_write`: the workspace remains the only persistent RW root.
`extra_trusted_project_deny_globs` adds globs relative to each trusted project.
`~` and `~/...` are expanded without `eval` using the real HOME.

Example:

```toml
version = 1

[codex]
import_trusted_projects = true
config_path = "~/.codex/config.toml"

[filesystem]
extra_read_only = ["~/sdk-reference"]
extra_trusted_project_deny_globs = ["**/*.secret", "**/credentials.json"]
```

Both this file and the Codex config are parsed by `python3` with `tomllib`. The
helper produces canonical JSON and NUL-delimited arguments; it never generates
shell code for `eval`.

## Per-workspace AMD GPU access

GPU access is opt-in in trusted host configuration. Project files,
`AGENTS.md`, and Codex trust cannot authorize it. Version 1 configs remain
compatible without GPU access; migrate by setting `version = 2` and adding:

```toml
version = 2

[gpu]
default = "none"

[gpu.workspaces."/mnt/projects/Projects/gpu-project"]
provider = "amd"
features = ["graphics", "compute"]
devices = "auto"
readonly_roots = ["/opt/amdgpu", "/opt/rocm-6.4.2"]
```

These prefixes describe one real installation, not defaults. Use directories
present on your host; diagnostics report libraries and mount coverage.
AMD graphics does not require an installed ROCm SDK.

- `graphics` exposes selected render nodes for OpenGL/EGL/Vulkan.
- `compute` exposes selected render nodes plus `/dev/kfd` for ROCm/HIP.
- Features can coexist. An empty list or no workspace entry disables GPU
  access, including its additional mounts.
- `devices = "auto"` requires exactly one physical AMD GPU; `"all"` authorizes
  all of them. A list such as `["0000:0b:00.0"]` selects full PCI addresses.
  All render nodes associated with a selected GPU, including partitions,
  are recorded. `renderD128` is not a permanent physical identity.
- `readonly_roots` defaults to `[]` and applies only with active GPU access.
  Additional roots are explicit, read-only and deduplicated; mounting all of
  `/opt` is rejected. Prefix symlinks retain their canonical target. External
  dependencies need their own authorization and are never mounted implicitly.
  Runtimes in `/usr` or the workspace can also be used.

Workspace keys must be absolute and are canonicalized like `realpath "$PWD"`.
Matching is exact, without inheritance by child directories. Conflicting
aliases, unknown keys, wrong types and invalid features fail explicitly.
`nvidia` is reserved and returns **provider not yet implemented**; there is no CUDA.

The provider binds only individually authorized render nodes. It never binds
the entire `/dev/dri`, `card*`, framebuffer or `/dev/mem`. Compute requires
accessible KFD. Device type, identity, PCI/vendor/driver and actual `O_RDWR`
access are checked during resolution, before mounting and inside bootstrap.
A changed identity prevents workloads from starting.

With GPU enabled, **the full `/sys` is mounted read-only**, exposing metadata
about other devices, PCI, CPU/NUMA and KFD topology. This increases host
visibility. `/run/udev/data` is not additionally mounted: tested Mesa/ROCm
workloads worked without it. `/usr`, `/lib`, and `/etc` already supply system
libraries, loaders and ICD manifests and are not redundantly mounted.

No Vulkan driver is forced. `VK_DRIVER_FILES`, `ROCR_VISIBLE_DEVICES`,
`HIP_VISIBLE_DEVICES`, `ROCM_PATH`, and `LD_LIBRARY_PATH` are not automatically
inherited. Programs can receive explicit variables through `native-lab run
env ...`; visibility variables never replace device-node restrictions.

```bash
native-lab doctor gpu                  # host/config only; no session created
native-lab run true                    # start the current-policy session
native-lab doctor gpu --session        # also test via SSH; never starts a session
native-lab run vulkaninfo --summary
native-lab run env EGL_PLATFORM=surfaceless eglinfo -B -p surfaceless
native-lab run /opt/rocm-6.4.2/bin/rocminfo
native-lab run /opt/rocm-6.4.2/bin/hipconfig --full
```

`doctor` separates authorization, device opening, libraries/manifests and
runtime checks; default diagnostics do not prove acceleration. `--session`
checks an existing current-policy session and detects software rendering.
Neither `rocminfo` nor `hipconfig` proves HIP kernel execution. The hardware
smoke compiles and executes a kernel and validates results inside NativeLab:

```bash
timeout 240 ./native-lab-gpu-smoke.sh --require-hardware \
  --readonly-root /opt/amdgpu --readonly-root /opt/rocm-6.4.2
```

Host permissions must allow read/write access through `render`/`video` groups
or an appropriate ACL. Effective access must be tested after user namespace
and SSH transitions; unmapped groups can display as `65534` while remaining
effective. KFD worked on the tested host without an individual ACL or group
changes. If another machine needs ACL/udev changes, these are explicit external
administrative prerequisites. NativeLab never changes permissions, ACLs,
memberships or capabilities automatically.

The GPU remains shared with the host: no exclusivity, VRAM quota, performance
isolation or protection from driver resets/hangs is provided. Driver ioctls
expand the kernel attack surface. `graphics` also permits computation through
graphics APIs; features describe exposed resources, not allowed algorithms.
Host X11/Wayland and external networking remain unavailable. Virtual displays
such as Xvfb can run inside the session and need their own renderer checks.


On the tested AMD host, Xvfb + GLX selected `llvmpipe` (`Accelerated: no`),
and `glxgears` opened a CPU-rendered window. `vkcube` found the Radeon but failed
with `No DRI3 support detected` and could not present its window.
`direct rendering: Yes` alone does not prove hardware acceleration. Xvfb uses a
memory framebuffer without the DRI3 integration required by this path.
Exposing `/dev/dri/renderD*` does not turn Xvfb into an accelerated server.
Surfaceless EGL and Vulkan without presentation are separate tests; accelerated
windows will require validating another server/compositor inside the session.

The resource contract separates discovery, authorization, mounts and diagnostics.
A future NVIDIA provider may adopt CDI/Container Toolkit concepts, but must
resolve UVM, matching libraries, UUIDs and its own capabilities. Workspace CDI
specifications or hooks will never be trusted authorization sources.

## Per-workspace USB access

USB is opt-in in the trusted host config (`~/.config/native-lab/config.toml`,
or `$XDG_CONFIG_HOME/native-lab/config.toml`). Version 1 remains valid without
USB; use version 2 for USBFS access through libusb/PyUSB:

```toml
version = 2

[usb]
default = "none"

[usb.workspaces."/path/to/workspace"]
on_disconnect = "stop-session"
devices = [
  { name = "hantek", vid = "0783", pid = "5725", required = true }
]
```

Append the table to your existing config, preserving other authorizations.
Workspace paths are absolute and canonicalized, with no inheritance for
children. Missing authorization or `devices = []` disables USB. Each rule
requires `name`, `vid` and `pid`; IDs are four-digit hexadecimal strings.
Optional `serial` and `port` filters are cumulative; for example,
`port = "1-6.5"`. Port topology can change with host changes and is not a
permanent serial identity. Without additional filters, exactly one matching
device must exist. Ambiguity, duplicate names, overlapping selections and
user-supplied `/dev/...` paths are rejected.

`required` defaults to `true`. Setting it to `false` permits initial absence,
but never permission or identity failures. Absent optional devices are not
added to running sessions; a subsequent invocation resolves the policy again.
`on_disconnect` only accepts `"stop-session"` (the default), including for
optional devices that were mounted.

Only authorized `/dev/bus/usb/BBB/DDD` nodes are mounted. GPU and USB share a
read-only `/sys`: libusb enumeration can expose metadata about other devices,
but their USBFS nodes remain inaccessible. `/run/udev`, `/dev/ttyUSB*` and
`/dev/ttyACM*` are not mounted. USBFS authorization permits device operations,
not only descriptor reads. Host permissions must allow `O_RDWR`; NativeLab
does not modify modes, groups, ACLs or udev rules.

Active USB requires pyudev and libudev in the **system Python** invoked with
`-I` (`python3-pyudev` on Debian/Ubuntu). Applications and diagnostics need
libusb 1.0 (`libusb-1.0-0`). Installing pyudev only in a workspace venv does
not satisfy the host watcher. Disabled USB does not require pyudev. If all authorized devices are optional and absent, doctor validates disabled USB without requiring pyudev or libusb.

The watcher subscribes before Bubblewrap starts, then reconciles identity.
The host, bootstrap and SSH process validate identity and opening. Removal,
identity changes, lost access or watcher failure stop the entire session,
including agents inside it. Additional reconciliation runs every second;
revocation is not an instantaneous kernel guarantee. The supervisor independently checks a heartbeat refreshed only after successful reconciliation and stops the session when it is older than 5 seconds. There is no live remount,
transparent reconnection or automatic retry of interrupted commands. The next
`run` rediscovers devices. Multiple sessions may share a device; applications
must coordinate conflicting use/interface claims.

```bash
native-lab doctor usb                # host/config diagnostics; creates no session
native-lab run true                  # start the authorized session
native-lab doctor usb --session      # watcher, mounts and libusb over SSH
native-lab status
native-lab stop --all                # works with missing hardware/invalid config
```

`doctor usb` checks each rule, ambiguity, presence, sysfs identity, opening
permissions, monitor initialization and libusb availability. It reports
per-device errors and permission guidance. `--session` requires an existing
session with the current policy; it checks exposed nodes, enumerates, opens
and reads descriptors with libusb, without claims, resets, driver detaches or
Hantek protocol commands. Failures return nonzero. Host-only diagnostics do
not prove namespace/SSH access. After disconnection, inspect `daemon.log` and
the revocation reason listed alongside other sessions.

Hardware-independent tests:

```bash
python3 -m unittest -v tests.test_usb tests.test_usb_watch tests.test_usb_integration
```

The physical smoke requires explicit opt-in and uses temporary config/runtime,
leaving your config intact. It tests access, shared sessions, reuse and an
unauthorized workspace:

```bash
./native-lab-usb-smoke.sh --require-hardware 0783 5725
# Optionally constrain the port:
./native-lab-usb-smoke.sh --require-hardware 0783 5725 1-6.5
```

Without `--require-hardware`, it exits 77 (not run). To test disconnection
manually, start `native-lab run sleep 120` in an authorized workspace, unplug
the device and inspect termination/logs. Reconnect, then run `native-lab run
true` and `native-lab doctor usb --session`. Tests never automatically reset
or disconnect physical hardware.

## Policy digest and session identity

`POLICY_VERSION=4`, `MANIFEST_VERSION=3`. Before choosing a session, the launcher resolves and
sorts:

- RW and RO roots;
- trusted projects;
- concrete masks and DENY rules;
- protected metadata;
- relevant config options.

The canonical JSON is hashed with SHA-256 to form `POLICY_DIGEST`. The session
ID uses:

```text
workspace + NUL + profile + NUL + policy_version + NUL + policy_digest
```

Therefore adding/removing Codex trust or changing `extra_read_only` produces a
different ID and does not reuse a sandbox created under previous authorization.
The resolved manifest and summary remain in the runtime directory; `status`
shows the digest, number of RO roots, and trusted projects.

An old session does not retroactively lose its mounts when configuration
changes. `run` and `status` report other-policy holders for this workspace.
`stop` stops the current-policy session; **`stop --all` stops every verifiable
session of the current canonical workspace**, even with invalid configuration
or a removed GPU. Enumeration uses saved manifests and validates the hash,
PID, start time and option/value pairs. Unverifiable identities are never
signaled; similar workspace names do not match.

## Environment and host-side TCB

`bwrap` uses `--clearenv`. Each CLI or MCP workload gets a fresh selection of
the invoking process's exported variables after session bootstrap. The default
allowlist covers `PATH`, CMake, pkg-config, `CXX_MODULE_PATH` for `cxx_execute`,
`XDG_DATA_DIRS`, compiler and toolchain selectors, and build/link flags.
For MCP, the invoking process is the MCP server.

In the user config, `[environment]` supports `inherit_dev = false` to
disable the default allowlist and `inherit = ["SDK_ROOT"]` to extend it.
`[environment.set]` overrides inherited values and `unset` in `[environment]`
removes values after overrides. Native Lab keeps its private and reserved
variables under its own control. Cloud credentials and tokens are outside the
default allowlist. The environment policy is included in the session digest.

Use `[filesystem].extra_read_only` to authorize access to an SDK prefix.
Run `native-lab doctor env` to check variable sources and path diagnostics
without printing their values.

The caller's PATH is not used to build the sandbox. `bwrap`, `ssh`, `socat`,
`python3`, `rg`, `nohup`, and `flock` are resolved through a fixed host-side
PATH, canonicalized, and rejected if they are inside the workspace. SSH ignores
the client's personal config with `-F /dev/null`.

Preserving the remote PATH allows `~/.npm-global/bin/npm` and `npx` to run, but
does not guarantee that every component on that PATH has been mounted. An
`npm install -g` into the host prefix failing read-only is expected behavior.
Without Internet access, `npx -y` only works when the required package is
already available.

## Namespaces, networking, and capabilities

The holder requires:

```text
--unshare-user --unshare-pid --unshare-ipc
--unshare-net  --unshare-uts --new-session
--cap-drop ALL --die-with-parent
```

Loopback works between processes in the same session. The host's localhost is
not visible, the session is not visible through the host's localhost, and
there is no route to the Internet.

Capabilities are currently always dropped. GDB may work in some cases without
`CAP_SYS_PTRACE`, depending on UID, parent/child relationship, Yama, and
seccomp. Programs that truly require ptrace or another capability will need an
explicit future profile and a new policy fingerprint; this PoC does not yet
offer that customization.

## Requirements and installation

- Linux with user namespaces and network namespaces enabled;
- Bash 5.1+;
- Python 3.11+ (`tomllib` in the standard library);
- bubblewrap, socat, and ripgrep;
- OpenSSH client and server;
- `flock`, `realpath`, `sha256sum`, `stat`, `awk`, and standard Unix tools;
- a valid `$XDG_RUNTIME_DIR`.

Keep these files together and executable:

```text
native-lab
native-labd
native-lab-session
native-lab-policy.py
native_lab_gpu.py
native-lab-gpu-probe.py
native_lab_usb.py
native-lab-usb-watch.py
native-lab-usb-probe.py
```

`XDG_RUNTIME_DIR` must be absolute, exist, belong to the user, have mode `0700`,
and be writable/searchable. Absence or different permissions cause an explicit
error.

## Usage

In the exact directory that should be RW:

```bash
native-lab run COMMAND [ARGS...]
native-lab status
native-lab stop
native-lab stop --all
native-lab doctor gpu
native-lab doctor gpu --session
```

Examples:

```bash
native-lab run npm run dev
native-lab run curl http://127.0.0.1:5173
native-lab run -- sh -c 'exit 37'
echo "$?"
# 37
```

The default mode uses `ssh -T`: there is no PTY, stdin passes through, stdout
and stderr remain separate, and the exit status is preserved. Arguments use
careful POSIX quoting. A future `native-lab-exec` could replace this layer with
serialized argv and `execve(2)`.

TTYs, full-screen applications, and password prompts are outside this stage.

### The boundary is `native-lab`, not the shell line

The `native-lab` launcher is part of the TCB and must be started on the host.
After validating/creating the session, it sends the SSH process only the
arguments received after `native-lab run`. This does not automatically make
the rest of a compound shell line run inside the sandbox.

> [!WARNING]
> Unprotected metacharacters are interpreted by the host shell before
> NativeLab receives the arguments. Therefore, this command is dangerous:
>
> ```bash
> native-lab run npm test && npm run build
> ```
>
> Only `npm test` goes through NativeLab; if it succeeds, `npm run build` is
> started directly by the host shell.

To run the entire compound operation inside the session, pass the shell
program and its script as arguments to `native-lab run`:

```bash
native-lab run -- sh -c 'npm test && npm run build'
```

The same caution applies to `||`, `;`, pipes, redirections, command
substitutions, and globs. In the examples below, `consumer`, the redirection,
`probe`, and the `*.js` expansion belong to the outer shell, not NativeLab:

```bash
native-lab run producer | consumer
native-lab run command > /tmp/result.log
native-lab run echo "$(probe)"
native-lab run tool *.js
```

Prefer direct argv for a single process. When shell syntax is needed, place the
entire expression in a protected string passed to `sh -c` or `bash -c`. Host
approval should cover the trusted NativeLab launcher, with no adjacent commands
outside it.

### Configuring Playwright MCP in Codex

The Playwright MCP server can be started directly inside the workspace session.
Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.native_lab_playwright]
command = "native-lab"
args = [
    "run",
    "playwright-mcp",
    "--isolated",
    "--output-dir", ".playwright-mcp",
    "--viewport-size", "1920x1080",
    "--allowed-hosts", "127.0.0.1,localhost",
]
startup_timeout_sec = 20.0
tool_timeout_sec = 60.0
env_vars = ["XDG_RUNTIME_DIR"]
default_tools_approval_mode = "prompt"
```

`native-lab run` makes the MCP server enter the session associated with Codex's
working directory. `XDG_RUNTIME_DIR` must be forwarded so the client can find
the NativeLab runtime and Unix socket. The MCP Chromium instance and a server
started separately with `native-lab run npm run dev`, for example, then share
the same private localhost.

This configuration assumes that `native-lab` and `playwright-mcp` are on the
PATH received by the process and that their required files are visible inside
the sandbox.

If a Google Chrome installation at `/opt/google/chrome` is needed, expose it
read-only in NativeLab's trusted config,
`$HOME/.config/native-lab/config.toml`:

```toml
[filesystem]
extra_read_only = [
    "/opt/google/chrome",
]
```

Changing this file changes the policy digest and creates a session with the
new policy; an old session that is already running does not receive the mount
retroactively.

### Generic MCP server

The Python adapter exposes asynchronous process management without invoking a
host shell:

| Tool | Operation |
| --- | --- |
| `run` | starts structured `argv` and immediately returns a `process_id` |
| `head` / `tail` | queries the bounded stdout/stderr ring buffer |
| `expect` | waits for future or retained literal output without polling |
| `wait` | waits for process exit or timeout, with an optional output tail |
| `write` | writes UTF-8 to stdin and can send EOF |
| `kill` | signals the SSH client group (`TERM`, or `KILL` with `force`) |
| `processes` | lists handles owned by this MCP server instance |
| `diagnostics` | server context and paths without starting sessions |

Create the environment and install the repository lock file:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
```

A Codex configuration using absolute paths looks like this:

```toml
[mcp_servers.native_lab]
command = "/path/to/native-lab/.venv/bin/python"
args = ["/path/to/native-lab/native-lab-mcp"]
env_vars = ["XDG_RUNTIME_DIR"]
startup_timeout_sec = 20.0
tool_timeout_sec = 3600.0
```

The server must start with the agent workspace as its current directory. It
uses that directory to select the NativeLab session; `NATIVE_LAB_BIN` may point
to another trusted launcher. Each process runs as:

```text
native-lab run -- argv[0] argv[1] ...
```

If the CLI is installed in `~/.local/bin`, align MCP with that installation:

```toml
[mcp_servers.native_lab.env]
NATIVE_LAB_BIN = "/home/username/.local/bin/native-lab"
```

Use your actual absolute path and restart the MCP server after changing it.
Without this override, MCP uses the launcher alongside the package in the checkout.
CLI and MCP may find the same session ID, but different daemon paths are rejected
by identity validation. Correcting the client configuration does not require
stopping a valid session.

The read-only `diagnostics` tool reports the MCP server's own PID, UID/groups,
PID/mount/user namespaces, cwd, XDG_RUNTIME_DIR and selected launcher/daemon paths.
This is distinct from the agent shell's context. Holder errors now include their
cause; the helper's `holder-check --diagnose` accepts the same identity arguments
and returns JSON without weakening validation. A missing `/proc` PID may mean
an exited process or a process invisible from another namespace.


`expect` performs literal matching, including across read boundaries.
`from_position="now"` is the default and observes only new events;
`from_position="start"` searches retained history. `after_cursor` resumes
precisely after an opaque cursor returned by the tools and takes precedence
over `from_position`. The default buffer is 1 MiB of characters per process;
the trusted environment can change it with `NATIVE_LAB_MCP_BUFFER_CHARS`.
Each buffer also retains at most 4096 events. An instance retains up to 64
handles by default; at the limit, the oldest completed handle is discarded,
but concurrent processes are never removed. The trusted environment can change
the quota with `NATIVE_LAB_MCP_MAX_PROCESSES`.

`wait(process_id, timeout_seconds, tail_lines=0, stream="both")` waits for the
process to exit without terminating it when the timeout expires. `tail_lines`
may request from 1 through 100 final buffered lines, including on timeout;
`stream` selects `stdout`, `stderr`, or both.

`mcp-types` 2.2.0 still contains types-only models for the old 2025 Tasks, but
the official SDK does not implement the wire-incompatible 2026 Tasks
extension. This first adapter therefore keeps `expect` as a blocking,
cancellable call with a timeout. The registry has no MCP dependency, so a
future Tasks extension can wrap the same wait without changing processes,
buffers, or cursors.

Processes belong to the MCP instance lifetime. On shutdown, the adapter sends
`SIGTERM` to active groups and uses `SIGKILL` after a grace period.

### Instructing the agent without the generic MCP server

When the adapter above is not configured, instruct the agent to prefix
development and test processes with `native-lab run`. For example, add this to
`AGENTS.md` or the prompt:

```text
Run project code, servers, and tests inside NativeLab. For one process, pass
argv directly: `native-lab run <program> <arguments>`. For compound
expressions, put the entire expression inside the session, for example:
`native-lab run -- sh -c '<command 1> && <command 2>'`. Never leave `&&`,
`||`, `;`, pipes, redirections, command substitutions, or globs to the outer
shell. Processes started in the same workspace share localhost. If something
does not work in the sandbox, do not run it directly on the host as a fallback;
report the limitation.
```

## Runtime and lifecycle

```text
$XDG_RUNTIME_DIR/native-lab/
├── policy-mount.lock
├── synthetic-mounts/
└── <session-id>/
    ├── start.lock
    ├── holder.pid
    ├── session.info
    ├── resolved-policy.json
    ├── deny-mask
    ├── daemon.log
    └── control/
        ├── lab-ssh.sock
        ├── client_ed25519
        ├── ssh_host_ed25519_key
        ├── authorized_keys
        ├── known_hosts
        ├── sshd_config
        └── ...
```

Concurrent startup is serialized with `flock`. A PID or socket alone does not
indicate readiness: the client runs an SSH `true` probe. The holder supervises
bubblewrap, and `--die-with-parent` terminates the sandbox after an abrupt
death.

Before signaling a holder, `stop` validates its PID, `/proc` start time, argv,
workspace, session directory, and policy digest. It then sends `SIGTERM`, waits,
and uses `SIGKILL` only if necessary. Stale state is recovered on the next run.

The control plane remains intentionally simple. The client and sandbox can
still see ephemeral keys in the shared directory; separating host-private,
shared, and sandbox-private material is future hardening work.

## Tests

Tests must run on a host that permits user/network namespaces; an outer sandbox
may return `EPERM` before NativeLab starts.

```bash
./native-lab-smoke.sh
./native-lab-policy-smoke.sh
```

The first covers lifecycle, concurrency, namespaces, localhost, lack of
Internet access, streaming, stdio, exit status, quoting, and stale-state
recovery. The second creates Codex/NativeLab configs and temporary projects to
cover RW/RO, secrets, metadata, private HOME/runtime/shm, RO npm, trusted and
untrusted projects, digest, and TCB.

The policy smoke test creates two uniquely named probe files in
`~/.npm-global` and `~/.npm` to verify the default mounts and removes them
during cleanup. If the directories do not exist, it creates them and later
attempts to remove them only if they remain empty.

The GitHub Actions workflow runs both on `ubuntu-24.04`, installs dependencies,
enables user namespaces in the ephemeral VM, validates Bash/Python/ShellCheck,
executable modes, and the absence of versioned runtime/private keys. Relaxing
AppArmor on the disposable runner is not a recommendation for a real machine.

## What belongs in Git

The executables and helpers, smoke tests, documentation, `.gitignore`, and
`.github/workflows/ci.yml` should be versioned. Sockets, logs, SSH keys,
`resolved-policy.json`, runtimes, temporary fixtures, and `__pycache__` should
not. `.gitignore` covers known local artifacts, and CI rejects old runtime data
and tracked private keys.

## Troubleshooting

```bash
native-lab status
```

Startup failures display the path and contents of `daemon.log`. Use
`native-lab run --verbose bash` to display this log on successful startup too
(or when reusing an existing session). It records stages with timestamps and
elapsed time, bubblewrap argument count and the full plan path (`bwrap-plan.txt`,
one shell-escaped argument per line), bootstrap entry, validation,
and SSH preparation. Failures report the exit status or, on timeout, process
state and `wchan` for bubblewrap and its direct children. The mount plan does
not identify the operation currently executing; bootstrap entry confirms that
bubblewrap completed the mounts. Read-only mounts already covered by a mounted
directory are omitted. Sensitive-file masks remain necessary because read-only
access still allows reading contents. The daemon waits 10 seconds for bootstrap
acknowledgement; the client allows 15 seconds for full startup and daemon
diagnostics.

Common errors:

- `XDG_RUNTIME_DIR is not set`: the user runtime is unavailable;
- `missing dependency`: a host-side tool is missing;
- `Operation not permitted`: the kernel, an LSM, or an outer sandbox blocked
  namespaces;
- `failed to resolve filesystem policy`: invalid config, unsafe path, scan
  error, or a mask that cannot be built fail-closed;
- `Read-only file system`/`Permission denied`: a write outside allowed roots;
- socket path too long: use a runtime with a shorter pathname.

The probes and commands behind the design decisions are documented in
[DISCOVERIES.md](DISCOVERIES.md).

## Out of scope

There is no custom daemon protocol, tmux, C/C++, cgroups, Internet proxy, MCP
proxy, integrated Xvfb, host display access, Docker, pidfd, custom seccomp, or
capability profiles. Before any use as a security tool, NativeLab needs a
formal threat model, specialist review, adversarial tests, and additional
hardening.

## Roadmap

- integrate `expect` with MCP Tasks when the official SDK provides the
  corresponding server-side lifecycle;
- keep any expansion of filesystem, networking, or capabilities under the
  host's trusted policy control.
