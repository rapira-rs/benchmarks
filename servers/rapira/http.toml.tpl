# rapira.toml of the rapira HTTP targets. box/target.sh renders the placeholders.
# The warn level is necessary: the rig voids a rapira cell on a WARN or ERROR line.
[http]
listen = "@@LISTEN@@"

[http.pool]
entrypoint = "@@ENTRY@@"
mode = "@@MODE@@"
workers = @@PROCS@@

[log]
level = "warn"
