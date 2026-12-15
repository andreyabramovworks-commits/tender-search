import argparse
import json
import logging
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from .classification import DIRECT, NON_TARGET, PARTNER, classify, deduplicate_records, default_rules
from .config import Settings
from .db import Store
from .drive import DriveArchive, DriveError
from .sheets import GoogleSheets, SheetsError
from .source import SourceError, TenderLand

LOG = logging.getLogger("tender-search")


def has_time_to_bid(record, minimum_hours=24):
    """Keep ambiguous dates for review; exclude only certainly expired tenders."""
    value = str(record.get("deadline_at") or "").strip()
    if not value:
        return True
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=ZoneInfo("Europe/Moscow"))
        return deadline.astimezone(UTC) > datetime.now(UTC) + timedelta(hours=minimum_hours)
    except ValueError:
        return True


def sync_review_queues(sheets, records, rules=None, visible_ids=None):
    records = deduplicate_records(records)
    buckets = {"Тендеры": [], "Партнёрам": [], "Нецелевые": []}
    routes = {DIRECT: "Тендеры", PARTNER: "Партнёрам", NON_TARGET: "Нецелевые"}
    for record in records:
        decision = classify(record, rules)
        buckets[routes[decision.bucket]].append({**record, "_decision": decision})
    outcome = sheets.sync_partitioned(buckets)
    if visible_ids is not None and hasattr(sheets, "set_review_visibility"):
        outcome["visibility"] = sheets.set_review_visibility(visible_ids)
    outcome["counts"] = {title: len(items) for title, items in buckets.items()}
    return outcome


def now():
    return datetime.now(UTC).isoformat()


def active_direct_records(records, rules, minimum_hours=24):
    """Return only current direct tenders that belong in documents and AI."""
    return [
        record
        for record in deduplicate_records(records)
        if classify(record, rules).bucket == DIRECT and has_time_to_bid(record, minimum_hours)
    ]


def direct_records(records, rules):
    """Return direct tenders, including old ones retained only as hidden history."""
    return [record for record in deduplicate_records(records) if classify(record, rules).bucket == DIRECT]


def sync_document_registry(store, sheets, records, rules, minimum_hours=24):
    """Publish direct tender documents, hiding rather than deleting stale history."""
    direct = direct_records(records, rules)
    active_ids = {
        record["id"] for record in direct if has_time_to_bid(record, minimum_hours)
    }
    existing_ids = sheets.document_tender_ids() if hasattr(sheets, "document_tender_ids") else set()
    registry = [record for record in direct if record["id"] in active_ids or record["id"] in existing_ids]
    result = sheets.sync_documents(store.documents([record["id"] for record in registry]), registry)
    # A document archive can finish after the morning AI queue was assembled.
    # Publish the new Drive links immediately, rather than leaving a completed
    # archive invisible to AI and the manager/CRM sync until the next full run.
    if hasattr(sheets, "refresh_ai_registry_fields"):
        sheets.refresh_ai_registry_fields()
    if hasattr(sheets, "set_documents_visibility"):
        result["visibility"] = sheets.set_documents_visibility(active_ids)
    return result


