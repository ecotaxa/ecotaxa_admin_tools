# EcoTaxa admin tools

Administration tools for EcoTaxa, including OpenAPI Python client generation and project transfer between EcoTaxa instances.

## Installation

Requires Python 3.11 – 3.14 (`openapi-python-client` and the generated `ecotaxa_client` require Python >= 3.11, `< 4.0`).

Install the Python dependencies:

```shell
pip install -r requirements.txt
```

## Preparation

First, generate the `ecotaxa_client` package from the EcoTaxa OpenAPI specification:

```shell
python generate_python_client.py
```

A new `ecotaxa_client` directory should appear in the current directory.
By default, `generate_python_client.py` reads the schema from `https://ecotaxa.obs-vlfr.fr/api/openapi.json` (you can uncomment/edit `document_source` in `generate_python_client.py` to point to a local schema such as `../../ecotaxa_back/openapi.json` for local development).

## Configuration

Create a `creds.ini` file in the current directory (or specify another path with `--creds`).
Each EcoTaxa instance is configured in its own INI section named after the host (or `host:port`, without `http://` / `https://`), with `user` (or `username`) and `pass` (or `password`):

```ini
[ecotaxa.obs-vlfr.fr]
user=your_email@example.com
pass=your_password

[localhost:8000]
user=admin@example.com
pass=your_password
```

_Note_: Many of the API entry points used by these tools (such as `technical_export` and `technical_import`) are for administrators only.

## Usage

### Transfer a project between EcoTaxa instances

`clone_project.py` exports a project from a source EcoTaxa instance (`/admin/technical_export`), downloads the `.tar.zst` archive, uploads it to a target EcoTaxa instance via TUS (`/user_files/upload`), and imports it (`/admin/technical_import`).

```shell
python clone_project.py <source> <target> <project_id> [target_project_id]
```

- `source` / `target`: EcoTaxa URL or host matching a section in `creds.ini` (e.g. `ecotaxa.obs-vlfr.fr` or `http://localhost:8000`).
- `project_id`: Numeric ID of the project on the source instance.
- `target_project_id`: Optional numeric ID on the target instance (defaults to `project_id`).

Resume from an existing export job on the source instance:

```shell
python clone_project.py <source> <target> <project_id> --export-job-id <job_id>
```

### Import a local archive

Import a local `.tar.zst` technical export archive directly into a target EcoTaxa instance (skips source export and download):

```shell
python clone_project.py --archive <path/to/archive.tar.zst> <target> [target_project_id]
```

### Useful options

- `--creds <path>`: Path to `creds.ini` (default: `creds.ini` in cwd).
- `--workdir <dir>`: Directory to store the downloaded export archive (default: temporary directory).
- `--keep-file`: Keep the temporary directory and downloaded archive after transfer.
- `--tus-endpoint <path>`: TUS upload endpoint on target (default: `/user_files/upload`).
- `--chunk-size <bytes>`: TUS upload chunk size in bytes (default: 32 MiB).
- `--poll-interval <seconds>`: Polling interval for jobs and unpacking (default: `5.0`).
- `-k`, `--insecure`, `--no-verify-ssl`: Ignore HTTPS certificate validation.
- `-v`, `--verbose`: Enable debug logging.

Run `python clone_project.py --help` for the full list of options.
