# pr_review

Generic PR automation with configurable AI backends.

The CLI name (`pr_review`) and the config file names (`.harness*.toml`) differ on purpose. The config files keep the old prefix so existing setups keep working.

- [Configuration](configuration.md) — the `.harness.toml` file every command reads.
- [Commands](commands/index.md) — `review-prs`, `focused-review`, `review-requested`, `self-review`, `address-comments`, and `local-review` (offline, with an optional `--address` phase).
- [Modules](modules.md) — generated API reference.

The commands reach the code host (pull requests, comments, reviews, work items, checks) only through the `dotharness.code_host` interfaces. The host token comes from `harness.host_token_cmd`. If that key is absent, the token comes from the reference host's default (`gh auth token`). The removed `harness.gh_token_cmd` key is rejected with a config error. Git operations still run as local `git` commands. See [Code host design](../design/code-host.md).

An optional quint review adds one extra review pass to `self-review` and `review-requested`. It is off by default. It runs at most twice per PR. A run that does not complete (outcome `incomplete`) posts a non-final comment and is retried once. The second run always ends with the final comment. See [`[quint]`](configuration.md#quint). `local-review` is unaffected.

## Quick start

```sh
make install                       # set up the project (see README.md)
pr_review init                       # create ./.harness.toml
$EDITOR .harness.toml              # set repo.name, repo.working_dir, etc.
pr_review validate                   # check the config
pr_review run review-prs             # run a command
```