def open_store(database_url, wait_seconds=0):
    """Open the single-writer store, optionally waiting for a safe hand-off."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return Store(database_url)
        except RuntimeError as error:
            if str(error) != "Another tender-search process is running" or time.monotonic() >= deadline:
                raise
            LOG.info("Another Tender Search task is active; waiting before refresh")
            time.sleep(5)


def archive_documents(store, records, settings, limit=None):
    """Copy public attachments to Drive only after their link discovery succeeds."""
    if not settings.google_drive_folder_id:
        return {"archived": 0, "skipped": "GOOGLE_DRIVE_FOLDER_ID is missing"}
    by_id = {x["id"]: x for x in records}
    archive = DriveArchive(settings)
    archived = 0
    candidates = []
    documents = store.documents(list(by_id))
    # Older versions could mark a generic ZIP wrapper as ``unpacked`` before
    # its members had actually been persisted to Drive.  Treat that state as
    # complete only when at least one real child archive row exists; otherwise
    # the source attachment must be retried.
    extracted_sources = {
        document["url"][len("zip://") :].split("#", 1)[0]
        for document in documents
        if document.get("access_status") == "archived_from_zip"
        and document.get("archive_status") == "archived"
        and document["url"].startswith("zip://")
    }
    for document in documents:
        # Keep legacy audit rows, but do not attempt telephone/mail links as
        # downloads.  Only public web URLs can be tender attachments.
        if urlparse(document["url"]).scheme not in {"http", "https"}:
            store.set_archive_result(
                document["tender_id"], document["url"], None, "ignored_invalid_link"
            )
            continue
        tenderland_file = "/File/Get?storageId=" in document["url"]
        # TenderLand uses -1 as a placeholder when the attachment is no
        # longer available. Retrying it costs a network timeout and cannot
        # produce a Drive file, so leave it visible in the registry but do
        # not let it delay the whole daily run.
        if "storageId=-1" in document["url"]:
            continue
        unpacked_without_members = (
            document["archive_status"] == "unpacked"
            and document["url"] not in extracted_sources
        )
        if document["kind"] in {"tenderland_card", "source_entry"} or (
            document["archive_status"] in {"archived", "invalid_content"}
            or (document["archive_status"] == "unpacked" and not unpacked_without_members)
        ) or (
            document["archive_status"] == "download_failed" and not tenderland_file
        ):
            continue
        candidates.append(document)
    # Prefer TenderLand's authenticated file store.  Older SourceLink rows are
    # retained for audit/fallback, but must not consume the archive batch first.
    candidates.sort(
        key=lambda document: (0 if "/File/Get?storageId=" in document["url"] else 1, document["tender_id"])
    )
    # A batch must expand coverage across tenders before it fills one huge
    # package.  That creates visible tender folders promptly and makes the
    # document queue useful while the full archive is still running.
    selected, selected_ids = [], set()
    for document in candidates:
        if document["tender_id"] not in selected_ids:
            selected.append(document)
            selected_ids.add(document["tender_id"])
            if limit and len(selected) >= limit:
                break
    if not limit:
        selected = candidates
    for document in selected:
        record = by_id[document["tender_id"]]
        try:
            results, is_zip = archive.archive(record, document)
            if is_zip:
                store.set_archive_result(document["tender_id"], document["url"], None, "unpacked")
                for title, kind, drive_url, digest in results:
                    store.add_extracted_document(
                        document["tender_id"], document["url"], title, kind, drive_url, digest
                    )
                    archived += 1
            else:
                _, _, drive_url, digest = results[0]
                store.set_archive_result(
                    document["tender_id"], document["url"], drive_url, "archived", digest
                )
                archived += 1
        except (DriveError, requests.RequestException, ValueError, zipfile.BadZipFile) as error:
            # TenderLand sometimes serves a stable non-document payload under
            # a .pdf/.docx name.  Retrying it every 15 minutes cannot help,
            # while timeouts and temporary access failures still need retry.
            message = str(error)
            invalid_content = isinstance(error, DriveError) and (
                "instead of a document" in message
                or "does not have a PDF signature" in message
                or "structurally invalid" in message
                or "does not have a supported document signature" in message
            )
            store.set_archive_result(
                document["tender_id"],
                document["url"],
                None,
                "invalid_content" if invalid_content else "download_failed",
            )
            LOG.warning(
                "Drive archive unavailable for tender %s, %s: %s",
                document["tender_id"],
                document["title"][:80],
                str(error)[:180],
            )
    return {"archived": archived}


def cleanup_expired_drive_archives(store, settings, current_time=None):
    """Permanently remove Drive files for tenders whose submission is over.

    The registry itself is kept as an audit trail; only its Drive copy links
    are cleared after a successful deletion.  Unknown deadlines are retained.
    """
    current_time = current_time or datetime.now(UTC)
    expired_ids = set()
    for record in store.records():
        value = str(record.get("deadline_at") or "").strip()
        if not value:
            continue
        try:
            deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=ZoneInfo("Europe/Moscow"))
            if deadline.astimezone(UTC) <= current_time.astimezone(UTC):
                expired_ids.add(str(record["id"]))
        except ValueError:
            continue
    rows = [
        row for row in store.documents(list(expired_ids))
        if row.get("archive_url")
    ]
    result = DriveArchive(settings).delete_archived_files(
        [row["archive_url"] for row in rows]
    )
    deleted_ids = set(result["deleted"])
    removed_rows = 0
    for row in rows:
        archive_url = str(row["archive_url"])
        if any(file_id in archive_url for file_id in deleted_ids):
            store.set_archive_result(
                row["tender_id"], row["url"], None, "expired_deleted"
            )
            removed_rows += 1
    return {
        "expired_tenders": len(expired_ids),
        "drive_files_deleted": len(result["deleted"]),
        "registry_rows_cleared": removed_rows,
        "failed": result["failed"],
    }


def discover_and_sync_documents(
    store, sheets, client, records, rules, archive_limit=None, registry_records=None, minimum_hours=24
):
    """Collect attachment URLs for direct tenders, then publish only attachments.

    The collector fetches HTML pages only. It stores URLs and metadata; tender
    files themselves are intentionally not downloaded at this stage.
    """
    direct_records = [x for x in records if classify(x, rules).bucket == DIRECT]
    direct_ids = [x["id"] for x in direct_records]
    store.seed_document_links(direct_records)
    discovered = 0
    for record in direct_records:
        tenderland_links = []
        source_links = []
        try:
            tenderland_links = client.discover_tenderland_documents(record)
        except Exception as error:  # A card may disappear while its original platform remains available.
            LOG.warning(
                "TenderLand files unavailable for tender %s: %s",
                record["id"],
                str(error)[:180],
            )
        try:
            source_links = client.discover_documents(record)
        except Exception as error:  # The external source is only a supplementary discovery route.
            LOG.warning(
                "Source files unavailable for tender %s: %s",
                record["id"],
                str(error)[:180],
            )
        try:
            links = client._merge_document_links(tenderland_links, source_links)
            # The entry pages are audit records, not attachments. Never let a
            # crawler rediscover one and collide with its unique database row.
            links = [
                link
                for link in links
                if link["url"] not in {record.get("url", ""), record.get("source_url", "")}
            ]
            store.replace_document_links(record["id"], links)
            discovered += len(links)
        except Exception as error:  # One unavailable procurement site must not stop the daily run.
            LOG.warning("Document registry unavailable for tender %s: %s", record["id"], str(error)[:180])
    result = (
        archive_documents(store, direct_records, client.settings, limit=archive_limit)
        if archive_limit != 0
        # This is the count of known document records, not a pending-download
        # queue. Actual downloads are delegated to the archive timer so the
        # daily search remains fast.
        else {"archived": 0, "known_document_links": len(store.documents(direct_ids))}
    )
    registry_records = registry_records if registry_records is not None else direct_records
    result.update(sync_document_registry(store, sheets, registry_records, rules, minimum_hours))
    result["scanned_tenders"] = len(direct_records)
    result["new_links_seen"] = discovered
    return result


def refresh_without_search(settings):
    """Rebuild documents and AI only for current tenders, without a new search."""
    # The archive timer intentionally has the same database lock.  An operator
    # refresh is safe to wait for its short batch instead of failing immediately.
    store = open_store(settings.database_url, wait_seconds=15 * 60)
    try:
        sheets = GoogleSheets(settings)
        reference = sheets.reference(
            {
                "keywords": settings.reference_keywords(),
                "rules": [
                    dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                    for row in default_rules()
                ],
            }
        )
        records = store.records()
        minimum_hours = getattr(settings, "min_remaining_hours", 24)
        records = deduplicate_records(records)
        visible_ids = {record["id"] for record in records if has_time_to_bid(record, minimum_hours)}
        all_direct = direct_records(records, reference["rules"])
        active_direct = active_direct_records(records, reference["rules"], minimum_hours)
        summary = {
            "queues": sync_review_queues(
                sheets, records, reference["rules"], visible_ids=visible_ids
            ),
            "active_tenders": len(active_direct),
        }
        client = TenderLand(settings)
        try:
            client.login()
            try:
                summary["documents"] = discover_and_sync_documents(
                    store,
                    sheets,
                    client,
                    active_direct,
                    reference["rules"],
                    registry_records=all_direct,
                    minimum_hours=minimum_hours,
                )
            except SheetsError as error:
                # A transient publication failure must not leave fresh direct
                # tenders outside the analyst queue.  The document timer will
                # publish their links on its next successful pass.
                LOG.error("Document registry update failed; continuing with AI queue: %s", error)
                summary["documents"] = {"error": type(error).__name__}
        finally:
            client.close()
        summary["ai_analysis"] = sheets.clean_ai_analysis(
            tender_ids=[record["id"] for record in active_direct],
            retained_ids=[record["id"] for record in all_direct],
        )
        return summary
    finally:
        store.close()


def export_snapshot(settings, run_id, summary, records):
    folder = settings.data_dir / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d_%H%M%S_MSK")
    target = folder / f"tenders_{stamp}_{run_id}.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {"run_id": str(run_id), "summary": summary, "tenders": records}, ensure_ascii=False, indent=2
        ),
        encoding="utf8",
    )
    temporary.replace(target)
    return str(target)


def run(settings, args):
    store = Store(settings.database_url)
    client = TenderLand(settings)
    run_id = store.begin_run()
    summary = {"jobs_ok": 0, "jobs_failed": 0, "matches": 0, "details_failed": 0, "synced": False}
    seen = set()
    details_cache = {}
    fatal = None
    try:
        LOG.info("PANEL_STAGE|1|6|Подготовка: подключение к таблице и TenderLand")
        reference = {
            "keywords": settings.reference_keywords() if hasattr(settings, "reference_keywords") else None,
            "rules": [
                dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                for row in default_rules()
            ],
        }
        if not args.collect_only:
            sheets = GoogleSheets(settings)
            sheets.metadata()  # fail before a long collection if access is not configured
            if hasattr(sheets, "reference"):
                reference = sheets.reference(reference)
        client.login()
        if getattr(args, "retry_latest", False):
            retry_of, jobs = store.latest_failed_jobs()
            if not jobs:
                raise SourceError("No failed TenderLand jobs found for retry")
            labels = {
                (item["category"], item["query"]): item["label"]
                for item in (reference["keywords"] or settings.reference_keywords())
            }
            jobs = [{**job, "label": labels.get((job["category"], job["query"]), job["query"])} for job in jobs]
            summary["retry_of"] = retry_of
            LOG.info("Retrying %s failed jobs from run %s", len(jobs), retry_of)
        else:
            jobs = (
                list(settings.jobs(reference["keywords"]))
                if reference["keywords"] is not None
                else list(settings.jobs())
            )
        if args.limit_jobs:
            jobs = jobs[: args.limit_jobs]
        summary["jobs_planned"] = len(jobs)
        lookback_days = (
            getattr(settings, "deep_search_lookback_days", 1827)
            if getattr(args, "deep", False)
            else getattr(settings, "search_lookback_days", 62)
        )
        search_start = datetime.now(UTC).date() - timedelta(days=lookback_days)
        summary["search_lookback_days"] = lookback_days
        summary["skipped_deadline"] = 0
        LOG.info("PANEL_STAGE|2|6|Поиск TenderLand по ключевикам")
        for index, job in enumerate(jobs, 1):
            count = 0
            LOG.info(
                "Job %s/%s: %s %s %s %s",
                index,
                len(jobs),
                job["category"],
                job["mode"],
                job["scope"],
                job["query"],
            )
            try:
                for incoming, raw in client.search(job, earliest=search_start):
                    if not has_time_to_bid(incoming, getattr(settings, "min_remaining_hours", 24)):
                        summary["skipped_deadline"] += 1
                        continue
                    tender_id = incoming["id"]
                    if tender_id not in details_cache:
                        try:
                            details_cache[tender_id] = client.enrich(incoming)
                        except SourceError:
                            summary["details_failed"] += 1
                            details_cache[tender_id] = (incoming, {})
                            LOG.warning(
                                "Detail unavailable for tender %s; missing fields remain empty", tender_id
                            )
                    enriched, detail = details_cache[tender_id]
                    store.upsert({**incoming, **enriched}, {"search": raw, "detail": detail}, job, now())
                    seen.add(tender_id)
                    count += 1
                store.record_job(run_id, job, "success", count)
                summary["jobs_ok"] += 1
                summary["matches"] += count
            except (SourceError, ValueError) as error:
                store.record_job(run_id, job, "failed", count, str(error)[:1000])
                summary["jobs_failed"] += 1
                LOG.error("Job failed: %s", error)
        # A tender no longer returned by the active filter may have closed/been cancelled.
        LOG.info("PANEL_STAGE|3|6|Проверка ранее найденных тендеров")
        missing = [
            x for x in store.records()
            if x["id"] not in seen and has_time_to_bid(x, getattr(settings, "min_remaining_hours", 24))
        ]
        refreshed = set()
        try:
            for incoming, raw in client.refresh(missing, settings.search_modes[0]):
                try:
                    enriched, detail = client.enrich(incoming)
                except SourceError:
                    LOG.warning("Previously found tender %s could not be refreshed", incoming["id"])
                    continue
                store.upsert(enriched, {"search": raw, "detail": detail}, None, now())
                refreshed.add(incoming["id"])
        except SourceError:
            # An unavailable archived card must not prevent delivery of new tenders.
            LOG.warning("Refresh incomplete; delivering new records with partial run status")
        summary["not_refreshed"] = len(missing) - len(refreshed)
        summary["unique_seen"] = len(seen)
        if not args.collect_only:
            LOG.info("PANEL_STAGE|4|6|Распределение тендеров по вкладкам")
            current_records = deduplicate_records(store.records())
            summary["sheets"] = sync_review_queues(
                sheets,
                current_records,
                reference["rules"],
                visible_ids={
                    record["id"]
                    for record in current_records
                    if has_time_to_bid(record, getattr(settings, "min_remaining_hours", 24))
                },
            )
            if hasattr(store, "seed_document_links"):
                LOG.info("PANEL_STAGE|5|6|Ссылки документов и очередь Google Drive")
                minimum_hours = getattr(settings, "min_remaining_hours", 24)
                all_direct = direct_records(current_records, reference["rules"])
                active_records = [record for record in all_direct if has_time_to_bid(record, minimum_hours)]
                try:
                    summary["documents"] = discover_and_sync_documents(
                        store,
                        sheets,
                        client,
                        active_records,
                        reference["rules"],
                        archive_limit=0,
                        registry_records=all_direct,
                        minimum_hours=minimum_hours,
                    )
                except SheetsError as error:
                    # Keep the AI queue complete even when Google Sheets
                    # temporarily rejects the document-registry publication.
                    # The scheduled archive pass retries documents later.
                    LOG.error("Document registry update failed; continuing with AI queue: %s", error)
                    summary["documents"] = {"error": type(error).__name__}
                # Keep the AI sheet as a complete, compact queue of the
                # current direct tenders.  This also refreshes the automatic
                # TenderLand fields and `Документы!F` links before the 09:20
                # AI review starts.
                LOG.info("PANEL_STAGE|6|6|Обновление очереди AI-анализа")
                try:
                    summary["ai_analysis"] = sheets.clean_ai_analysis(
                        tender_ids=[record["id"] for record in active_records],
                        retained_ids=[record["id"] for record in all_direct],
                    )
                except SheetsError as error:
                    # Collection and distribution have already succeeded.  A
                    # temporary Sheets timeout must not mark the whole daily
                    # search as failed or discard its tender results.  The
                    # next queue refresh retries this isolated publication.
                    LOG.error("AI queue update failed; retaining search results: %s", error)
                    summary["ai_analysis"] = {"error": type(error).__name__}
            summary["synced"] = True
    except Exception as error:
        # No credential-bearing response bodies/tracebacks in routine logs.
        fatal = type(error).__name__
        LOG.error("Run stopped (%s): %s", fatal, str(error)[:500])
        summary["fatal_error"] = fatal
    finally:
        client.close()
        summary["http_requests"] = client.request_count
        complete = (
            not fatal
            and not summary["jobs_failed"]
            and not summary["details_failed"]
            and not summary.get("not_refreshed")
            and summary["jobs_ok"] == summary.get("jobs_planned")
        )
        status = (
            "success"
            if complete and summary["synced"]
            else "collected"
            if complete and args.collect_only
            else "partial"
            if not fatal
            else "failed"
        )
        summary["status"] = status
        try:
            summary["report"] = export_snapshot(settings, run_id, summary, store.records())
            store.finish_run(run_id, status, summary)
            LOG.info("Run %s: %s", run_id, json.dumps(summary, ensure_ascii=False))
        finally:
            store.close()
    # One archived TenderLand card can disappear between runs.  Its failed
    # refresh is retained in the report as `partial`, but it must not turn a
    # fully delivered search/sheet/document sync into a failed systemd job.
    soft_partial = (
        status == "partial"
        and summary["synced"]
        and not fatal
        and not summary["jobs_failed"]
        and not summary["details_failed"]
    )
    return 0 if status in {"success", "collected"} or soft_partial else 2


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="TenderLand monitoring without AI")
    sub = parser.add_subparsers(dest="command", required=True)
    collect = sub.add_parser("run")
    collect.add_argument("--collect-only", action="store_true", help="Store results without Google sync")
    collect.add_argument(
        "--limit-jobs", type=int, help="Diagnostic partial run; never reported as full success"
    )
    collect.add_argument(
        "--deep", action="store_true",
        help="Weekly long-window reconciliation; normal runs use SEARCH_LOOKBACK_DAYS",
    )
    collect.add_argument(
        "--retry-latest", action="store_true",
        help="Retry only failed jobs from the latest partial/full-search run",
    )
    sub.add_parser("check")
    sub.add_parser("status")
    sub.add_parser("sync")
    sub.add_parser("sync-documents")
    sub.add_parser("rebuild-documents")
    sub.add_parser("sync-queues")
    sub.add_parser("clean-ai-analysis")
    sub.add_parser("sync-manager-ai")
    sub.add_parser("sync-manager-visibility")
    sub.add_parser("refresh-workflow")
    collect_documents = sub.add_parser("collect-documents")
    collect_documents.add_argument(
        "--id",
        action="append",
        dest="tender_ids",
        help="TenderLand ID to collect; may be repeated. Without it, collect all active direct tenders.",
    )
    archive = sub.add_parser("archive-documents")
    archive.add_argument("--limit", type=int, help="Optional maximum pending files")
    archive.add_argument(
        "--id",
        action="append",
        dest="tender_ids",
        help="TenderLand ID to archive; may be repeated. Without it, archive all active direct tenders.",
    )
    archive.add_argument(
        "--wait-for-lock",
        action="store_true",
        help="Wait for an operator refresh instead of failing when the single-writer lock is busy",
    )
    inspect_files = sub.add_parser("inspect-tenderland-files")
    inspect_files.add_argument("--id", required=True, help="TenderLand ID for authenticated file-route diagnostics")
    sub.add_parser("inspect-document-sheet")
    cleanup = sub.add_parser("cleanup-tender-artifacts")
    cleanup.add_argument("--id", required=True, help="Tender ID whose prior Office XML artefacts will be moved to Drive trash")
    duplicates = sub.add_parser("cleanup-drive-duplicates")
    duplicates.add_argument("--folder-id", required=True, help="Google Drive tender folder whose exact-name duplicates will be moved to trash")
    sub.add_parser(
        "cleanup-expired-drive-archives",
        help="Permanently delete Drive copies only for tenders whose submission deadline has passed",
    )
    sub.add_parser("validate-keywords")
    probe = sub.add_parser("probe")
    probe.add_argument("--query", default="строит++лес")
    probe.add_argument("--scope", choices=["title", "documents"], default="title")
    args = parser.parse_args()
    settings = Settings()
    if args.command == "run":
        if args.limit_jobs is not None and args.limit_jobs < 1:
            parser.error("--limit-jobs must be positive")
        return run(settings, args)
    if args.command in {"probe", "validate-keywords", "check", "inspect-tenderland-files"}:
        client = TenderLand(settings)
        try:
            client.login()
            if args.command == "inspect-tenderland-files":
                record = {"id": args.id}
                entity = client.entity(record)
                page = client.entity_pages[args.id]
                positions = [page.find("StorageId"), page.find("ConvertedStorageId"), page.find("SourceLink")]
                excerpts = [page[max(0, pos - 500) : pos + 1000] for pos in positions if pos >= 0]
                print(json.dumps({"files": entity.get("Files", []), "page_excerpts": excerpts}, ensure_ascii=False))
                return 0
            for mode in settings.search_modes:
                client.open_mode(mode)
                LOG.info("TenderLand %s: access OK", mode)
                if args.command == "probe":
                    job = {"query": args.query, "mode": mode, "scope": args.scope}
                    first = next(client.search(job), None)
                    if first:
                        record, _ = client.enrich(first[0])
                        print(json.dumps(record, ensure_ascii=False, indent=2))
                    else:
                        LOG.info("No matching active tenders in %s", mode)
            if args.command == "validate-keywords":
                for query in dict.fromkeys(j["query"] for j in settings.jobs()):
                    client.validate_syntax(query)
                    LOG.info("Syntax OK: %s", query)
            if args.command == "check":
                store = Store(settings.database_url)
                try:
                    store.records()
                    LOG.info("PostgreSQL schema: OK")
                finally:
                    store.close()
                GoogleSheets(settings).metadata()
                LOG.info("Google Sheets read access: OK (writing is verified by sync)")
        finally:
            client.close()
        return 0
    if args.command == "inspect-document-sheet":
        sheets = GoogleSheets(settings)
        print(json.dumps(sheets.values("'Документы'!A1:I5"), ensure_ascii=False))
        return 0
    if args.command == "cleanup-drive-duplicates":
        removed = DriveArchive(settings).purge_exact_duplicates(args.folder_id)
        print(json.dumps({"drive_duplicates_trashed": removed}, ensure_ascii=False))
        return 0
    if args.command == "refresh-workflow":
        # refresh_without_search owns the store so it can wait for an archive
        # hand-off before acquiring the single-writer advisory lock.
        print(json.dumps(refresh_without_search(settings), ensure_ascii=False))
        return 0
    # The scheduled document timer must never race an operator's complete
    # refresh.  It waits for that refresh to release the single-writer lock;
    # interactive panel jobs retain the immediate, clear error behaviour.
    wait_seconds = 30 * 60 if args.command == "archive-documents" and args.wait_for_lock else 0
    store = open_store(settings.database_url, wait_seconds=wait_seconds)
    try:
        if args.command == "cleanup-expired-drive-archives":
            print(json.dumps(cleanup_expired_drive_archives(store, settings), ensure_ascii=False))
            return 0
        if args.command == "status":
            print(json.dumps(store.status(), ensure_ascii=False, indent=2))
        elif args.command == "sync":
            sheets = GoogleSheets(settings)
            reference = sheets.reference(
                {
                    "keywords": settings.reference_keywords(),
                    "rules": [
                        dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                        for row in default_rules()
                    ],
                }
            )
            current_records = store.records()
            print(
                json.dumps(
                    sync_review_queues(
                        sheets,
                        current_records,
                        reference["rules"],
                        visible_ids={
                            record["id"]
                            for record in current_records
                            if has_time_to_bid(record, getattr(settings, "min_remaining_hours", 24))
                        },
                    ),
                    ensure_ascii=False,
                )
            )
            minimum_hours = getattr(settings, "min_remaining_hours", 24)
            all_direct = direct_records(current_records, reference["rules"])
            active_direct = [record for record in all_direct if has_time_to_bid(record, minimum_hours)]
            client = TenderLand(settings)
            try:
                # Document lists are available from the authenticated TenderLand
                # card, not from an anonymous browser session.
                client.login()
                print(
                    json.dumps(
                        discover_and_sync_documents(
                            store,
                            sheets,
                            client,
                            active_direct,
                            reference["rules"],
                            registry_records=all_direct,
                            minimum_hours=minimum_hours,
                        ),
                        ensure_ascii=False,
                    )
                )
            finally:
                client.close()
            print(json.dumps(sheets.clean_ai_analysis(
                tender_ids=[record["id"] for record in active_direct],
                retained_ids=[record["id"] for record in all_direct],
            ), ensure_ascii=False))
        elif args.command == "sync-documents":
            sheets = GoogleSheets(settings)
            # The registry is the document queue for direct work only, never
            # the full historical database of target/partner/non-target rows.
            records = store.records()
            reference = sheets.reference(
                {
                    "keywords": settings.reference_keywords(),
                    "rules": [
                        dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                        for row in default_rules()
                    ],
                }
            )
            print(json.dumps(sync_document_registry(
                store, sheets, records, reference["rules"], getattr(settings, "min_remaining_hours", 24)
            ), ensure_ascii=False))
        elif args.command == "rebuild-documents":
            sheets = GoogleSheets(settings)
            reference = sheets.reference(
                {
                    "keywords": settings.reference_keywords(),
                    "rules": [
                        dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                        for row in default_rules()
                    ],
                }
            )
            print(json.dumps(sync_document_registry(
                store,
                sheets,
                store.records(),
                reference["rules"],
                getattr(settings, "min_remaining_hours", 24),
            ), ensure_ascii=False))
        elif args.command == "clean-ai-analysis":
            sheets = GoogleSheets(settings)
            reference = sheets.reference({
                "keywords": settings.reference_keywords(),
                "rules": [
                    dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                    for row in default_rules()
                ],
            })
            records = store.records()
            all_direct = direct_records(records, reference["rules"])
            active_direct = active_direct_records(
                records, reference["rules"], getattr(settings, "min_remaining_hours", 24)
            )
            print(json.dumps(sheets.clean_ai_analysis(
                tender_ids=[record["id"] for record in active_direct],
                retained_ids=[record["id"] for record in all_direct],
            ), ensure_ascii=False))
        elif args.command == "sync-manager-ai":
            sheets = GoogleSheets(settings)
            print(json.dumps(sheets.sync_manager_ai_analysis(), ensure_ascii=False))
        elif args.command == "sync-manager-visibility":
            sheets = GoogleSheets(settings)
            print(json.dumps(sheets.sync_manager_ai_visibility(), ensure_ascii=False))
        elif args.command == "sync-queues":
            sheets = GoogleSheets(settings)
            reference = sheets.reference(
                {
                    "keywords": settings.reference_keywords(),
                    "rules": [
                        dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                        for row in default_rules()
                    ],
                }
            )
            records = store.records()
            print(json.dumps(sync_review_queues(
                sheets,
                records,
                reference["rules"],
                visible_ids={
                    record["id"]
                    for record in records
                    if has_time_to_bid(record, getattr(settings, "min_remaining_hours", 24))
                },
            ), ensure_ascii=False))
        elif args.command == "collect-documents":
            sheets = GoogleSheets(settings)
            reference = sheets.reference({
                "keywords": settings.reference_keywords(),
                "rules": [
                    dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                    for row in default_rules()
                ],
            })
            records = active_direct_records(
                store.records(), reference["rules"], getattr(settings, "min_remaining_hours", 24)
            )
            if args.tender_ids:
                requested_ids = {str(tender_id) for tender_id in args.tender_ids}
                records = [record for record in records if record["id"] in requested_ids]
                found_ids = {record["id"] for record in records}
                missing_ids = sorted(requested_ids - found_ids)
                if missing_ids:
                    parser.error(
                        "Tender ID is not an active direct tender: " + ", ".join(missing_ids)
                    )
            client = TenderLand(settings)
            try:
                client.login()
                for record in records:
                    try:
                        links = client.discover_tenderland_documents(record)
                        store.replace_document_links(record["id"], links)
                    except SourceError as error:
                        LOG.warning("TenderLand files unavailable for tender %s: %s", record["id"], error)
            finally:
                client.close()
            all_direct = direct_records(store.records(), reference["rules"])
            print(json.dumps(sync_document_registry(
                store, sheets, all_direct, reference["rules"], getattr(settings, "min_remaining_hours", 24)
            ), ensure_ascii=False))
        elif args.command == "archive-documents":
            if args.limit is not None and args.limit < 1:
                parser.error("--limit must be positive")
            sheets = GoogleSheets(settings)
            reference = sheets.reference({
                "keywords": settings.reference_keywords(),
                "rules": [
                    dict(zip(("id", "priority", "bucket", "name", "all", "any", "reason"), row))
                    for row in default_rules()
                ],
            })
            records = active_direct_records(
                store.records(), reference["rules"], getattr(settings, "min_remaining_hours", 24)
            )
            if args.tender_ids:
                requested_ids = {str(tender_id) for tender_id in args.tender_ids}
                records = [record for record in records if record["id"] in requested_ids]
                found_ids = {record["id"] for record in records}
                missing_ids = sorted(requested_ids - found_ids)
                if missing_ids:
                    parser.error(
                        "Tender ID is not an active direct tender: " + ", ".join(missing_ids)
                    )
            result = archive_documents(store, records, settings, limit=args.limit)
            result.update(sync_document_registry(
                store,
                sheets,
                store.records(),
                reference["rules"],
                getattr(settings, "min_remaining_hours", 24),
            ))
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "cleanup-tender-artifacts":
            record = next((x for x in store.records() if str(x["id"]) == str(args.id)), None)
            if not record:
                parser.error("Tender ID not found")
            removed_drive = DriveArchive(settings).purge_office_artifacts(record)
            removed_db = store.delete_extracted_artifacts(record["id"])
            sheets = GoogleSheets(settings)
            direct_ids = [x["id"] for x in store.records() if classify(x).bucket == DIRECT]
            direct_history = [x for x in store.records() if classify(x).bucket == DIRECT]
            sheets.sync_documents(store.documents(direct_ids), direct_history)
            print(json.dumps({"drive_trashed": removed_drive, "registry_removed": removed_db}, ensure_ascii=False))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
