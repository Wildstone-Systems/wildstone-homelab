# Slice 4b.2 recognized-field matrix (review repair)

This matrix is established before production/test edits for the d89ff24c review.
It covers the entire accepted operational grammar, not just the reported fields.
Production shape tables and tests must enumerate exactly these scopes/fields.
No operational field may silently become decorative. All shapes require exact
JSON builtins, bounded strings/collections/depth/raw reports and duplicate rejection.
Shape validation runs on **every** inspected container, before target selection.

## Rules used in the matrix

- **C**: compare against the inherited full reviewed Compose model, immutable
  image defaults, or the explicit generated/runtime default below. A valid but
  different target is conflict, never healthy. Unsupported configuration refuses.
- **I**: coherent identity/lifecycle cross-report comparison, not desired state.
- **E**: include in process-keyed stable evidence for target/relevant conflicts;
  never retain raw Config/Env/logs. Changed E refuses during passes/revalidation.
- **V**: validate but exclude as explicitly volatile assigned/diagnostic evidence.
  V does not authorize arbitrary configured addresses: requested IPAM is C/E.
- **D**: deliberate bounded descriptive metadata only, never operational authority.
  The existing finite decorative allowlists remain closed; new keys refuse.
- All HostConfig fields are C/E. All Config fields are C/E, except generated
  Hostname is I/E (default short ID), and Compose-owned labels are I/E. No Config
  field is V. Null versus omitted is normalized only for documented API defaults.

## Container, state, mounts

| Fields (complete groups) | Shape | Matching / evidence |
|---|---|---|
| Id, Image, Name, Platform | full ID, sha256 ID, `/name`, Linux string | I/E; canonical `<project>-<service>-1`, image association/platform |
| Path, Args | string, string array | C/E; effective entrypoint + command from reviewed service/image |
| RestartCount | nonnegative int | I/E; changes stale, not a health predicate by itself |
| AppArmorProfile, MountLabel, ProcessLabel | string | C/E; default docker-default/empty security profile only |
| Created | RFC3339 timestamp | I/E when present |
| Config, HostConfig, State, Mounts, NetworkSettings | exact scoped objects/array | tables below, recursively validated |
| ResolvConfPath, HostnamePath, HostsPath, LogPath, Driver, ExecIDs, GraphDriver, SizeRw, SizeRootFs, Storage | D, bounded JSON | no desired execution/config authority; discarded |
| State.Status, Running, Paused, Restarting, Dead | closed state enum / bools | coherent tuple I/E; transitional never healthy |
| State.OOMKilled, ExitCode, Pid | bool, int 0..255, nonnegative int | I/E; running cannot be OOM-killed or have nonzero exit; present PID coherent with running |
| State.StartedAt, FinishedAt | RFC3339 strings including Docker zero timestamp | I/E; lifecycle order/coherence; changes stale |
| State.Error | bounded string | V diagnostic; nonempty target cannot be healthy; never retain text |
| State.Health.Status, FailingStreak | closed enum / nonnegative int | I/E; healthy requires zero streak |
| State.Health.Log.{Start,End,ExitCode,Output} | timestamps, signed int, bounded string | V probe history, completely shape-validated, never retained |
| Mounts[].Type, Source, Destination, Mode, RW, Propagation, Name, Driver, SubPath | strings, exact bool | C/E; all targets unique; reviewed binds exact source/target/access/rprivate, no volume/image/tmpfs additions |
| HostConfig.Mounts[].Type, Source, Target, ReadOnly, Consistency | strings, bool | C/E; exact bind inventory, supported default consistency |
| HostConfig.Mounts[].BindOptions.{Propagation,NonRecursive,CreateMountpoint,ReadOnlyNonRecursive,ReadOnlyForceRecursive} | string / bool | C/E; rprivate, false for every flag including no-create |
| HostConfig.Mounts[].VolumeOptions.{NoCopy,Labels,Subpath,DriverConfig.{Name,Options}}, TmpfsOptions.{SizeBytes,Mode,Options}, ImageOptions.Subpath | bool, nullable string map, strings; nonnegative ints and string-array options | C/E; unsupported for reviewed bind profile, never ignored |

## Config (every accepted field)

