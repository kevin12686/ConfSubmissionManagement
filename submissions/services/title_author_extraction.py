import struct
import shutil
import uuid
from pathlib import Path

from django.conf import settings as django_settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from submissions.models import AppSetting, FinalSubmission, InitialPaper
from submissions.services.audit import audit_failure, audit_success
from submissions.services.author_accent_warnings import has_possible_detached_accent
from submissions.services.checks import reset_author_number_exception, split_authors
from submissions.services.builtin_title_author_extractor import get_title_author
from submissions.services.file_inspection import FileInspectionContext
from submissions.services.file_manager import publication_pdf_info, sanitize_filename_part, source_pdf_path
from submissions.services.grobid_extractor import (
    GrobidExtractionError,
    check_grobid_api,
    extract_header_with_grobid,
    is_grobid_service_unavailable_error,
)
from submissions.services.publication_decisions import publication_master_paper_ids
from submissions.services.title_author_verification import generate_verification_image
from submissions.services.verification import text_diff_html, title_similarity, titles_identical
from submissions.services.workflow_evidence import (
    final_submission_state_evidence,
    make_evidence_token,
    require_evidence_token,
    title_author_manual_override_evidence,
    title_author_review_evidence,
)

TITLE_AUTHOR_REVIEW_STATUSES = {"pending", "red_flag", "review_ok"}
TITLE_AUTHOR_EXTRACTION_UPDATE_FIELDS = [
    "extracted_title",
    "extracted_authors",
    "title_author_source",
    "title_author_imported_at",
    "title_author_extraction_status",
    "title_author_extraction_message",
    "title_author_verification_image",
    "title_author_manual_override_reason",
    "title_author_manual_override_at",
    "title_author_review_status",
    "title_author_verified",
    "title_author_verified_at",
    "duplicate_author_review_status",
    "duplicate_author_review_notes",
    "duplicate_author_reviewed_at",
    "author_number_exception_approved",
    "author_number_exception_reason",
    "author_number_exception_author_count",
    "author_number_exception_approved_at",
    "extracted_title_match_status",
    "extracted_title_match_score",
    "extracted_title_match_message",
    "extracted_title_verified",
    "extracted_title_auto_verify_blocked",
    "extracted_title_verified_at",
]


class ExtractionStateChanged(ValueError):
    pass


def publication_review_submissions():
    return FinalSubmission.objects.filter(
        active_version=True,
        discarded=False,
        paper_id_filled__in=publication_master_paper_ids(),
    )


class ManualOverrideError(ValueError):
    pass


def grobid_availability_status(settings_obj=None):
    settings_obj = settings_obj or AppSetting.load()
    if not settings_obj.grobid_enabled:
        return {
            "available": False,
            "level": "secondary",
            "label": "Disabled",
            "message": "GROBID fallback is disabled in Settings.",
        }
    return check_grobid_api(
        settings_obj.grobid_api_url,
        min(settings_obj.grobid_timeout_seconds or 2, 2),
    )


def grobid_unavailable_message(status):
    message = (status or {}).get("message") or "Check Settings before running GROBID extraction."
    if (status or {}).get("label") == "Disabled":
        return message
    return f"GROBID API is unavailable. {message}"


def verification_root():
    path = django_settings.MEDIA_ROOT / "title_author_verification"
    path.mkdir(parents=True, exist_ok=True)
    return path


def verification_image_url(submission):
    if not submission.title_author_verification_image:
        return ""
    image_path = Path(submission.title_author_verification_image)
    if not image_path.exists():
        return ""
    try:
        relative_path = image_path.relative_to(django_settings.MEDIA_ROOT)
    except ValueError:
        return ""
    version = image_path.stat().st_mtime_ns
    return f"{django_settings.MEDIA_URL}{relative_path.as_posix()}?v={version}"


