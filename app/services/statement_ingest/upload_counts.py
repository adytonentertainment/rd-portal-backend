"""The numbers an upload screen shows, computed from what is actually true.

Every admin-facing count about an upload comes from here, so the activity
panel, the upload page and the failure report can never disagree, and none of
them repeats a number the server merely remembered.

Two rules, both learned the hard way on the PUB26H2 drop (December 2026):

  * Files received is counted ON DISK while the upload still has its incoming
    copies. The running tally in stats["received_files"] was overwritten by
    concurrent batches: the panel said "583 of 1,508" with 1,076 files on the
    server, and the client reasonably concluded the data was gone. A count you
    can re-derive beats a count you have to trust.

  * Statements are not files. A statement is a PDF + an XLSX, so "712 of
    1,508" read as 712 statements out of 1,508 when it meant files, out of 754
    statements. Every count says which it is, and the expected statement total
    comes from the declared file names, not from halving a file count.
"""

import os
from typing import Dict, Optional

from app.models.statements import StatementUpload
from app.services.statement_ingest.filename_parser import parse_statement_filename
from app.services.statement_ingest.storage import incoming_dir

_STATEMENT_EXTENSIONS = (".pdf", ".xlsx")


def _files_on_disk(upload_id: int) -> Optional[int]:
    directory = incoming_dir(upload_id)
    if not os.path.isdir(directory):
        return None
    with os.scandir(directory) as entries:
        return sum(1 for entry in entries if entry.is_file())


def upload_counts(upload: StatementUpload) -> Dict[str, Optional[int]]:
    """{files_expected, files_received, statements_expected, unreadable_names}.

    files_expected      files the browser declared before sending (None for
                        uploads older than manifests)
    files_received      files that actually arrived
    statements_expected distinct period+account statements among the declared
                        names this server can read (None without a manifest)
    unreadable_names    declared statement files whose names this server
                        cannot read — they will not be ingested, and knowing
                        that during the transfer beats discovering it after
    """
    stats = upload.stats or {}
    manifest = stats.get("manifest") or {}

    # Disk is authoritative until sorting starts. After that the incoming
    # folder is reclaimed (a few unsorted leftovers may remain), so it no
    # longer means "what arrived". But sorting only starts after finalize, and
    # finalize refuses unless every declared file is on disk at its declared
    # size — so a sorted upload with a manifest received exactly that manifest.
    if stats.get("sort"):
        files_received = len(manifest) if manifest else (upload.file_count or 0)
    else:
        on_disk = _files_on_disk(upload.id)
        files_received = on_disk if on_disk is not None else (upload.file_count or 0)

    keys = set()
    unreadable = 0
    for name in manifest:
        if os.path.splitext(name)[1].lower() not in _STATEMENT_EXTENSIONS:
            continue
        parsed = parse_statement_filename(name)
        if parsed is None:
            unreadable += 1
        else:
            keys.add((parsed.period_code, parsed.account_code))

    return {
        "files_expected": len(manifest) or None,
        "files_received": files_received,
        "statements_expected": len(keys) if manifest else None,
        "unreadable_names": unreadable,
    }


def _n(value: Optional[int]) -> str:
    return f"{value:,}" if isinstance(value, int) else "?"


def describe_upload_error(upload: StatementUpload, counts: Dict) -> Optional[Dict[str, str]]:
    """The upload-level problem as {reason, what_to_do}, or None.

    Cancelled and abandoned transfers are described from the CURRENT counts,
    not the sentence stored when it happened: that sentence froze whatever the
    broken tally said at the time ("583 file(s) had arrived" with 1,076 on
    disk). Anything else is a pipeline-stage error and keeps its own text.
    """
    stats = upload.stats or {}
    raw = stats.get("error")
    if not raw:
        return None
    raw = str(raw)
    arrived = f"{_n(counts.get('files_received'))} of {_n(counts.get('files_expected'))} files"

    if stats.get("cancelled_at") or raw.startswith("Upload cancelled"):
        who = stats.get("cancelled_by_email")
        return {
            "reason": (
                f"Upload cancelled{f' by {who}' if who else ''} after {arrived} had arrived"
            ),
            "what_to_do": (
                "Nothing from this upload was ingested, and a cancelled upload "
                "can't be continued. Upload the full set of files again."
            ),
        }
    if raw.startswith("Upload abandoned"):
        return {
            "reason": (
                f"The browser stopped sending files after {arrived}, and the "
                f"upload was closed automatically"
            ),
            "what_to_do": (
                "Nothing from this upload was ingested. Upload the full set of "
                "files again, and keep the upload tab open until it finishes."
            ),
        }
    return None