| Fields | Shape | C/I rule (all E) |
|---|---|---|
| Image, Labels | immutable reference, nullable string map | exact image/project/service/model labels; typed Compose metadata |
| Hostname, Domainname, MacAddress | string | short container ID, empty, empty (no unreviewed custom hostname/MAC) |
| User, WorkingDir, StopSignal | string | reviewed override or immutable image default |
| AttachStdin, AttachStdout, AttachStderr, Tty, OpenStdin, StdinOnce, NetworkDisabled | bool | Compose create defaults false/true/true/false/false/false/false |
| ArgsEscaped | bool | immutable image default, Linux profile |
| ExposedPorts | nullable port-key -> empty object map | exact union of image exposed ports, reviewed expose and published targets, not published access |
| Volumes | nullable absolute-target -> empty object map | exact immutable image defaults (actual mounts also exact) |
| Env | nullable array of unique KEY=value strings | exact merged image + reviewed environment, keyed evidence only |
| Cmd, Entrypoint, Shell, OnBuild | nullable string arrays | reviewed command/entrypoint override or image defaults |
| StopTimeout | nullable nonnegative int seconds | image/default value, never truthiness |
| Healthcheck.Test, Interval, Timeout, StartPeriod, StartInterval, Retries | string array / nonnegative ints | exact full effective health configuration, default zero only when omitted |

## HostConfig (every accepted field)

All fields C/E, with recursive shape validation even on unrelated records.
The existing `_HOST_DEFAULTS` values remain the explicit reviewed runtime defaults;
nondefaults are conflict, not ignored. Fields with nullable values have typed
nullable shapes, never an arbitrary `None`-based wildcard.

| Fields | Shape | Reviewed rule |
|---|---|---|
| Mounts, Binds, VolumesFrom | typed mount array / nullable string arrays | exact reviewed mounts; no legacy Binds/VolumesFrom |
| PortBindings | nullable port -> binding array map, exact IP/decimal port | exact reviewed published ports |
| ReadonlyRootfs, CapDrop, CapAdd, SecurityOpt, Privileged | bool / nullable string arrays | reviewed root/security options, never privileged |
| NetworkMode, Tmpfs | string / nullable string map | reviewed network, exact tmpfs options |
| RestartPolicy.Name, MaximumRetryCount | closed enum, nonnegative int | exact full Compose restart policy; retry count zero except explicitly reviewed on-failure:N |
| Memory, NanoCpus, PidsLimit, MemorySwap | signed bounded int / nullable PidsLimit | reviewed resource values, derived swap default |
| AutoRemove, PublishAllPorts, OomKillDisable, Init | bool / nullable Init | explicit defaults |
| VolumeDriver, CgroupnsMode, IpcMode, Cgroup, PidMode, UTSMode, UsernsMode, Runtime, Isolation, CpusetCpus, CpusetMems | string | explicit defaults |
| ConsoleSize | exactly two nonnegative ints | [0,0] |
| Annotations | nullable string map | null/default |
| LogConfig.Type, Config | string, string map | explicit default logging configuration |
| Dns, DnsOptions, DnsSearch, ExtraHosts, GroupAdd, Links, DeviceCgroupRules, MaskedPaths, ReadonlyPaths | nullable string arrays | explicit defaults, no unreviewed links/groups/DNS/hosts |
| OomScoreAdj, ShmSize, CpuShares, CpuPeriod, CpuQuota, CpuRealtimePeriod, CpuRealtimeRuntime, BlkioWeight, MemoryReservation, MemorySwappiness, CpuCount, CpuPercent, IOMaximumIOps, IOMaximumBandwidth | bounded integer (MemorySwappiness nullable) | explicit defaults; bool is not integer |
| BlkioWeightDevice[].{Path,Weight} | string, nonnegative int | empty by default |
| BlkioDeviceReadBps, BlkioDeviceWriteBps, BlkioDeviceReadIOps, BlkioDeviceWriteIOps [].{Path,Rate} | string, nonnegative int | empty by default |
| Devices[].{PathOnHost,PathInContainer,CgroupPermissions} | string fields | empty by default |
| DeviceRequests[].{Driver,Count,DeviceIDs,Capabilities,Options} | string, signed int, nullable string array, array of string arrays, nullable string map | null by default |
| Ulimits[].{Name,Hard,Soft} | string, signed int, signed int | null by default |

## NetworkSettings and attachments

