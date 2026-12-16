#!/usr/bin/env python3
"""
Transfer an EcoTaxa project from a source EcoTaxa instance to a target EcoTaxa instance
using the technical export/import endpoints, or import a local archive directly into a target instance.

Workflow:
  1. Open sessions to source and target EcoTaxa instances (using creds.ini).
  2. Call POST /admin/technical_export with project_id -> get export job_id (or reuse --export-job-id).
  3. Wait for the export job to finish.
  4. Download the produced .tar.zst archive locally.
     (Steps 1-4 are skipped when --archive is provided.)
  5. Upload the archive to the target EcoTaxa (TUS chunked upload).
  6. Call POST /admin/technical_import with the uploaded archive_name -> get import job_id.
  7. Wait for the import job to finish.
"""

import argparse
import configparser
import logging
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import unquote

import httpx2
from ecotaxa_client import AuthenticatedClient, Client
from ecotaxa_client.api.admin import technical_export, technical_import
from ecotaxa_client.api.authentification import login
from ecotaxa_client.api.jobs import get_job, get_job_file
from ecotaxa_client.api.my_files import get_unpack_status, list_user_files
from ecotaxa_client.api.users import show_current_user
from ecotaxa_client.models.directory_model import DirectoryModel
from ecotaxa_client.models.job_model import JobModel
from ecotaxa_client.models.login_request_model import LoginRequestModel
from ecotaxa_client.models.unpack_status_model import UnpackStatusModel
from ecotaxa_client.models.user_model_with_rights import UserModelWithRights
from ecotaxa_client.types import UNSET, Unset
from tusclient import client as tus_client


UNPACK_DONE_STATES = {"done", "completed", "finished", "success", "succeeded", "decompressed"}
UNPACK_ERROR_STATES = {"error", "failed", "failure"}
ARCHIVE_EXTENSIONS = (".tar.gz", ".tgz", ".zip")

logger = logging.getLogger("transfer_project")


def normalize_url(raw_url: str) -> str:
    """Normalize a URL or host[:port] string into a base URL without trailing slash."""
    cleaned = raw_url.strip().rstrip("/")
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    if cleaned.startswith(("localhost", "127.0.0.1")):
        return f"http://{cleaned}"
    return f"https://{cleaned}"


def parse_creds(url: str, ini_path: str) -> Tuple[str, str]:
    """Parse username and password from creds.ini for the given URL host."""
    path = Path(ini_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file '{ini_path}' not found."
        )

    config = configparser.ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8")
    if len(config.sections()) == 0:
        raise ValueError(f"No sections found in '{ini_path}'.")

    clean_url = url.replace("http://", "").replace("https://", "").rstrip("/")
    if clean_url not in config:
        available = ", ".join(config.sections())
        raise KeyError(
            f"Section [{clean_url}] not found in '{ini_path}'. Available sections: {available}"
        )

    sec = config[clean_url]
    username = sec.get("user") or sec.get("username")
    password = sec.get("pass") or sec.get("password")
    if not username or not password:
        raise ValueError(f"Section [{clean_url}] in '{ini_path}' must define 'user' and 'pass'.")
    return username, password


def authenticate(
    base_url: str,
    creds_path: str,
    verify_ssl: bool,
    timeout_sec: float = 600.0,
) -> AuthenticatedClient:
    """Authenticate against an EcoTaxa instance and return an AuthenticatedClient."""
    username, password = parse_creds(base_url, ini_path=creds_path)
    base_url += "/api"

    client = Client(base_url=base_url, timeout=httpx2.Timeout(timeout_sec), verify_ssl=verify_ssl)

    resp_login = login.sync_detailed(
        client=client, body=LoginRequestModel(username=username, password=password)
    )
    if resp_login.status_code == 200 and isinstance(resp_login.parsed, str):
        jwt_token = resp_login.parsed
    else:
        err = resp_login.content.decode("utf-8", errors="ignore")
        raise RuntimeError(f"Authentication failed on {base_url} for '{username}': HTTP {resp_login.status_code} {err}")

    auth_client = AuthenticatedClient(
        base_url=base_url,
        token=jwt_token,
        timeout=httpx2.Timeout(timeout_sec),
        verify_ssl=verify_ssl,
    )

    me_resp = show_current_user.sync_detailed(client=auth_client)
    if me_resp.status_code != 200 or not isinstance(me_resp.parsed, UserModelWithRights):
        raise RuntimeError(f"Failed to verify user on {base_url}: HTTP {me_resp.status_code}")

    user_name = me_resp.parsed.name or username
    user_id = me_resp.parsed.id if not isinstance(me_resp.parsed.id, Unset) and me_resp.parsed.id is not None else "?"
    logger.info("Authenticated on %s as %s (id=%s)", base_url, user_name, user_id)
    return auth_client


