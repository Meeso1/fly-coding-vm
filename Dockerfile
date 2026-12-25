FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git jq openssl tmux less procps python3 \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI (for `gh`)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg 2>/dev/null \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/githubcli.list \
    && apt-get update && apt-get install -y gh \
    && rm -rf /var/lib/apt/lists/*

# OpenCode v2 (installs to /root/.opencode/bin), pinned for deterministic builds.
#
# COST-AGGREGATION CAVEAT — read this before bumping the version below.
# `vibectl sessions --grouped` (the grouping code in `vibectl/`, built on the
# `shared` package) computes a work item's cost as the SUM of the per-session
# `cost` of every session in its group: the linked worker, the linked starter,
# and all of their subagent (child) sessions. That is only correct while
# OpenCode's `session.cost` EXCLUDES the cost of subagent sessions — verified
# on this VM (a worker session reported $1.36 while its seven children totalled
# ~$3.10, so the parent does not include them). If an OpenCode upgrade rolls
# child costs into the parent session (upstream PR #43645), that group-sum rule
# MUST be changed to skip or subtract children, otherwise costs are counted
# twice. There is NO runtime detection: the group-sum rule relies on this pin.
ARG OPENCODE_VERSION=2.2.6
RUN curl -fsSL https://opencode.ai/v2/install | bash -s -- --version ${OPENCODE_VERSION}
ENV PATH="/root/.opencode/bin:/root/.local/bin:${PATH}"

# uv + the vm-tools CLI project (plain directory at vm-tools/, installed as
# the `vm-tools` command). The VM's OpenCode skills instruct the agent to run it.
# vm-tools depends on `shared/` (the VM state layer: StateStore, SqliteStore,
# migrations) as a PATH dependency — `[tool.uv.sources] shared = { path =
# "../shared" }` in vm-tools/pyproject.toml — so `shared/` must be copied RIGHT
# NEXT to it: from /opt/vm-tools, ../shared resolves to /opt/shared during
# `uv tool install`. Nothing else may go between the two COPY lines.
# `vibectl/` is deliberately NOT in the image: it is the local-only CLI that
# talks to the VM through `fly machine exec` + the `vm-tools state` surface.
# No SSH server is installed either: Fly Machines already expose a built-in
# SSH server on port 22 of the private IPv6 interface, reached through the same
# WireGuard tunnel and flyctl auth as `fly proxy` (`fly ssh sftp put`, used by
# `vibectl work` to upload prompt files).
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
COPY shared /opt/shared
COPY vm-tools /opt/vm-tools
RUN uv tool install /opt/vm-tools

# VM entrypoint (bash; the watcher itself is `vm-tools watch`, python)
COPY entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/entrypoint.sh

# Global OpenCode skills for the VM — available in every session/project,
# including /root/work/<repo>; repo-local .opencode/skills override by ID.
COPY skills /root/.config/opencode/skills

# Entrypoint "project" lives in $HOME (/root): prompts are sent to a session
# there; agents clone repos on demand into /root/work/ via the start-repo-work
# skill (rootfs is wiped on stop, so nothing important lives outside git
# remotes / /data).
COPY home/AGENTS.md /root/AGENTS.md
COPY home/opencode.jsonc /root/.config/opencode/opencode.jsonc

# VM-level `.opencode` override for worker clones. Every discovered `.opencode`
# config overrides every direct `opencode.json(c)`, so /root/work/.opencode/
# wins over a repo's own root opencode.jsonc — allowing shell `git push` even
# in repos that deny it there (unpushed work is lost when the rootfs is wiped
# on stop). Baked into the image because the rootfs is wiped on stop.
COPY home/work-opencode.jsonc /root/work/.opencode/opencode.jsonc

WORKDIR /root
CMD ["/usr/local/bin/entrypoint.sh"]
