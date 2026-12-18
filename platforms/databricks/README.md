# Databricks bundles

One Declarative Automation Bundle per module (`core`, `quality`, `mapping`, `semantics`), each sharing
the `gaia` wheel. Built in Phase C / milestone M1 after checking the current bundle reference; see
`docs/INSTALL_DATABRICKS.md` and spec Section 14.2.

`demo/` is **not** an install bundle. It loads the Crunchy Fit demo dataset into a dev workspace, has only
a `dev` target, and its jobs refuse to run without an explicit confirmation. See
`docs/INSTALL_DATABRICKS.md` Section 8 and decision D-054.