def wait_for_job(
    client: AuthenticatedClient,
    job_id: int,
    label: str,
    poll_interval: float,
) -> JobModel:
    """Poll /jobs/{job_id}/ until the job reaches a terminal state ('F', 'E', or 'A')."""
    last_msg = None
    while True:
        resp = get_job.sync_detailed(job_id=job_id, client=client)
        if resp.status_code != 200 or not isinstance(resp.parsed, JobModel):
            raise RuntimeError(f"Failed to query {label} job #{job_id}: HTTP {resp.status_code}")

        job = resp.parsed
        msg = f"state={job.state} pct={job.progress_pct}% msg={job.progress_msg}"
        if msg != last_msg:
            logger.info("%s job #%d: %s", label, job_id, msg)
            last_msg = msg

        if job.state == "F":
            return job
        if job.state == "E":
            errors = job.errors if not isinstance(job.errors, Unset) else []
            raise RuntimeError(f"{label} job #{job_id} failed with errors: {errors}")
        if job.state == "A":
            question = job.question.to_dict() if not isinstance(job.question, Unset) else {}
            raise RuntimeError(f"{label} job #{job_id} requires user input (Asking): {question}")

        time.sleep(poll_interval)


def extract_filename_from_cd(content_disposition: Optional[str]) -> Optional[str]:
    """Extract filename from a Content-Disposition header if present."""
    if not content_disposition:
        return None
    m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)", content_disposition)
    if m_star:
        return Path(unquote(m_star.group(1).strip().strip('"'))).name or None
    m = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)', content_disposition)
    if m:
        raw = (m.group(1) or m.group(2) or "").strip().strip('"')
        return Path(raw).name or None
    return None


def download_job_file(
    client: AuthenticatedClient,
    job_id: int,
    dest_dir: Path,
    fallback_filename: str,
) -> Path:
    """Stream the file produced by a finished job into dest_dir and return its path."""
    kwargs = get_job_file._get_kwargs(job_id=job_id)
    t_start = time.monotonic()
    bytes_written = 0

    with client.get_httpx_client().stream(**kwargs) as response:
        if response.status_code != 200:
            body = response.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"Failed to download job #{job_id} file: HTTP {response.status_code} {body}")
        cd_name = extract_filename_from_cd(response.headers.get("content-disposition"))
        filename = cd_name or Path(fallback_filename).name
        dest_path = dest_dir / filename
        logger.info("Downloading job #%d file to %s ...", job_id, dest_path)
        with open(dest_path, "wb") as f:
            for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)
                bytes_written += len(chunk)

    elapsed = max(time.monotonic() - t_start, 1e-6)
    mb = bytes_written / (1024 * 1024)
    logger.info("Downloaded %.2f MB in %.1fs (%.2f MB/s)", mb, elapsed, mb / elapsed)
    return dest_path


def extract_upload_id(upload_url: Optional[str]) -> Optional[str]:
    if not upload_url:
        return None
    path = upload_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1] or None


def strip_archive_extension(filename: str) -> str:
    lower_name = filename.lower()
    for ext in ARCHIVE_EXTENSIONS:
        if lower_name.endswith(ext):
            return filename[: -len(ext)]
    return filename


def verify_remote_entry(
    client: AuthenticatedClient,
    filename: str,
    dest_path: str,
) -> Tuple[bool, Optional[str]]:
    """Check whether the uploaded file or unpacked directory exists in user files."""
    resp = list_user_files.sync(sub_path=dest_path or "/", client=client)
    if not isinstance(resp, DirectoryModel):
        return False, f"Failed to list remote directory '{dest_path or '/'}'"

    expected_name = strip_archive_extension(filename)
    is_archive = expected_name != filename

    for entry in resp.entries:
        if is_archive and entry.name == expected_name and str(entry.type_).upper() == "D":
            return True, None
        if not is_archive and entry.name == expected_name:
            return True, None

    return False, f"Entry '{expected_name}' not found in '{dest_path or '/'}'"


