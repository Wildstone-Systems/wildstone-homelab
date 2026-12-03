# Identity qualification smoke

The isolated smoke generates caller-owned, mode-`0600` secret files beneath its
private temporary directory. The tested LLDAP and Authelia processes run
capability-free as that caller UID so rootless and user-namespace-remapped Docker
engines can read those bind-backed files without changing host ownership. This
is an isolation-only test arrangement; it does not weaken production custody.

Production secret projection remains root-owned mode `0600` and is qualified by
`test_compose.py` and the bootstrap secret-custody tests. The smoke never mounts
a caller-controlled scratch pathname into a privileged recursive `chown`
helper. During cleanup it asks only the already-running, exact-named service containers to
normalize their existing stable `/data`, `/var/lib/authelia`, and Caddy `/data`
and `/config` mounts before removing those containers.
