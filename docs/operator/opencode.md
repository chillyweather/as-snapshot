# OpenCode on the run server

How the run server gets OpenCode for description adjudication. The rest of the server setup is on [the run server page](run-server.md).

## OpenCode for description adjudication (#1065)

An `adjudication` entry on `opencode-cli` runs adjudication through the OpenCode CLI with its web search (Exa) alone; nothing else uses it. Install it once without touching the shell profile, then log in to OpenCode Go (`opencode auth list` then shows "OpenCode … stored"):

```bash
curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
~/.opencode/bin/opencode auth login
```

The binary lands in `~/.opencode/bin`, which the run units put on `PATH`. The search key goes in `~/.config/autoscout/exa.env`, mode 0600, one line `EXA_API_KEY=<key>`; every search is billed to that Exa account. Stage 0 checks that the binary answers `--version` and that the key file holds a key; a problem is `opencode_cli_missing`, `opencode_cli_version_unverified` (only 2.4.2 is verified) or `exa_key_unusable`, reported as unknown, and only adjudication fails ([details](../weekly-runtime-budget.md#the-opencode-cli-backend-1065)).

Then give AutoScout its own copy of the binary, once, from a verified version (#1432):

```bash
~/.opencode/bin/opencode --version
install -D -m 755 ~/.opencode/bin/opencode ~/.local/share/autoscout/opencode/opencode
~/.local/share/autoscout/opencode/opencode --version
```

The first command must print a verified version (2.4.2), and so must the last. The run uses this copy before the one on `PATH`. The reason: a binary started by hand can replace itself with a newer version, and adjudication then refuses it and does nothing (#1431). Nobody starts the copy by hand, so it stays at the tested version, and the operator's own binary can update freely. Stage 0 names the binary it found in its evidence: `autoscout_copy`, `path` or `installer`.

When a new version has been verified and added to `OPENCODE_CLI_VERIFIED_VERSIONS`, replace the copy: run the same `install` command from a binary of that version, then check its `--version`.

The copy protects the binary, not the login. OpenCode still reads the login from its shared data directory (`XDG_DATA_HOME`, else `~/.local/share/opencode`), so a newer OpenCode started by hand could change what is stored there.