| Fields | Shape | Matching / evidence |
|---|---|---|
| Networks | network-name -> attachment object | exact required membership C/E, IDs cross-checked with network inspect |
| Ports | nullable typed port map | I/E, coherent with HostConfig published ports |
| SandboxID, SandboxKey | empty/full ID, string | generated I/E when present, no caller-selected sandbox |
| Bridge, HairpinMode, LinkLocalIPv6Address, LinkLocalIPv6PrefixLen, SecondaryIPAddresses, SecondaryIPv6Addresses, EndpointID, Gateway, GlobalIPv6Address, GlobalIPv6PrefixLen, IPAddress, IPPrefixLen, IPv6Gateway, MacAddress | typed legacy aggregate address fields (secondary arrays contain {Addr:IP,PrefixLen:int}) | V deprecated summaries; validated; never authority over per-network config |
| Networks.*.NetworkID, EndpointID | full ID, empty/full ID | I/E; cross-report identity, running endpoint required |
| Networks.*.Aliases | nullable string array | **exact** Compose generated container name + service name + reviewed aliases (API >=1.45), or that exact ordered-deduplicated list; only source-generated repetitions permitted, never arbitrary duplicates/subsets/supersets; C/E |
| Networks.*.DNSNames | nullable unique string array | if present, exact Docker generated ordered-deduplicated container name + aliases + short ID + hostname; I/E |
| Networks.*.Links | nullable unique string array | C/E; empty only because supported model declares no links |
| Networks.*.DriverOpts | nullable string map | C/E; empty only for current supported model |
| Networks.*.GwPriority | signed int | C/E; zero only for current supported model |
| Networks.*.IPAMConfig.{IPv4Address,IPv6Address,LinkLocalIPs} | typed address strings / nullable address array | C/E; no requested static/link-local address for current model; empty/null equivalent |
| Networks.*.IPAddress, Gateway, IPv6Gateway, GlobalIPv6Address, IPPrefixLen, GlobalIPv6PrefixLen, MacAddress | versioned IP strings/empty, prefix ints, MAC/empty | V daemon-assigned results; shape validated, optional consistency with network endpoints; exclude addresses from stable evidence, retain endpoint identity |

## External network report

Id/Name/Driver/Scope are typed I/E and exact declared identity (bridge/local).
Internal/Ingress/EnableIPv4/EnableIPv6/Attachable/ConfigOnly are bool C/E; no
config-only/ingress/internal network. Labels/Options are nullable string maps,
IPAM is {Driver:string, Options:nullable string map, Config:nullable typed array
of {Subnet:CIDR,IPRange:CIDR,Gateway:IP,AuxiliaryAddresses:string->IP}}. This
existing external-network configuration is E, not installation permission.
ConfigFrom is {Network:string} C/E, empty only; Created is timestamp D;
Peers/Services/Status are unsupported nonempty operational data, not decorative.
Containers is ID -> {Name,EndpointID,MacAddress,IPv4Address,IPv6Address}; names and
endpoint IDs are I/E for relevant containers and reconciled with full inventory;
MAC and CIDR addresses are V with semantic shape validation.

## Version/capability rationale (primary sources)

Bootstrap's minimum Docker 26.0.0 (`bootstrap/fixtures/clean-host-policy.json`,
`docker.minimum_engine_version`) remains the product engine floor. API >=1.45
is the observer floor: it supplies all used list/inspect/info/version fields,
BindOptions.CreateMountpoint, read-only recursion flags, health StartInterval and
DNSNames; crucially 1.45 changes Aliases to exactly the requested aliases rather
than injecting the short ID. We do not require API1.51, minimum1.24, or Docker28.
Accept stable engines >=26, API >=1.45 with coherent advertised min/max and client
intersection (when Client is reported), Linux/amd64, and required actual shapes.
Known engine-family API ceilings reject impossible advertisements (26<=1.45,
27<=1.47, 28<=1.51); lower compatible API advertisements are not pinned to a
synthetic version string. A newer engine still must pass closed shape/capability
checks; this is not forward/live qualification. No DOCKER_API_VERSION override
is introduced: trusted CLI negotiation remains in use, with actual report checks.

Official references retrieved for this repair:

- https://docs.docker.com/reference/api/engine/#api-version-matrix
- https://docs.docker.com/reference/api/engine/version/v1.45/
- https://docs.docker.com/reference/api/engine/version/v1.45.yaml
- https://docs.docker.com/reference/api/engine/version-history/#v145-api-changes
- https://docs.docker.com/reference/api/engine/version-history/#v144-api-changes
- https://raw.githubusercontent.com/docker/compose/v2.40.3/pkg/compose/create.go
  (`getAliases`, `createEndpointSettings`, container defaults, restart policy)
- https://raw.githubusercontent.com/moby/moby/v26.0.0/api/types/network/endpoint.go
- https://raw.githubusercontent.com/moby/moby/v26.0.0/daemon/container_operations.go
  (`buildEndpointDNSNames`, assigned versus requested endpoint data)

All version cases in tests are synthetic executable fixtures through production
transport. Real Compose config/version is client qualification only. No live
engine, deployment, network mutation or application readiness is claimed.
