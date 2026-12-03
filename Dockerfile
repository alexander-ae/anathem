# A container that runs the MCP server over stdio.
#
# The build is the same command the release workflow runs on Linux
# (`cargo build --release --locked`), so the image is the artefact everyone
# else installs, not a second build path that could drift from it.
#
# Deliberately absent: a healthcheck and a network port. `mem serve` speaks
# JSON-RPC over stdin/stdout and opens no socket; anything that pings it would
# be checking something the process does not have.

FROM rust:1-bookworm AS build
WORKDIR /src
COPY . .
RUN cargo build --release --locked

FROM debian:bookworm-slim

# The binary needs only libc, libm and libgcc_s, so the slim base is enough.
# It runs as a user with a home of its own because anathem writes its database
# to a path it is given and nothing else: no config in /etc, no cache in $HOME
# unless you point it there.
RUN useradd --system --create-home --uid 10001 anathem
COPY --from=build /src/target/release/mem /usr/local/bin/mem

USER anathem
VOLUME ["/data"]
# CMD and not ENTRYPOINT: Glama's build spec can override the command, and an
# ENTRYPOINT would end up prefixed to whatever it sends ("mem /usr/local/bin/mem
# ... serve"). One full command, replaced as a whole, works in both places.
CMD ["/usr/local/bin/mem", "--db", "/data/mem.db", "serve"]
