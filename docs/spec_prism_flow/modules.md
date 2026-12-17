# Modules

The `spec_prism_flow` CLI is built with typer. Its modules live in the package `dotharness.spec_prism_flow`.
The build modules (`build/*`) are not migrated.

::: dotharness.spec_prism_flow.cli

The `plan refine-work-item` command is described in [spec_prism_flow](../spec_prism_flow.md). Its core is in
`dotharness.spec_prism_flow.refine_work_item`: markers (`PROCESSED_MARKER`, `BACKUP_MARKER`, `FAILURE_MARKER`),
prompt build, agent call, output validation, selection and per-item write-back.

::: dotharness.spec_prism_flow.refine_work_item
