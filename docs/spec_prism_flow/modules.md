# Modules

The `spec_prism_flow` CLI is built with typer. Its modules live in the package `dotharness.spec_prism_flow`.
The build modules (`build/*`) are not migrated.

::: dotharness.spec_prism_flow.cli

The `plan refine-work-item` command is described in [spec_prism_flow](../spec_prism_flow.md). Its core is in
two modules. `dotharness.spec_prism_flow.refine_agent` is host-independent. It handles prompt build, agent call
and output validation. `dotharness.spec_prism_flow.refine_work_item` holds markers (`PROCESSED_MARKER`,
`BACKUP_MARKER`, `FAILURE_MARKER`), selection and per-item write-back.

::: dotharness.spec_prism_flow.refine_agent

::: dotharness.spec_prism_flow.refine_work_item