def wait_for_unpack(
    client: AuthenticatedClient,
    upload_id: Optional[str],
    filename: str,
    dest_path: str,
    poll_interval: float,
) -> Optional[UnpackStatusModel]:
    """Poll /user_files/unpack_status/{upload_id} until decompression finishes."""
    if not upload_id:
        raise RuntimeError("Could not determine upload_id from TUS upload URL")

    t_start = time.monotonic()
    consecutive_errors = 0

    while True:
        try:
            resp = get_unpack_status.sync_detailed(upload_id=upload_id, client=client)
            consecutive_errors = 0
            if resp.status_code == 200 and isinstance(resp.parsed, UnpackStatusModel):
                status = resp.parsed
                state = status.state.lower()
                if state in UNPACK_DONE_STATES:
                    logger.info("Unpack completed in %.1fs", time.monotonic() - t_start)
                    return status
                if state in UNPACK_ERROR_STATES:
                    props = status.additional_properties
                    err = props.get("error") or props.get("detail") or props.get("message") or state
                    raise RuntimeError(f"Server-side unpack failed: {err}")
            elif resp.status_code == 404:
                ok, _ = verify_remote_entry(client, filename=filename, dest_path=dest_path)
                if ok:
                    logger.info("Verified unpacked directory on server in %.1fs", time.monotonic() - t_start)
                    return None
            elif resp.status_code in (401, 403):
                raise RuntimeError(f"HTTP {resp.status_code} polling unpack_status for {upload_id}")
            elif resp.status_code in (422, 500, 507):
                err = resp.parsed if resp.parsed is not None else resp.content.decode("utf-8", errors="ignore")
                raise RuntimeError(f"Server-side unpack failed (HTTP {resp.status_code}): {err}")
        except httpx2.RequestError as exc:
            consecutive_errors += 1
            if consecutive_errors >= 5:
                raise RuntimeError(
                    f"Remote host unresponsive while polling unpack_status for {upload_id}: {exc}"
                ) from exc
            logger.debug("Transient network error polling unpack_status (%d/5): %s", consecutive_errors, exc)

        time.sleep(poll_interval)


def upload_archive(
    target_client: AuthenticatedClient,
    target_url: str,
    archive_path: Path,
    tus_endpoint: str,
    chunk_size: int,
    poll_interval: float,
    verify_ssl: bool,
) -> str:
    """Upload archive to target EcoTaxa via TUS and return the archive_name relative to user's directory."""
    full_tus_url = (
        tus_endpoint
        if tus_endpoint.startswith(("http://", "https://"))
        else f"{target_url.rstrip('/')}/api/{tus_endpoint.lstrip('/')}"
    )
    headers: Dict[str, str] = {}
    if target_client.token:
        headers[target_client.auth_header_name] = (
            f"{target_client.prefix} {target_client.token}"
            if target_client.prefix
            else target_client.token
        )

    dest_folder = f"transfer_{int(time.time())}"
    filetype = "application/zstd" if archive_path.name.lower().endswith(".zst") else "application/zip"
    metadata = {
        "filename": archive_path.name,
        "filetype": filetype,
        "path": dest_folder,
    }

    logger.info("Uploading %s via TUS (%s) ...", archive_path.name, full_tus_url)
    t_start = time.monotonic()
    tc = tus_client.TusClient(full_tus_url, headers=headers)
    uploader = tc.uploader(
        str(archive_path),
        metadata=metadata,
        chunk_size=chunk_size,
        retries=3,
        retry_delay=2,
        verify_tls_cert=verify_ssl,
    )
    uploader.upload()
    logger.info("TUS upload finished in %.1fs", time.monotonic() - t_start)

    upload_id = extract_upload_id(uploader.url)
    unpack_status = wait_for_unpack(
        client=target_client,
        upload_id=upload_id,
        filename=archive_path.name,
        dest_path=f"/{dest_folder}",
        poll_interval=poll_interval,
    )

    if unpack_status is not None:
        if not isinstance(unpack_status.result_paths, Unset) and unpack_status.result_paths:
            return unpack_status.result_paths[0].lstrip("/")
        for key in ("target_path", "path", "dest_path"):
            val = unpack_status.additional_properties.get(key)
            if isinstance(val, str) and val:
                return val.lstrip("/")

    unpacked_name = strip_archive_extension(archive_path.name)
    return f"{dest_folder}/{unpacked_name}"


def start_technical_export(client: AuthenticatedClient, project_id: int) -> int:
    """Call POST /admin/technical_export?project_id=... and return the job ID."""
    resp = technical_export.sync_detailed(client=client, project_id=project_id)
    if resp.status_code != 200 or not isinstance(resp.parsed, int) or isinstance(resp.parsed, bool):
        err = resp.parsed if resp.parsed is not None else resp.content.decode("utf-8", errors="ignore")
        raise RuntimeError(
            f"technical_export failed for project #{project_id}: HTTP {resp.status_code} {err}"
        )
    return resp.parsed


