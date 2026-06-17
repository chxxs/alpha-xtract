# notebooks/

Ad-hoc Jupyter notebooks for poking at alpha-xtract's local state. These are
developer scratch tools — they read `data/state.db`, never the live X API.

| Notebook | What it does |
|----------|--------------|
| [`query_all_tables.ipynb`](query_all_tables.ipynb) | Read-only snapshot of **every** table in the SQLite store: row count, columns, and a short preview of the first rows. Tables are discovered dynamically, so it stays correct as the schema grows. |

## Running

The notebooks use **only the Python standard library** (`sqlite3`), so they need
no extra packages to query the database — but Jupyter itself isn't a project
dependency. Either:

- **VS Code** — open the `.ipynb`, pick the `.venv` interpreter, and let it
  install a kernel when prompted; or
- **JupyterLab** — `pip install jupyterlab` into `.venv`, then `jupyter lab`.

The DB path is resolved from `storage.sqlite_path` in `config/pipeline_config.yaml`
(read via `run_config.yaml` and its `include:`, falling back to `data/state.db`),
so the notebook always reads the same store the pipeline writes. Schema
reference: [`docs/storage.md`](../docs/storage.md).
