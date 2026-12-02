"""
Redline stage Lambda -- issue #188, reworked by issue #29.

Before issue #29 this stage materialized the output document in the mock
pipeline by copying a pre-baked, synthetic tracked-changes .docx
(`mock-fixtures/eiaa/pre-baked-redline.docx`) into the review's own output
prefix. The real review stage (infra/lambda/review_stage/handler.py) now
computes the redline and writes it to `outputs/<review_id>/out.docx` itself,
so there is nothing left to copy and the fixture is no longer seeded into the
outputs bucket.

What this stage still owns is the COUPLING issue #188 introduced: the persist
stage records `output_s3_key` onto the reviews row ONLY when the event carries
`output_object_written`, so the download affordance is never shown for an
object that was never materialized. The review stage returns the key as a
CLAIM; this stage turns it into a FACT by HEADing the object, then stamps
`output_object_written: true`. It sits on `pipelineOutputsRole` (the one
pipeline role with outputs-bucket read), which is why the existence check
lives here and not in persist (persist runs on the DynamoDB bookkeeping role
and holds no S3 grant -- data-class isolation, issue #70 AC B).

Fail-closed: if the claimed object is absent (or the check cannot be made),
this stage raises, so the state machine's shared `.addCatch` routes the review
to ERROR (a visible, recoverable terminal state) rather than letting persist
advertise a download that would 404. The raised message is a fixed token --
never an S3 error body.

A review with no decision (ACCEPT, or an ERROR carrying only a reason) has no
`output_s3_key`: there is nothing to verify and the event passes straight
through.

POINTER-ONLY PAYLOAD RULE (issue #19): the event carries S3 keys only -- no
document bytes ever pass through Step Functions history.

Input event shape (pointer-only; from the review stage):
  {
    "review_id": "...",
    "decision": "REQUEST_CHANGE" | "ACCEPT" | null,
    "output_s3_key": null | "outputs/<review_id>/out.docx",
    ...
  }

Output: the input event, plus `output_object_written: true` when an object was
verified (absent otherwise).

Environment variables:
  OUTPUTS_BUCKET   S3 bucket holding outputs/*
"""

import os
from typing import Any

import boto3
from botocore.exceptions import ClientError

OUTPUTS_BUCKET = os.environ.get("OUTPUTS_BUCKET", "")


class OutputObjectMissingError(RuntimeError):
    """The review stage claimed an output object that is not in the bucket."""


def _s3():
    return boto3.client("s3")


def handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    """Step Functions task entry point for the redline (output-verification) stage."""
    output_s3_key = event.get("output_s3_key")

    # No decision / no redline (ACCEPT, or ERROR + reason): nothing to verify.
    if not output_s3_key:
        return event

    review_id = event.get("review_id", "")
    # The key MUST be scoped to exactly outputs/<review_id>/ (backend/src/
    # download.py::_validate_s3_key_bound_to_review, issue #71 AC2): a key
    # outside it would never be downloadable, and must not be recorded.
    if not review_id or not output_s3_key.startswith(f"outputs/{review_id}/"):
        raise OutputObjectMissingError("output_key_out_of_scope")

    if not OUTPUTS_BUCKET:
        # Misconfiguration: fail closed so the review lands in ERROR rather
        # than silently proceeding to persist with no object verified.
        raise RuntimeError("OUTPUTS_BUCKET is not configured for the redline stage.")

    try:
        _s3().head_object(Bucket=OUTPUTS_BUCKET, Key=output_s3_key)
    except ClientError:
        # Fixed token only -- never the S3 error body.
        raise OutputObjectMissingError("output_object_not_found") from None

    # Signal to the persist stage that the object now exists, so it is safe to
    # record output_s3_key onto the reviews row (issue #188 coupling).
    event["output_object_written"] = True
    return event