def verification_image_dimensions(submission):
    image_path = Path(submission.title_author_verification_image or "")
    if not image_path.exists():
        return None
    try:
        with image_path.open("rb") as image_file:
            header = image_file.read(24)
        if header[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        width, height = struct.unpack(">II", header[16:24])
        return {"width": width, "height": height}
    except (OSError, struct.error):
        return None


def generate_text_verification_image(pdf_path, extracted_title, extracted_authors, source_label, target_dir):
    return generate_verification_image(
        pdf_path,
        extracted_title,
        extracted_authors,
        source_label,
        target_dir,
        split_authors(extracted_authors),
    )


def _extraction_snapshot(submission):
    current = FinalSubmission.objects.get(pk=submission.pk)
    pdf_path = source_pdf_path(current)
    signature = (
        FileInspectionContext().status(pdf_path).signature
        if pdf_path
        else None
    )
    return {
        "submission": current,
        "state": final_submission_state_evidence(current),
        "pdf_path": (
            str(Path(pdf_path).resolve(strict=False))
            if pdf_path
            else ""
        ),
        "pdf_signature": signature,
    }


def _locked_extraction_target(snapshot):
    current = FinalSubmission.objects.select_for_update().get(
        pk=snapshot["submission"].pk
    )
    if final_submission_state_evidence(current) != snapshot["state"]:
        raise ExtractionStateChanged(
            "Final Submission changed while title/author extraction was running. "
            "No extraction result was applied; review the current record and retry."
        )
    current_pdf = source_pdf_path(current)
    current_path = (
        str(Path(current_pdf).resolve(strict=False))
        if current_pdf
        else ""
    )
    current_signature = (
        FileInspectionContext().status(current_pdf).signature
        if current_pdf
        else None
    )
    if (
        current_path != snapshot["pdf_path"]
        or current_signature != snapshot["pdf_signature"]
    ):
        raise ExtractionStateChanged(
            "Publication PDF changed while title/author extraction was running. "
            "No extraction result was applied; process and extract the current PDF."
        )
    return current


def _promote_verification_image(image_path, submission, source_label):
    image_path = Path(image_path)
    if not image_path.exists():
        return ""
    target_dir = (
        verification_root()
        / sanitize_filename_part(submission.final_submission_id)
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    source_slug = sanitize_filename_part(source_label.lower())
    target = target_dir / (
        f"{sanitize_filename_part(image_path.stem)}-"
        f"{source_slug}-{uuid.uuid4().hex}.png"
    )
    image_path.replace(target)
    return str(target)


def _copy_extraction_fields(source, target):
    for field_name in TITLE_AUTHOR_EXTRACTION_UPDATE_FIELDS:
        setattr(target, field_name, getattr(source, field_name))


def _record_builtin_extraction_error(snapshot, exc):
    with transaction.atomic():
        current = _locked_extraction_target(snapshot)
        current.title_author_extraction_status = "error"
        current.title_author_extraction_message = (
            f"Title/author extraction failed: {exc}"
        )
        current.title_author_review_status = "pending"
        current.title_author_verified = False
        current.title_author_verified_at = None
        current.duplicate_author_review_status = "pending"
        current.duplicate_author_review_notes = ""
        current.duplicate_author_reviewed_at = None
        current.save(
            update_fields=[
                "title_author_extraction_status",
                "title_author_extraction_message",
                "title_author_review_status",
                "title_author_verified",
                "title_author_verified_at",
                "duplicate_author_review_status",
                "duplicate_author_review_notes",
                "duplicate_author_reviewed_at",
                "updated_at",
            ]
        )
    return current


def extract_title_author_for_submission(submission, refresh_author_cache=True):
    snapshot = _extraction_snapshot(submission)
    submission = snapshot["submission"]
    pdf_path = source_pdf_path(submission)
    if not pdf_path:
        _record_builtin_extraction_error(
            snapshot,
            ValueError("Missing PDF file."),
        )
        return False

    target_dir = verification_root() / (
        f".staging-{submission.pk}-{uuid.uuid4().hex}"
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    try:
        title, authors, author_count = get_title_author(
            str(pdf_path), verify=False, verify_folder=str(target_dir)
        )
        image_path, missing_authors = generate_text_verification_image(
            pdf_path,
            title,
            authors,
            "BUILT-IN",
            target_dir,
        )

        submission.extracted_title = title or ""
        submission.extracted_authors = authors or ""
        submission.title_author_source = "built_in_extractor"
        submission.title_author_imported_at = timezone.now()
        submission.title_author_extraction_status = "extracted"
        message = f"Extracted title, authors, and {author_count} author name(s)."
        if missing_authors:
            message += " Some extracted authors could not be highlighted on first page."
        submission.title_author_extraction_message = message
        submission.title_author_verification_image = ""
        submission.title_author_manual_override_reason = ""
        submission.title_author_manual_override_at = None
        submission.title_author_review_status = "pending"
        submission.title_author_verified = False
        submission.title_author_verified_at = None
        submission.duplicate_author_review_status = "pending"
        submission.duplicate_author_review_notes = ""
        submission.duplicate_author_reviewed_at = None
        reset_author_number_exception(submission)
        submission.extracted_title_verified = False
        submission.extracted_title_verified_at = None
        submission.extracted_title_auto_verify_blocked = False
        evaluate_extracted_title_match(submission, save=False)
        with transaction.atomic():
            current = _locked_extraction_target(snapshot)
            _copy_extraction_fields(submission, current)
            current.title_author_verification_image = (
                _promote_verification_image(
                    image_path,
                    current,
                    "built-in",
                )
            )
            current.save(
                update_fields=[
                    *TITLE_AUTHOR_EXTRACTION_UPDATE_FIELDS,
                    "updated_at",
                ]
            )
        submission = current
        if refresh_author_cache:
            from submissions.services.checks import rebuild_paper_authors

            rebuild_paper_authors()
        audit_success(
            "title_author_extract_builtin",
            "Title/author extraction completed.",
            submission=submission,
            reset_flags={
                "title_author_review": True,
                "extracted_title_match": True,
                "duplicate_author_review": True,
                "author_number_exception": True,
            },
            after={
                "extraction_status": submission.title_author_extraction_status,
                "extracted_title": submission.extracted_title,
                "extracted_authors": submission.extracted_authors,
            },
            file_changes={"verification_image": submission.title_author_verification_image},
        )
        return True
    except ExtractionStateChanged as exc:
        audit_failure(
            "title_author_extract_builtin",
            exc,
            "Title/author extraction result was rejected because the record changed.",
            submission=submission,
        )
        return False
    except Exception as exc:
        try:
            submission = _record_builtin_extraction_error(
                snapshot,
                exc,
            )
        except ExtractionStateChanged as stale_exc:
            exc = stale_exc
        audit_failure(
            "title_author_extract_builtin",
            exc,
            "Title/author extraction failed.",
            submission=submission,
            after={"extraction_status": "error", "message": submission.title_author_extraction_message},
        )
        return False
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)


def extract_title_author_with_grobid(submission, refresh_author_cache=True, skip_health_check=False):
    caller_submission = submission
    submission._last_grobid_service_unavailable = False
    settings_obj = AppSetting.load()
    if not skip_health_check:
        health_status = grobid_availability_status(settings_obj)
        if not health_status["available"]:
            error = GrobidExtractionError(grobid_unavailable_message(health_status))
            submission._last_grobid_error = str(error)
            submission._last_grobid_service_unavailable = True
            audit_failure(
                "title_author_extract_grobid",
                error,
                "GROBID title/author extraction skipped because the API is unavailable.",
                submission=submission,
                result_counts={"processed": 0},
                extra={"grobid_health": health_status},
            )
            return False

    if not settings_obj.grobid_enabled:
        error = GrobidExtractionError("GROBID fallback is disabled in Settings.")
        submission._last_grobid_error = str(error)
        submission._last_grobid_service_unavailable = False
        audit_failure(
            "title_author_extract_grobid",
            error,
            "GROBID title/author extraction skipped.",
            submission=submission,
        )
        return False

    snapshot = _extraction_snapshot(submission)
    submission = snapshot["submission"]
    pdf_path = source_pdf_path(submission)
    if not pdf_path:
        error = GrobidExtractionError("Missing PDF file.")
        caller_submission._last_grobid_error = str(error)
        caller_submission._last_grobid_service_unavailable = False
        audit_failure(
            "title_author_extract_grobid",
            error,
            "GROBID title/author extraction failed.",
            submission=submission,
        )
        return False

    target_dir = verification_root() / (
        f".staging-grobid-{submission.pk}-{uuid.uuid4().hex}"
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    try:
        result = extract_header_with_grobid(
            pdf_path,
            settings_obj.grobid_api_url,
            settings_obj.grobid_timeout_seconds,
        )
        image_path, missing_authors = generate_text_verification_image(
            pdf_path,
            result.title,
            result.authors,
            "GROBID",
            target_dir,
        )
        message = f"Extracted by GROBID: title, authors, and {result.author_count} author name(s)."
        if missing_authors:
            message += " Some extracted authors could not be highlighted on first page."

        submission.extracted_title = result.title or ""
        submission.extracted_authors = result.authors or ""
        submission.title_author_source = "grobid"
        submission.title_author_imported_at = timezone.now()
        submission.title_author_extraction_status = "extracted"
        submission.title_author_extraction_message = message
        submission.title_author_verification_image = ""
        submission.title_author_manual_override_reason = ""
        submission.title_author_manual_override_at = None
        submission.title_author_review_status = "pending"
        submission.title_author_verified = False
        submission.title_author_verified_at = None
        submission.duplicate_author_review_status = "pending"
        submission.duplicate_author_review_notes = ""
        submission.duplicate_author_reviewed_at = None
        reset_author_number_exception(submission)
        submission.extracted_title_verified = False
        submission.extracted_title_verified_at = None
        submission.extracted_title_auto_verify_blocked = False
        evaluate_extracted_title_match(submission, save=False)
        with transaction.atomic():
            current = _locked_extraction_target(snapshot)
            _copy_extraction_fields(submission, current)
            current.title_author_verification_image = (
                _promote_verification_image(
                    image_path,
                    current,
                    "grobid",
                )
            )
            current.save(
                update_fields=[
                    *TITLE_AUTHOR_EXTRACTION_UPDATE_FIELDS,
                    "updated_at",
                ]
            )
        submission = current
        if refresh_author_cache:
            from submissions.services.checks import rebuild_paper_authors

            rebuild_paper_authors()
        audit_success(
            "title_author_extract_grobid",
            "GROBID title/author extraction completed.",
            submission=submission,
            reset_flags={
                "title_author_review": True,
                "extracted_title_match": True,
                "duplicate_author_review": True,
                "author_number_exception": True,
            },
            after={
                "extraction_status": submission.title_author_extraction_status,
                "extracted_title": submission.extracted_title,
                "extracted_authors": submission.extracted_authors,
                "missing_highlighted_authors": missing_authors,
            },
            file_changes={"verification_image": submission.title_author_verification_image},
        )
        return True
    except Exception as exc:
        caller_submission._last_grobid_error = str(exc)
        caller_submission._last_grobid_service_unavailable = (
            is_grobid_service_unavailable_error(exc)
        )
        audit_failure(
            "title_author_extract_grobid",
            exc,
            "GROBID title/author extraction failed without changing existing extraction.",
            submission=submission,
            extra={
                "service_unavailable": (
                    caller_submission._last_grobid_service_unavailable
                )
            },
        )
        return False
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)


def apply_title_author_manual_override(
    submission,
    title,
    authors,
    reason,
    refresh_author_cache=True,
    *,
    expected_evidence_token=None,
):
    title = (title or "").strip()
    authors = (authors or "").strip()
    reason = (reason or "").strip()
    if not reason:
        raise ManualOverrideError("Manual override reason is required.")
    if not title and not authors:
        raise ManualOverrideError("Manual override requires an extracted title or extracted authors.")

    caller_submission = submission
    if expected_evidence_token is None:
        expected_evidence_token = make_evidence_token(
            "title-author-manual-override",
            title_author_manual_override_evidence(submission),
        )
    current = FinalSubmission.objects.get(pk=submission.pk)
    require_evidence_token(
        expected_evidence_token,
        "title-author-manual-override",
        title_author_manual_override_evidence(current),
    )

    before = {
        "extracted_title": current.extracted_title,
        "extracted_authors": current.extracted_authors,
        "title_author_source": current.title_author_source,
        "title_author_review_status": current.title_author_review_status,
        "extracted_title_verified": current.extracted_title_verified,
    }
    pdf_path = source_pdf_path(current)
    pending_root = None
    generated_image = None
    image_message = ""
    if pdf_path:
        pending_root = verification_root() / ".pending" / uuid.uuid4().hex
        try:
            generated_image, missing_authors = generate_text_verification_image(
                pdf_path,
                title,
                authors,
                "MANUAL OVERRIDE",
                pending_root,
            )
            if missing_authors:
                image_message = " Some manually entered authors could not be highlighted on first page."
        except Exception as exc:
            image_message = f" Verification image generation failed: {exc}"

    promoted_image = None
    try:
        with transaction.atomic():
            submission = FinalSubmission.objects.select_for_update().get(
                pk=caller_submission.pk
            )
            require_evidence_token(
                expected_evidence_token,
                "title-author-manual-override",
                title_author_manual_override_evidence(submission),
            )
            if generated_image and generated_image.exists():
                target_dir = (
                    verification_root()
                    / sanitize_filename_part(submission.final_submission_id)
                )
                target_dir.mkdir(parents=True, exist_ok=True)
                promoted_image = target_dir / (
                    f"{generated_image.stem}-{uuid.uuid4().hex}.png"
                )
                generated_image.replace(promoted_image)

            submission.extracted_title = title
            submission.extracted_authors = authors
            submission.title_author_source = "manual_override"
            submission.title_author_imported_at = timezone.now()
            submission.title_author_extraction_status = "extracted"
            submission.title_author_extraction_message = (
                "Title/authors manually overridden by editor." + image_message
            )
            submission.title_author_manual_override_reason = reason
            submission.title_author_manual_override_at = timezone.now()
            submission.title_author_verification_image = (
                str(promoted_image) if promoted_image else ""
            )
            submission.title_author_review_status = "pending"
            submission.title_author_verified = False
            submission.title_author_verified_at = None
            submission.duplicate_author_review_status = "pending"
            submission.duplicate_author_review_notes = ""
            submission.duplicate_author_reviewed_at = None
            reset_author_number_exception(submission)
            submission.extracted_title_verified = False
            submission.extracted_title_verified_at = None
            submission.extracted_title_auto_verify_blocked = False
            evaluate_extracted_title_match(submission, save=False)
            update_fields = [
                "extracted_title",
                "extracted_authors",
                "title_author_source",
                "title_author_imported_at",
                "title_author_extraction_status",
                "title_author_extraction_message",
                "title_author_manual_override_reason",
                "title_author_manual_override_at",
                "title_author_verification_image",
                "title_author_review_status",
                "title_author_verified",
                "title_author_verified_at",
                "duplicate_author_review_status",
                "duplicate_author_review_notes",
                "duplicate_author_reviewed_at",
                "author_number_exception_approved",
                "author_number_exception_reason",
                "author_number_exception_author_count",
                "author_number_exception_approved_at",
                "extracted_title_match_status",
                "extracted_title_match_score",
                "extracted_title_match_message",
                "extracted_title_verified",
                "extracted_title_auto_verify_blocked",
                "extracted_title_verified_at",
                "updated_at",
            ]
            submission.save(update_fields=update_fields)
            if refresh_author_cache:
                from submissions.services.checks import rebuild_paper_authors

                rebuild_paper_authors()
            audit_success(
                "title_author_manual_override",
                "Title/author extracted metadata manually overridden.",
                submission=submission,
                changed_fields=[
                    "extracted_title",
                    "extracted_authors",
                    "title_author_source",
                    "title_author_manual_override_reason",
                ],
                before=before,
                after={
                    "extracted_title": submission.extracted_title,
                    "extracted_authors": submission.extracted_authors,
                    "title_author_source": submission.title_author_source,
                    "title_author_review_status": submission.title_author_review_status,
                    "extracted_title_verified": submission.extracted_title_verified,
                    "reason": reason,
                },
                reset_flags={
                    "title_author_review": True,
                    "duplicate_author_review": True,
                    "author_number_exception": True,
                },
                file_changes={
                    "verification_image": submission.title_author_verification_image
                },
            )
    except Exception:
        if promoted_image and promoted_image.exists():
            promoted_image.unlink()
        raise
    finally:
        if pending_root:
            shutil.rmtree(pending_root, ignore_errors=True)

    for field_name in update_fields:
        if field_name != "updated_at":
            setattr(caller_submission, field_name, getattr(submission, field_name))
    return submission


def _needs_title_author_extraction_review(submission):
    has_extraction = bool(submission.extracted_title or submission.extracted_authors)
    review_status = submission.title_author_review_status
    return bool(
        not has_extraction
        or review_status in {"pending", "red_flag"}
        or submission.title_author_extraction_status == "error"
    )


def is_grobid_suspicious(submission):
    return bool(
        submission.title_author_extraction_status == "error"
        or submission.title_author_review_status == "red_flag"
    )


def extraction_overwrite_summary():
    active = publication_review_submissions()
    return {
        "active_count": active.count(),
        "with_extraction": active.filter(
            Q(extracted_title__gt="") | Q(extracted_authors__gt="")
        ).count(),
        "title_author_reviewed": active.filter(title_author_review_status="review_ok").count(),
        "title_matched": active.filter(extracted_title_verified=True).count(),
    }


def extract_active_title_authors(mode="needs_review"):
    extracted = 0
    errors = 0
    skipped = 0
    submissions = publication_review_submissions()
    for submission in submissions:
        if mode != "all" and not _needs_title_author_extraction_review(submission):
            skipped += 1
            continue
        if extract_title_author_for_submission(submission, refresh_author_cache=False):
            extracted += 1
        else:
            errors += 1
    if extracted:
        from submissions.services.checks import rebuild_paper_authors

        rebuild_paper_authors()
    return {"extracted": extracted, "errors": errors, "skipped": skipped, "mode": mode}


def extract_grobid_for_suspicious_rows():
    extracted = 0
    errors = 0
    submissions = list(
        publication_review_submissions().order_by("pk")
    )
    candidates = [submission for submission in submissions if is_grobid_suspicious(submission)]
    skipped = len(submissions) - len(candidates)
    health_status = grobid_availability_status()
    if not health_status["available"]:
        result = {
            "extracted": 0,
            "errors": 0,
            "skipped": len(candidates),
            "mode": "grobid_suspicious",
            "aborted": True,
            "message": grobid_unavailable_message(health_status),
        }
        audit_failure(
            "title_author_extract_grobid_batch",
            GrobidExtractionError(result["message"]),
            "GROBID suspicious-row extraction was not started because the API is unavailable.",
            result_counts=result,
            extra={"grobid_health": health_status, "candidate_count": len(candidates)},
        )
        return result

    stopped = False
    stop_message = ""
    for index, submission in enumerate(candidates):
        if extract_title_author_with_grobid(
            submission,
            refresh_author_cache=False,
            skip_health_check=True,
        ):
            extracted += 1
        elif getattr(submission, "_last_grobid_service_unavailable", False):
            stopped = True
            stop_message = (
                getattr(submission, "_last_grobid_error", "")
                or "GROBID became unavailable during batch extraction."
            )
            skipped += len(candidates) - index
            break
        else:
            errors += 1
    if extracted:
        from submissions.services.checks import rebuild_paper_authors

        rebuild_paper_authors()
    result = {
        "extracted": extracted,
        "errors": errors,
        "skipped": skipped,
        "mode": "grobid_suspicious",
        "stopped": stopped,
        "message": stop_message,
    }
    if stopped:
        audit_failure(
            "title_author_extract_grobid_batch",
            GrobidExtractionError(stop_message),
            "GROBID suspicious-row extraction stopped because the API became unavailable.",
            result_counts=result,
        )
    else:
        audit_success(
            "title_author_extract_grobid_batch",
            "GROBID extraction completed for suspicious rows.",
            result_counts=result,
        )
    return result


def verify_title_author(submission, *, expected_evidence_token=None):
    set_title_author_review_status(
        submission,
        "review_ok",
        expected_evidence_token=expected_evidence_token,
    )


def unverify_title_author(submission, *, expected_evidence_token=None):
    set_title_author_review_status(
        submission,
        "pending",
        expected_evidence_token=expected_evidence_token,
    )


@transaction.atomic
def set_title_author_review_status(
    submission,
    status,
    *,
    expected_evidence_token=None,
):
    if status not in TITLE_AUTHOR_REVIEW_STATUSES:
        raise ValueError(f"Unsupported title/author review status: {status}")
    caller_submission = submission
    submission = FinalSubmission.objects.select_for_update().get(pk=submission.pk)
    if expected_evidence_token is not None:
        require_evidence_token(
            expected_evidence_token,
            "title-author-review",
            title_author_review_evidence(submission),
        )
    if status == "review_ok" and (
        not submission.extracted_title.strip()
        or not submission.extracted_authors.strip()
    ):
        raise ValueError(
            "Review OK requires both an extracted title and extracted authors."
        )
    submission.title_author_review_status = status
    if status == "review_ok":
        submission.title_author_verified = True
        submission.title_author_verified_at = timezone.now()
        if submission.extracted_title and submission.final_submission_title:
            submission.extracted_title_verified = True
            submission.extracted_title_auto_verify_blocked = False
            submission.extracted_title_verified_at = timezone.now()
            evaluate_extracted_title_match(submission, save=False)
    else:
        submission.title_author_verified = False
        submission.title_author_verified_at = None
        submission.extracted_title_verified = False
        submission.extracted_title_auto_verify_blocked = True
        submission.extracted_title_verified_at = None
        evaluate_extracted_title_match(submission, save=False)
    submission.save(
        update_fields=[
            "title_author_review_status",
            "title_author_verified",
            "title_author_verified_at",
            "extracted_title_verified",
            "extracted_title_auto_verify_blocked",
            "extracted_title_verified_at",
            "updated_at",
        ]
    )
    audit_success(
        "title_author_review_update",
        f"Title/author review status changed to {status}.",
        submission=submission,
        after={"title_author_review_status": status},
    )
    for field_name in (
        "title_author_review_status",
        "title_author_verified",
        "title_author_verified_at",
        "extracted_title_verified",
        "extracted_title_auto_verify_blocked",
        "extracted_title_verified_at",
        "extracted_title_match_status",
        "extracted_title_match_score",
        "extracted_title_match_message",
    ):
        setattr(caller_submission, field_name, getattr(submission, field_name))
    return submission


def evaluate_extracted_title_match(
    submission,
    save=True,
    apply=True,
    include_diff=True,
):
    final_title = submission.final_submission_title or ""
    extracted_title = submission.extracted_title or ""
    score = title_similarity(final_title, extracted_title)
    extracted_title_verified = submission.extracted_title_verified
    extracted_title_verified_at = submission.extracted_title_verified_at

    if not final_title or not extracted_title:
        status = "missing"
        message = "Missing Final Submission Title or extracted title."
        extracted_title_verified = False
        extracted_title_verified_at = None
    elif titles_identical(final_title, extracted_title):
        if submission.extracted_title_auto_verify_blocked:
            status = "pending"
            message = "Titles are identical, but this record was manually moved back to unverified."
        else:
            status = "verified"
            message = "Extracted title is identical to Final Submission Title. Auto-verified."
            extracted_title_verified = True
            extracted_title_verified_at = extracted_title_verified_at or timezone.now()
    elif score is not None and score >= 90:
        status = "verified" if extracted_title_verified else "pending"
        message = f"Extracted title similarity with Final Submission Title: {score}%."
    else:
        status = "title_mismatch"
        message = f"Extracted title similarity with Final Submission Title: {score or 0}%."
        if not extracted_title_verified:
            extracted_title_verified_at = None

    if apply or save:
        submission.extracted_title_match_status = status
        submission.extracted_title_match_score = score
        submission.extracted_title_match_message = message
        submission.extracted_title_verified = extracted_title_verified
        submission.extracted_title_verified_at = extracted_title_verified_at

    if save:
        submission.save(
            update_fields=[
                "extracted_title_match_status",
                "extracted_title_match_score",
                "extracted_title_match_message",
                "extracted_title_verified",
                "extracted_title_verified_at",
                "updated_at",
            ]
        )

    is_identical = titles_identical(final_title, extracted_title)
    is_verified = bool(
        extracted_title_verified
        or (
            submission.title_author_review_status == "review_ok"
            and extracted_title
            and final_title
        )
    )
    return {
        "status": status,
        "score": score,
        "message": message,
        "is_identical": is_identical,
        "is_verified": is_verified,
        "verified_with_diff": bool(is_verified and not is_identical),
        "needs_verification": bool(extracted_title and final_title and not is_verified),
        "diff_html": (
            text_diff_html(final_title, extracted_title) if include_diff else ""
        ),
    }


def verify_extracted_title(submission):
    submission.extracted_title_verified = True
    submission.extracted_title_auto_verify_blocked = False
    submission.extracted_title_verified_at = timezone.now()
    evaluate_extracted_title_match(submission, save=False)
    submission.save(
        update_fields=[
            "extracted_title_verified",
            "extracted_title_auto_verify_blocked",
            "extracted_title_verified_at",
            "extracted_title_match_status",
            "extracted_title_match_score",
            "extracted_title_match_message",
            "updated_at",
        ]
    )
    audit_success(
        "title_match_verify",
        "Extracted title match verified.",
        submission=submission,
        after={
            "extracted_title_match_status": submission.extracted_title_match_status,
            "extracted_title_match_score": submission.extracted_title_match_score,
        },
    )


def unverify_extracted_title(submission):
    submission.extracted_title_verified = False
    submission.extracted_title_auto_verify_blocked = True
    submission.extracted_title_verified_at = None
    evaluate_extracted_title_match(submission, save=False)
    submission.save(
        update_fields=[
            "extracted_title_verified",
            "extracted_title_auto_verify_blocked",
            "extracted_title_verified_at",
            "extracted_title_match_status",
            "extracted_title_match_score",
            "extracted_title_match_message",
            "updated_at",
        ]
    )
    audit_success(
        "title_match_unverify",
        "Extracted title match moved back to unverified.",
        submission=submission,
        reset_flags={"extracted_title_match": True},
    )


def title_author_extraction_rows(
    query="",
    status_filter="needs_verification",
    include_display_details=True,
):
    submissions = publication_review_submissions().order_by(
        "paper_id_filled", "final_submission_id"
    )
    if query:
        submissions = submissions.filter(
            Q(final_submission_id__icontains=query)
            | Q(paper_id_filled__icontains=query)
            | Q(final_submission_title__icontains=query)
            | Q(final_submission_authors__icontains=query)
            | Q(extracted_title__icontains=query)
            | Q(extracted_authors__icontains=query)
        )
        submissions = submissions.distinct()

    rows = []
    for submission in submissions:
        title_match = evaluate_extracted_title_match(
            submission,
            save=False,
            apply=False,
            include_diff=include_display_details,
        )
        has_extraction = bool(submission.extracted_title or submission.extracted_authors)
        review_status = submission.title_author_review_status
        needs_verification = has_extraction and review_status in {"pending", "red_flag"}
        missing_extraction = not has_extraction
        needs_attention = bool(
            missing_extraction
            or needs_verification
            or submission.title_author_extraction_status == "error"
        )
        row = (
            {
                "submission": submission,
                "publication_pdf": (
                    publication_pdf_info(submission)
                    if include_display_details
                    else None
                ),
                "image_url": (
                    verification_image_url(submission)
                    if include_display_details
                    else ""
                ),
                "image_dimensions": (
                    verification_image_dimensions(submission)
                    if include_display_details
                    else None
                ),
                "has_extraction": has_extraction,
                "grobid_suspicious": is_grobid_suspicious(submission),
                "needs_verification": needs_verification,
                "needs_attention": needs_attention,
                "missing_extraction": missing_extraction,
                "title_match": title_match,
            }
        )
        if _title_author_row_matches(row, status_filter):
            rows.append(row)
    return rows


def hydrate_title_author_extraction_rows(rows):
    hydrated = []
    for row in rows:
        submission = row["submission"]
        hydrated.append(
            {
                **row,
                "evidence_token": make_evidence_token(
                    "title-author-review",
                    title_author_review_evidence(submission),
                ),
                "publication_pdf": publication_pdf_info(submission),
                "image_url": verification_image_url(submission),
                "image_dimensions": verification_image_dimensions(submission),
                "authors_with_accent_warning": [
                    name
                    for name in dict.fromkeys(split_authors(submission.extracted_authors))
                    if has_possible_detached_accent(name)
                ],
                "title_match": evaluate_extracted_title_match(
                    submission,
                    save=False,
                    apply=False,
                    include_diff=True,
                ),
            }
        )
    return hydrated


def _title_author_row_matches(row, status_filter):
    submission = row["submission"]
    review_status = submission.title_author_review_status
    title_match = row["title_match"]
    if status_filter == "needs_verification":
        return row["needs_attention"]
    if status_filter == "pending":
        return review_status == "pending"
    if status_filter == "red_flag":
        return review_status == "red_flag"
    if status_filter == "review_ok":
        return review_status == "review_ok"
    if status_filter == "reviewed_differences":
        return bool(review_status == "review_ok" and not title_match["is_identical"])
    if status_filter == "missing":
        return row["missing_extraction"]
    if status_filter == "verified":
        return review_status == "review_ok"
    if status_filter == "errors":
        return submission.title_author_extraction_status == "error"
    if status_filter == "manual_override":
        return submission.title_author_source == "manual_override"
    if status_filter == "title_mismatch":
        return title_match["status"] == "title_mismatch"
    return True


def filter_title_author_extraction_rows(rows, status_filter):
    return [row for row in rows if _title_author_row_matches(row, status_filter)]