def start_technical_import(
    client: AuthenticatedClient,
    archive_name: str,
    target_project_id: Optional[int],
) -> int:
    """Call POST /admin/technical_import?archive_name=...&target_project_id=... and return the job ID."""
    resp = technical_import.sync_detailed(
        client=client,
        archive_name=archive_name,
        target_project_id=target_project_id if target_project_id is not None else UNSET,
    )
    if resp.status_code != 200 or not isinstance(resp.parsed, int) or isinstance(resp.parsed, bool):
        err = resp.parsed if resp.parsed is not None else resp.content.decode("utf-8", errors="ignore")
        raise RuntimeError(
            f"technical_import failed for '{archive_name}': HTTP {resp.status_code} {err}"
        )
    return resp.parsed


def transfer_project(
    source_url: Optional[str],
    target_url: str,
    project_id: Optional[int] = None,
    target_project_id: Optional[int] = None,
    export_job_id: Optional[int] = None,
    archive_path: Optional[str] = None,
    creds_path: str = "creds.ini",
    workdir: Optional[str] = None,
    keep_file: bool = False,
    tus_endpoint: str = "/user_files/upload",
    chunk_size: int = 32 * 1024 * 1024,
    poll_interval: float = 5.0,
    verify_ssl: bool = True,
) -> Optional[int]:
    """Transfer project_id from source_url to target_url, or import archive_path into target_url."""
    if not verify_ssl:
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except ImportError:
            pass

    t_total = time.monotonic()
    dst_base = normalize_url(target_url)

    temp_ctx = None
    if archive_path is not None:
        local_archive = Path(archive_path)
        if not local_archive.is_file():
            raise FileNotFoundError(f"Archive file '{archive_path}' not found.")
        effective_target_project_id = target_project_id
        dst_client = authenticate(dst_base, creds_path=creds_path, verify_ssl=verify_ssl)
        src_desc = str(local_archive)
        logger.info("Importing local archive %s into %s ...", local_archive, dst_base)
    else:
        if not source_url or project_id is None:
            raise ValueError("source_url and project_id are required when archive_path is not provided.")
        effective_target_project_id = target_project_id if target_project_id is not None else project_id
        src_base = normalize_url(source_url)
        src_client = authenticate(src_base, creds_path=creds_path, verify_ssl=verify_ssl)
        dst_client = authenticate(dst_base, creds_path=creds_path, verify_ssl=verify_ssl)
        src_desc = f"{src_base} #{project_id}"

        # 1. Start technical export on source (unless an existing export_job_id is provided)
        if export_job_id is None:
            logger.info("Starting technical export for source project #%d on %s ...", project_id, src_base)
            export_job_id = start_technical_export(src_client, project_id)
            logger.info("Technical export job #%d started", export_job_id)
        else:
            logger.info("Skipping technical export; using existing export job #%d on %s", export_job_id, src_base)

        # 2. Wait for export job to finish (or verify it is finished)
        export_job = wait_for_job(
            src_client, export_job_id, label="Technical export", poll_interval=poll_interval
        )

        out_file = None
        if not isinstance(export_job.result, Unset):
            out_file = export_job.result.to_dict().get("out_file")
        fallback_filename = out_file or f"export_technical_{project_id}_job_{export_job_id}.tar.zst"

        # 3. Download produced file into workdir or temp directory
        if workdir:
            work_path = Path(workdir)
            work_path.mkdir(parents=True, exist_ok=True)
        else:
            temp_ctx = tempfile.TemporaryDirectory(prefix="ecotaxa_transfer_")
            work_path = Path(temp_ctx.name)

        local_archive = download_job_file(src_client, export_job_id, work_path, fallback_filename)

    try:
        archive_name = upload_archive(
            target_client=dst_client,
            target_url=dst_base,
            archive_path=local_archive,
            tus_endpoint=tus_endpoint,
            chunk_size=chunk_size,
            poll_interval=poll_interval,
            verify_ssl=verify_ssl,
        )

        logger.info(
            "Starting technical import of '%s' (target_project_id=%s) on %s ...",
            archive_name,
            effective_target_project_id if effective_target_project_id is not None else "original",
            dst_base,
        )
        import_job_id = start_technical_import(
            dst_client,
            archive_name,
            target_project_id=effective_target_project_id,
        )
        logger.info("Technical import job #%d started", import_job_id)

        import_job = wait_for_job(
            dst_client, import_job_id, label="Technical import", poll_interval=poll_interval
        )
    finally:
        if temp_ctx is not None and not keep_file:
            temp_ctx.cleanup()
        elif keep_file and temp_ctx is not None:
            logger.info("Temporary directory kept at %s", work_path)

    imported_project_id: Optional[int] = None
    if import_job is not None and not isinstance(import_job.result, Unset):
        res_dict = import_job.result.to_dict()
        logger.info("Technical import result: %s", res_dict)
        if isinstance(res_dict.get("projid"), int):
            imported_project_id = res_dict["projid"]
        elif isinstance(res_dict.get("project_id"), int):
            imported_project_id = res_dict["project_id"]

    logger.info(
        "Transfer complete in %.1fs: %s -> %s (imported project_id=%s)",
        time.monotonic() - t_total,
        src_desc,
        dst_base,
        imported_project_id if imported_project_id is not None else "unknown",
    )
    return imported_project_id


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Transfer an EcoTaxa project from a source EcoTaxa instance to a target EcoTaxa instance, "
            "or import a local archive into a target EcoTaxa instance with --archive."
        )
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Source EcoTaxa URL or host (or target URL when --archive is used).",
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Target EcoTaxa URL or host (or optional target_project_id when --archive is used).",
    )
    parser.add_argument(
        "project_id",
        nargs="?",
        type=int,
        default=None,
        help="Numeric ID of the project on the source EcoTaxa.",
    )
    parser.add_argument(
        "target_project_id",
        nargs="?",
        type=int,
        default=None,
        help="Numeric ID of the target project on the target EcoTaxa (default: same as source project_id).",
    )
    parser.add_argument(
        "-a", "--archive",
        default=None,
        help="Import a local .tar.zst archive directly into the target EcoTaxa instance (skips source export/download).",
    )
    parser.add_argument(
        "--export-job-id",
        type=int,
        default=None,
        help="Skip starting a new technical export and download the result of this existing source job ID.",
    )
    parser.add_argument(
        "--creds",
        default="creds.ini",
        help="Path to creds.ini (default: creds.ini).",
    )
    parser.add_argument(
        "--workdir",
        default=None,
        help="Directory to store the downloaded export archive (default: temporary directory).",
    )
    parser.add_argument(
        "--keep-file",
        action="store_true",
        help="Keep the temporary directory and downloaded archive after transfer.",
    )
    parser.add_argument(
        "--tus-endpoint",
        default="/user_files/upload",
        help="TUS upload endpoint on target (default: /user_files/upload).",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=32 * 1024 * 1024,
        help="TUS upload chunk size in bytes (default: 32M).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Polling interval in seconds for jobs and unpacking (default: 5.0).",
    )
    parser.add_argument(
        "-k", "--insecure", "--no-verify-ssl",
        action="store_false",
        dest="verify_ssl",
        default=True,
        help="Ignore HTTPS certificate validation.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def resolve_cli_args(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> Tuple[Optional[str], str, Optional[int], Optional[int]]:
    """Resolve positional/optional arguments for both full transfer and --archive import modes."""
    if args.archive is not None:
        if args.export_job_id is not None:
            parser.error("--archive and --export-job-id cannot be used together.")
        if args.source is None:
            parser.error("target EcoTaxa URL or host is required with --archive.")

        source_url: Optional[str] = None
        target_project_id: Optional[int] = None

        if args.target is None:
            target_url = args.source
        elif args.project_id is None:
            try:
                target_project_id = int(args.target)
            except ValueError:
                source_url = args.source
                target_url = args.target
            else:
                target_url = args.source
        else:
            source_url = args.source
            target_url = args.target
            target_project_id = args.target_project_id

        return source_url, target_url, args.project_id, target_project_id

    if args.source is None or args.target is None or args.project_id is None:
        parser.error("source, target, and project_id are required unless --archive is specified.")

    return args.source, args.target, args.project_id, args.target_project_id


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    source_url, target_url, project_id, target_project_id = resolve_cli_args(parser, args)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    try:
        transfer_project(
            source_url=source_url,
            target_url=target_url,
            project_id=project_id,
            target_project_id=target_project_id,
            export_job_id=args.export_job_id,
            archive_path=args.archive,
            creds_path=args.creds,
            workdir=args.workdir,
            keep_file=args.keep_file,
            tus_endpoint=args.tus_endpoint,
            chunk_size=args.chunk_size,
            poll_interval=args.poll_interval,
            verify_ssl=args.verify_ssl,
        )
    except Exception as exc:
        logger.error("Transfer failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
