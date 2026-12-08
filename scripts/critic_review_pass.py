#!/usr/bin/env python3
"""
Adversarial critic pass (issue #82): manifest-exact critic prompt assembly
(reusing #81's shared assembler), structured validated output, bounded
retry, terminal statuses, and per-attempt ledgering -- the critic-pass
mirror of #81's `scripts/primary_review_pass.py:run_primary_pass`.

Implements ARCHITECTURE.md -> "Data flow -- a single review" step 16 (the
critic half): invoke `critic_model_id` from the active model policy against
the playbook, the standard-form diff, the anchored clause text, the
counterparty document the primary pass read (issue #618 -- the original
manifest withheld it, which stopped being defensible once issue #380 retired
the standard-form diff and left the critic reasoning over the primary's JSON
alone), and the primary reviewer's output. Every attempt is ledgered in
a finally path, exactly like the primary pass. On schema failure, exactly
ONE bounded structured-output retry; if the retry also fails,
`status=ERROR` -- ARCHITECTURE.md -> Two-pass review:
"Critic-pass failure is terminal -- never a silent single-pass DONE."

This module deliberately reuses #81's `primary_review_pass.py` for the
system-prompt assembly (guidance + binary overlay + playbook -- identical
for both passes per the #29/#30 manifest), the critic user-content
assembler (`assemble_user_content_critic` -- since issue #148 the SAME
cached document block the primary sends, followed by the critic's role
suffix, so the two requests are byte-identical up to that suffix), the
model-facing tool schema (one projection, both passes), the output-schema validation
(`validate_model_response`), and the token-count heuristic
(`estimate_tokens`) rather than duplicating them -- there is exactly one
prompt-manifest assembler and one schema validator for both passes, per
issue #29.

MOCKED-MODEL (owner-approved, issue #81/#82 body 2026-07-10): this module
is driven entirely by an injected `model_client.BedrockModelClient`
(ordinarily `FakeBedrockClient`). No live Bedrock, no network, fully
deterministic and offline.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable, Optional  # noqa: UP035

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC_DIR = REPO_ROOT / "backend" / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"

for _dir in (BACKEND_SRC_DIR, SCRIPTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import config as _config  # noqa: E402
import critic_dossiers as _critic_dossiers  # noqa: E402
import hard_ledger as _hard_ledger  # noqa: E402
import model_client as _model_client  # noqa: E402
import model_output_schema as _mos  # noqa: E402
import primary_review_pass as pp  # noqa: E402
import replacement_text_enforcement as _rte  # noqa: E402

# Cost-model constants mirrored from primary_review_pass.py / reviews.py
# (issue #81's convention: each module owns its own copy of these small
# shared sentinels; tests/test_critic_reconciliation_82.py cross-checks
# against pp's copy, which is itself cross-checked against reviews.py).
MAX_INPUT_TOKENS = pp.MAX_INPUT_TOKENS
MAX_RETRIES_PER_PASS = pp.MAX_RETRIES_PER_PASS
# Issue #658: there is no flat `MAX_OUTPUT_TOKENS` to re-export any more.
# The critic's budget follows the SAME document sizing the primary pass
# uses (`model_client.output_budget_for_document`, ceilinged by
# `model_client.openrouter_model_max_output_tokens`), and truncation gets the
# same dedicated retry allowance -- if anything the critic needs both more:
# its prompt carries the primary pass's full output on top of the document,
# and its own answer restates the issues it contests.
MAX_TRUNCATION_RETRIES_PER_PASS = pp.MAX_TRUNCATION_RETRIES_PER_PASS

# ---------------------------------------------------------------------------
# Fail-closed `reason` TOKENS for this pass's bounded-retry terminal
# (issue #665, moved here by issue #670).
#
# Issue #665 minted these and classified the terminal in
# `review_spine.critic_failure_reason`, which left the pass itself returning
# a terminal with no `reason` key -- the same reason-less shape issue #670
# found on the two primary-pass terminals, kept honest here only by the
# spine remembering to classify it. The classification now happens where the
# `last_error` is produced, so the pass's own return contract carries the
# diagnosis; `review_spine` re-exports these names and reads what the pass
# named (its own classifier stays as the fallback for a result that names
# nothing, which is what the `reconciliation.run_two_pass_review` contract
# still permits).
#
# The two classes are materially different operator diagnoses:
#
#   * `schema_invalid` -- the critic answered with JSON the output contract
#     rejected. Issue #673 MEASURED this class against live OpenRouter
#     traffic. The lead is the schema-enforcement setting and the model.
#   * `invalid_json` -- the body was not readable as JSON at all: the
#     prose-preamble / markdown-fence class `pp._extract_json_object`
#     exists to unwrap. A different lead entirely.
#
# Anything else keeps the residual `critic_retry_exhausted`, whose copy says
# only what is actually known.
REASON_CRITIC_RETRY_EXHAUSTED = "critic_retry_exhausted"
REASON_CRITIC_INVALID_JSON = "critic_invalid_json"
REASON_CRITIC_SCHEMA_INVALID = "critic_schema_invalid"

#: `last_error` TOKEN -> the reason token the bounded-retry terminal records
#: for it. Keyed by `pp._error_token`'s output -- the "TOKEN: detail"
#: convention `pp.validate_model_response` writes and the invocation ledger
#: already stores per attempt -- never by the ": detail" remainder, which can
#: quote the model's own text (the #425/#443 rule: only a controlled token
#: crosses into an operator-facing string). A token absent from this map
#: falls back to `REASON_CRITIC_RETRY_EXHAUSTED`; adding an entry here is all
#: it takes to split a new class out.
LAST_ERROR_REASONS = {
    "invalid_json": REASON_CRITIC_INVALID_JSON,
    "schema_invalid": REASON_CRITIC_SCHEMA_INVALID,
}


def retry_exhausted_reason(last_error: Any) -> str:
    """The `reason` token for this pass's bounded-retry terminal, classified
    from `last_error`'s fixed-vocabulary TOKEN half alone."""
    return LAST_ERROR_REASONS.get(pp._error_token(last_error), REASON_CRITIC_RETRY_EXHAUSTED)


def _issue_key_sort(key: str) -> tuple[int, str]:
    """Numeric-ish order for `I2` before `I10`, so a message naming several
    keys reads in the order the first reviewer numbered them."""
    return (len(key), key)


#: `ModelInvocationRecord.schema_error_location` tokens for
#: `critic_delta_rejection`'s three cross-response checks (issue #157). They
#: are not jsonschema failures, so there is no schema path to record; each is
#: a fixed name for the check that fired, never the issue keys it found.
CRITIC_DELTA_DISPOSITION_MISSING = "critic_delta_disposition_missing"
CRITIC_DELTA_DISPOSITION_REPEATED = "critic_delta_disposition_repeated"
CRITIC_DELTA_KEPT_WITHOUT_COUNTERPART = "critic_delta_kept_without_counterpart"
#: Issue #147: a hard-rejection ledger entry with no disposition, or with more
#: than one, in `critic_delta.ledger_dispositions`.
CRITIC_DELTA_LEDGER_DISPOSITION_MISSING = "critic_delta_ledger_disposition_missing"
CRITIC_DELTA_LEDGER_DISPOSITION_REPEATED = "critic_delta_ledger_disposition_repeated"


def critic_delta_rejection(
    primary_output: dict[str, Any],
    response: dict[str, Any],
    schema: dict[str, Any],
    *,
    location_sink: Callable[[str], None] | None = None,
    hard_ledger_rule_ids: Sequence[str] = (),
) -> str | None:
    """`"schema_invalid: <detail>"` when the critic's `critic_delta` does not
    account for the first reviewer's issues, else `None` (issue #137, ADR 0001
    amendment 2026-09-17).

    THE CROSS-RESPONSE HALF OF THE DISPOSITION CONTRACT. The artifact types a
    disposition (`issue_id`, `disposition`, `reason`) and an override, but
    "every first-reviewer issue has exactly one disposition" is a statement
    about TWO responses, which a response-local JSON Schema cannot express --
    the same reason `primary_review_pass._duplicate_issue_key_error` exists. So
    it is enforced here, where the first reviewer's output is in hand, and
    reported under the SAME `schema_invalid` token as the validator's own
    rejections: the ADR calls a missing disposition a schema failure, and one
    vocabulary keeps `LAST_ERROR_REASONS` / `critic_schema_invalid` and the
    informed retry working unchanged.

    Three rejections:

      * a first-reviewer issue with NO disposition (the silent-ratification
        hole: a critic that never mentions an issue has neither kept nor
        dropped it, and the reconcile step cannot tell which);
      * a first-reviewer issue disposed of TWICE (two verdicts on one issue,
        which the reconcile step would have to arbitrate);
      * (issue #138) a KEEP or REVISE for a first-reviewer issue the critic's
        own `issues` do not carry (`reconciliation
        .kept_issue_keys_without_counterpart`): the critic's issues are the
        final review, so the kept issue would vanish under a disposition
        that says it stays.

    Deliberately NOT rejected: a disposition or an override naming an
    `issue_id` the first reviewer never raised. Such an entry is noise, not a
    gap -- it leaves every first-reviewer issue accounted for -- and a
    rejection here spends a paid retry, and on a repeat kills the review, over
    a field the reconciler can simply ignore.

    Only ever the controlled `I<digits>` keys are interpolated into the
    message -- both artifacts constrain `issue_key`/`issue_id` to that pattern,
    and a key that failed it was rejected by the schema before this ran -- so
    the message carries no document or model prose (the #425/#443 rule for
    anything that becomes a retry correction or an error token's detail).

    A no-op on an artifact whose `CriticDelta` defines no `dispositions` (the
    superseded v1/v2 contracts), and when the first reviewer raised no issue
    (an ACCEPT: nothing to dispose of, and a `null` critic_delta is fine).

    `location_sink` (issue #157, default `None`): on a rejection, called once
    with the fixed `CRITIC_DELTA_*` token(s) of the check(s) that fired,
    joined with ";" in the same order as the message -- the ledger's
    `schema_error_location` for this attempt. Never an interpolated key.

    `hard_ledger_rule_ids` (issue #147, default empty): the hard-rejection
    ledger's rule ids (`hard_ledger.ledger_rule_ids`). Two more rejections,
    the ledger's half of the same contract: a ledger entry with NO
    disposition in `critic_delta.ledger_dispositions`, and one disposed of
    more than once (`hard_ledger.disposition_problems`). They apply on an
    ACCEPT too -- the ledger does not depend on the first reviewer having
    raised anything. The rule ids interpolated are the playbook's own
    identifiers, never document or model prose. A disposition naming a rule
    id the ledger does not hold is ignored, like an unknown `issue_id`.
    """
    critic_delta_def = (schema.get("definitions") or {}).get("CriticDelta") or {}
    if "dispositions" not in (critic_delta_def.get("properties") or {}):
        return None
    reviewer_keys = {
        issue["issue_key"]
        for issue in primary_output.get("issues") or []
        if isinstance(issue, dict) and isinstance(issue.get("issue_key"), str)
    }
    delta = response.get("critic_delta") or {}
    dispositions = [d for d in delta.get("dispositions") or [] if isinstance(d, dict)]
    disposed = [d.get("issue_id") for d in dispositions]

    problems: list[str] = []
    checks: list[str] = []
    missing = sorted(reviewer_keys - set(disposed), key=_issue_key_sort)
    if missing:
        problems.append(
            "critic_delta.dispositions has no disposition for first-reviewer "
            f"issue(s) {', '.join(missing)} -- every first-reviewer issue needs "
            "exactly one (KEEP, REVISE or DROP)"
        )
        checks.append(CRITIC_DELTA_DISPOSITION_MISSING)
    repeated = sorted(
        {key for key in disposed if key in reviewer_keys and disposed.count(key) > 1},
        key=_issue_key_sort,
    )
    if repeated:
        problems.append(
            "critic_delta.dispositions disposes of issue_id(s) "
            f"{', '.join(repeated)} more than once"
        )
        checks.append(CRITIC_DELTA_DISPOSITION_REPEATED)
    # Issue #138: a KEEP or REVISE says the critic stands behind the issue,
    # and its own `issues` ARE the final review -- so an issue kept there but
    # absent here would be silently dropped under a "same issue" reason. The
    # reconciler refuses that shape too; checking it here spends the critic's
    # informed retry on it first. One pairing rule for both callers (a local
    # import: `reconciliation` imports this module).
    import reconciliation  # noqa: PLC0415

    vanished = reconciliation.kept_issue_keys_without_counterpart(primary_output, response)
    if vanished:
        problems.append(
            "critic_delta.dispositions KEEPs or REVISEs first-reviewer issue(s) "
            f"{', '.join(sorted(vanished, key=_issue_key_sort))} that your own "
            '"issues" do not carry -- an issue you KEEP or REVISE appears in '
            "your issues with the same playbook_topic_id; one you do not stand "
            "behind is a DROP"
        )
        checks.append(CRITIC_DELTA_KEPT_WITHOUT_COUNTERPART)
    if hard_ledger_rule_ids:
        ledger_missing, ledger_repeated = _hard_ledger.disposition_problems(
            hard_ledger_rule_ids, response
        )
        if ledger_missing:
            problems.append(
                "critic_delta.ledger_dispositions has no disposition for hard-rejection "
                f"ledger rule(s) {', '.join(ledger_missing)} -- every ledger entry needs "
                "exactly one (CLEARED with block_id and span, or ASSERT)"
            )
            checks.append(CRITIC_DELTA_LEDGER_DISPOSITION_MISSING)
        if ledger_repeated:
            problems.append(
                "critic_delta.ledger_dispositions disposes of ledger rule(s) "
                f"{', '.join(ledger_repeated)} more than once"
            )
            checks.append(CRITIC_DELTA_LEDGER_DISPOSITION_REPEATED)
    if not problems:
        return None
    if location_sink is not None:
        location_sink(";".join(checks))
    return "schema_invalid: " + "; ".join(problems)


def run_critic_pass(
    *,
    review_id: str,
    primary_output: dict[str, Any],
    playbook: dict[str, Any],
    model_client: "_model_client.BedrockModelClient",  # noqa: UP037
    model_id: str,
    ledger_write: Callable[["_model_client.ModelInvocationRecord"], None],  # noqa: UP037
    doc_text: str = "",
    max_input_tokens: int = MAX_INPUT_TOKENS,
    toaster_guidance: str = "",
    instructions_text: str = "",
    notes_mode: str = "external",
    markup_intensity: str = "medium",
    max_retries: int = MAX_RETRIES_PER_PASS,
    max_truncation_retries: int = MAX_TRUNCATION_RETRIES_PER_PASS,
    system_blocks_override: list[dict[str, Any]] | None = None,
    playbook_hash_override: str | None = None,
    output_schema_path: Path = pp.OUTPUT_SCHEMA_PATH,
    block_map: dict[str, Any] | None = None,
    cancel_checkpoint: Callable[[], None] | None = None,
    attempt_diagnostic_write: Optional[Callable[[dict[str, Any]], None]] = None,  # noqa: UP045
    hard_ledger: Sequence[dict[str, Any]] | None = None,
    dossiers: Sequence[dict[str, Any]] | None = None,
    known_topic_ids: Optional[Any] = None,  # noqa: UP045
    leak_check_lines: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run the adversarial critic pass end-to-end (data-flow step 16, critic
    half).

    `known_topic_ids` (owner decision 2026-12-02, issue #24; default `None`
    -> unchecked): the same seam as `primary_review_pass.run_primary_pass`'s.
    An issue (or added issue) citing a topic id the active playbook does not
    have is rejected like a schema violation, so the critic gets its one
    informed retry and then fails closed as `critic_schema_invalid`.

    `output_schema_path` (issue #624): the same seam as
    `primary_review_pass.run_primary_pass` -- see that function's own
    identical argument. Defaults to `pp.OUTPUT_SCHEMA_PATH`
    (`playbooks/output-schema-v3.json` since issue #627's hard cutover), the
    ACTIVE contract, and feeds this pass's three schema seams (tool schema,
    provider-projected schema, `pp.validate_model_response`) from one place.
    A caller running the two passes against different artifacts would be
    reconciling two different response shapes, so both passes take the
    argument and neither derives it from the other.

    Returns one of:
      {"status": "ERROR", "reason": "document_too_large", ...}
        -- issue #618: the assembled critic prompt exceeded
        `max_input_tokens`. The critic's own mirror of the primary pass's
        step-14 gate (`primary_review_pass.run_primary_pass`), and like it
        the single authoritative failure point for an oversized prompt: NO
        model call is attempted. It matters more here than it looks, because
        the critic prompt is the larger of the two -- it now carries the
        document AND the primary's full structured output on top of it.
      {"status": "OK", "response": {...}, "attempts": N}
        -- schema-valid critic response obtained within the retry budget.
      {"status": "ERROR", "reason": <token>,
       "attempts": N, "last_error": ...}
        -- still schema-invalid after the one bounded retry. Per
        ARCHITECTURE.md -> Two-pass review, this is terminal: the caller
        must NOT reconcile a partial/failed critic response into a silent
        single-pass DONE result. `reason` is `retry_exhausted_reason`'s
        classification of `last_error` (issue #665, moved into this module
        by issue #670): every terminal this pass returns names its cause,
        because the spine propagates that key onto the reviews row and a
        null one leaves the operator with "the exact cause was not
        identified".

    `model_id` is config-checked against the single-region-native-only
    policy before any invocation is attempted (raises
    `model_client.ModelPolicyViolation` on a forbidden inference-profile
    prefix), identically to the primary pass.

    `toaster_guidance` (issue #398, default `""`) and `instructions_text`
    (issue #483, epic #481, default `""`) are rendered by the SHARED
    `pp.render_request_control_text` exactly as the primary pass renders
    them, so the critic's self-check reasons over the same per-review
    guidance and the same standing instructions the primary pass saw, and
    (through the shared `pp.assemble_system_blocks`) the same judged-NL Floor
    obligations -- the critic can therefore catch a Floor violation, or a
    guidance/instructions conflict, the primary pass missed.
    `markup_intensity` (issue #54, default `"medium"`) rides the same seam
    for the same reason: the critic judges the primary's markup against the
    intensity the reviewer actually asked for. `medium` adds nothing. Since
    issue #148 all three follow the counterparty document, in the role
    suffix, rather than preceding the cached prefix.

    `doc_text` (issue #618, default `""`): the counterparty document text
    the PRIMARY pass reviewed, verbatim -- `scripts/review_spine.py::
    run_review` passes the identical string to both passes. Before this, the
    critic reasoned over the primary's JSON alone: with issue #380's retired
    standard-form diff, the `STANDARD_FORM_DIFF`/`ANCHORED_CLAUSES` blocks
    arrived permanently empty, so the critic could not check a single one of
    the primary's claims against the document they came from. Those two
    blocks are gone entirely since issue #627 (see
    `pp.assemble_user_prompt_primary` for why), which leaves this document
    block as the critic's only evidence -- and the reason it is not
    optional in practice. Default
    `""` omits the block entirely (see
    `pp.assemble_user_prompt_critic`), reproducing pre-#618 prompts exactly
    for callers that pass no document.

    `max_input_tokens` (issue #618, default `MAX_INPUT_TOKENS`): the
    pre-call cap the assembled prompt is checked against -- see the
    `document_too_large` return above.

    `notes_mode` (issue #520, epic #519 item A, default `"external"`): the
    audience this review's footnotes are written for. Accepted here and
    DELIBERATELY not branched on -- items B/C/D make the modes differ. Item A
    exists so the mode is a pipeline INPUT rather than a post-hoc filter: the
    prompt itself changes by mode, and generating internal reasoning into a
    counterparty-bound field and stripping it on the way out is exactly the
    posture the leakage scan exists to prevent. Threading it now means B can
    be a prompt change with no plumbing attached.

    `attempt_diagnostic_write` (issue #643, default `None`): the same
    DEBUG-ONLY per-attempt sink `primary_review_pass.run_primary_pass`
    takes, emitted from this pass's own ledgering `finally` with
    `pass_name="critic"` -- see that function's docstring for the shape, and
    for why the full message and the rejected schema path/value go to an
    injected sink instead of onto the ledgered record. Both passes take it
    for the same reason both take `ledger_write`: a live run that cannot say
    what the critic sent is as undiagnosable as one that cannot say what the
    primary sent.

    `block_map` (issue #137, default `None`): the addressing view over the
    SAME normalized paragraphs the primary pass was given
    (`primary_review_pass.run_primary_pass`'s own argument of this name;
    `review_spine.run_review` passes the one object to both). Under ADR 0001
    the critic authors its own `block_patches`/`block_ops`, so its transcript
    is proven against this map INSIDE the pass's bounded retry exactly as the
    primary's is -- a critic edit that does not prove costs it the one informed
    retry rather than surviving to stage 5. The critic's block ids therefore
    cannot be anything but the primary's: one map, two passes. Omitted, the
    proof is skipped, as in the primary pass.

    The critic's response is also held to its disposition contract against
    `primary_output` -- see `critic_delta_rejection`. Both post-validation
    rejections spend the SAME retry budget and surface through the unchanged
    failure classification (`critic_schema_invalid` for a missing
    disposition; the residual `critic_retry_exhausted` for a transcript that
    never proved).

    `system_blocks_override` / `playbook_hash_override` (issue #479,
    default `None`): the OPF digest-mode seam, mirroring
    `primary_review_pass.run_primary_pass`'s own params of the same names
    -- see that function's docstring. `scripts/review_spine.py::run_review`
    passes the SAME composed blocks and hash to both passes, so primary and
    critic always read identical OPF knowledge.

    `hard_ledger` (issue #147, default `None`): the hard-rejection ledger
    `hard_ledger.build_ledger` opened before either pass ran. Non-empty, it
    is rendered into the critic's role suffix
    (`hard_ledger.render_critic_ledger_block`), and every entry must carry
    exactly one `critic_delta.ledger_dispositions` entry -- checked by
    `critic_delta_rejection` inside this pass's bounded retry, so a missing
    one costs the informed retry first and, repeated, ends the review as
    `critic_schema_invalid`. Empty or `None` changes nothing: the prompt is
    byte-identical to a review with no ledger.

    `dossiers` (issue #40, default `None`): the critic dossiers
    `critic_dossiers.select_dossiers` chose after the reviewer pass, in
    their stable order, each the engine's own object. Rendered WHOLE after
    the first reviewer's output (`pp.render_critic_dossiers_block`). The set
    is bounded by the same `max_input_tokens` gate as everything else here:
    when the dossiers would put the prompt over it, whole dossiers are
    dropped from the END of the order until it fits
    (`critic_dossiers.fit_to_budget`) -- never one cut -- and only if the
    prompt is still over with none left does the pass fail closed as
    `document_too_large`, exactly as before. Every result carries
    `"dossiers": {"sent": [...], "dropped_over_budget": [...]}` (clause ids
    only). Empty or `None` changes nothing: the prompt is byte-identical to
    a review with no dossiers.

    `leak_check_lines` (issue #250, owner decision 2026-12-07; default
    `None`): the early leakage check's findings on the first reviewer's
    output, as fixed-text lines (`leakage_scan.render_early_leak_lines`:
    an issue id, a field and a category, never the matched wording),
    rendered after the ledger (`pp.render_critic_leak_check_block`). No
    extra model call: it is a note in this pass's input. Empty or `None`
    changes nothing: the prompt is byte-identical to a review whose first
    pass was clean.
    """
    _model_client.enforce_single_region_native_model_id(model_id)
    ledger_entries = list(hard_ledger or ())
    ledger_rule_ids = _hard_ledger.ledger_rule_ids(ledger_entries)

    # Issue #562: same plumbed capability descriptor as run_primary_pass --
    # see that function's identical comment. Issue #567 (below) is now a
    # real consumer.
    model_capabilities = (
        model_client.capabilities(model_id) if hasattr(model_client, "capabilities") else None
    )

    # Issue #418: same seam as run_primary_pass -- see that function's
    # identical comment. Resolved once, threaded into invoke() below ONLY
    # when set.
    # Issue #522: `notes_mode` reaches both projections here for the same
    # reason it does in run_primary_pass -- see that function's identical
    # comment. The critic's own `critic_delta.added_issues` `$ref` the same
    # `Issue` definition, so an added issue may carry an internal note in
    # exactly the modes the primary pass may.
    tool_spec = (
        _mos.model_facing_output_schema(output_schema_path, notes_mode=notes_mode)
        if _config.structured_output_enabled()
        else None
    )

    # Issue #567: same seam as run_primary_pass -- see that function's
    # identical comment. Resolved once from the SAME model_capabilities
    # above, threaded into invoke() below ONLY when set.
    output_schema = (
        _mos.project_output_schema_for_provider(path=output_schema_path, notes_mode=notes_mode)
        if (model_capabilities or {}).get("structured_outputs")
        else None
    )

    # Issue #479/#573: `pp.resolve_pen_rules_bundle` -- see
    # primary_review_pass.run_primary_pass's own identical usage. The SAME
    # bundle also drives `pp.assemble_system_blocks`'s
    # `render_replacement_text_modes_block`, so the critic's system prompt
    # states the same per-topic modes this enforcement judges it against.
    pen_rules_bundle = pp.resolve_pen_rules_bundle(playbook)

    # Issue #627: OFF under a block-transcript contract, for exactly the
    # reason and by exactly the seam the primary pass uses -- see
    # `pp.authors_block_transcripts`. Both passes read the SAME artifact, so
    # they cannot disagree about whether the model authors replacement text.
    pass_time_replacement_text_enforcement_off = pp.authors_block_transcripts(
        pp.load_output_schema(output_schema_path)
    )

    system_blocks = (
        system_blocks_override
        if system_blocks_override is not None
        else pp.assemble_system_blocks(playbook, notes_mode=notes_mode)
    )
    system_prompt_text = pp.render_system_prompt(system_blocks)
    # Issue #143: same capability read as run_primary_pass's -- decides
    # whether the system blocks go to `invoke()` as a list (cache breakpoint
    # intact) or as the rendered string, and (issue #148) whether the user
    # content is the cached document block plus this pass's role suffix.
    prompt_caching_enabled = bool((model_capabilities or {}).get("prompt_caching"))
    # Issue #148: the critic's request is byte-identical to the primary's up
    # to the end of the document block -- same tool schema, same system
    # blocks, same cached document block -- so on the primary's model it
    # reads both cache breakpoints the primary just wrote. Everything
    # role-specific (the per-review control layer, which both suffixes open
    # with; the critic tasking; the primary's output) follows the document.
    request_control_text = pp.render_request_control_text(
        instructions_text=instructions_text,
        markup_intensity=markup_intensity,
        toaster_guidance=toaster_guidance,
        notes_mode=notes_mode,
    )
    hard_ledger_text = _hard_ledger.render_critic_ledger_block(ledger_entries)
    leak_check_text = pp.render_critic_leak_check_block(list(leak_check_lines or ()))

    def _user_content(selected: Sequence[dict[str, Any]]) -> "str | list[dict[str, Any]]":  # noqa: UP037
        return pp.assemble_user_content_critic(
            primary_output=primary_output,
            doc_text=doc_text,
            prompt_caching_enabled=prompt_caching_enabled,
            request_control_text=request_control_text,
            hard_ledger_text=hard_ledger_text,
            leak_check_text=leak_check_text,
            dossier_text=pp.render_critic_dossiers_block(
                _critic_dossiers.render_dossier_lines(selected)
            ),
        )

    # Issue #40: the dossier SET is bounded by the step-14 gate below. Whole
    # dossiers come off the end of the stable order until the prompt fits;
    # with none selected this is the one assembly it always was.
    sent_dossiers, dossiers_dropped_over_budget = _critic_dossiers.fit_to_budget(
        list(dossiers or ()),
        lambda selected: (
            pp.assembled_prompt_tokens(
                system_blocks,
                _user_content(selected),
                tool_spec=tool_spec,
                output_schema=output_schema,
            )
            <= max_input_tokens
        ),
    )
    dossier_report = {
        "sent": [dossier.get("clause_id") for dossier in sent_dossiers],
        "dropped_over_budget": dossiers_dropped_over_budget,
    }
    user_prompt = _user_content(sent_dossiers)
    # Issue #267: same projection as the primary pass -- assemble_system_blocks
    # is the single shared seam, so this hash is identical to the primary
    # pass's for the same playbook.
    projected_hash = (
        playbook_hash_override
        if playbook_hash_override is not None
        else pp.projected_playbook_hash(pp.project_playbook_for_prompt(playbook))
    )

    # Issue #618: the critic's mirror of the primary pass's step-14 gate --
    # SAME `pp.assembled_prompt_tokens` measurement, SAME cap, SAME
    # `document_too_large` token -- checked BEFORE any model call, so an
    # oversized prompt costs nothing and fails closed instead of being
    # rejected mid-flight by the provider. Fails closed rather than dropping
    # the document: a critic silently critiquing a review of a document it
    # was not shown is the outcome this gate exists to prevent.
    # Issue #144: the schemas this call carries count toward the gate too.
    assembled_tokens = pp.assembled_prompt_tokens(
        system_blocks, user_prompt, tool_spec=tool_spec, output_schema=output_schema
    )
    if assembled_tokens > max_input_tokens:
        return {
            "status": "ERROR",
            "reason": "document_too_large",
            "assembled_tokens": assembled_tokens,
            "max_input_tokens": max_input_tokens,
            "dossiers": dossier_report,
        }

    attempts_allowed = 1 + max_retries
    # Issue #658: truncation's own allowance -- see run_primary_pass.
    truncation_retries_left = max(0, max_truncation_retries)
    last_error: Any = None
    # Issues #417 / #527 follow-up: identical reasoning to the primary pass
    # (see run_primary_pass) -- the critic runs the same bounded-retry loop
    # against the same provider, so it needs the same informed retry. It is
    # if anything the MORE truncation-prone of the two: its prompt carries the
    # primary pass's full output on top of the document, and its own answer
    # restates the issues it contests.
    correction: Any = None
    # Issue #658: the budget is sized from the same document the primary
    # pass read, clamped by THIS pass's own model's declared output cap (the
    # critic may run on a different model). No caller-supplied override --
    # see run_primary_pass's identical block.
    # QA W8 item 4: cap minus reasoning allowance -- see run_primary_pass.
    output_budget_ceiling = _model_client.openrouter_content_budget_ceiling(model_id)
    attempt_max_output_tokens = _model_client.output_budget_for_document(
        pp.estimate_tokens(doc_text), output_budget_ceiling
    )

    attempt = 0
    while attempt < attempts_allowed:
        attempt += 1
        # Same contract as run_primary_pass: outside the try, so a raised
        # cancellation reaches the caller instead of consuming a retry. The
        # critic is the slower of the two passes in practice (a single Kimi K3
        # attempt was measured at 205s), which makes this the checkpoint most
        # likely to be the one that actually fires.
        if cancel_checkpoint is not None:
            cancel_checkpoint()
        outcome = "failure"
        raw_response = None
        # QA W8 item 1: same per-attempt failure box as run_primary_pass.
        attempt_failure: BaseException | None = None
        replacement_text_failures: list[str] = []
        # Issue #643: same per-attempt schema-rejection box as
        # run_primary_pass -- see that function's identical comment.
        schema_errors: list[dict[str, Any]] = []
        # Issue #157: same per-attempt schema-LOCATION box as
        # run_primary_pass, fed by both the validator and this pass's own
        # `critic_delta_rejection` -- see that function's identical comment.
        schema_locations: list[str] = []
        # Issue #414: same timing seam as run_primary_pass -- see that
        # function's identical comment.
        attempt_started_monotonic = time.monotonic()
        attempt_duration_ms: int | None = None
        # Issue #144: bound before the call for the same reason as
        # run_primary_pass's `attempt_user_prompt` -- the ledger write in
        # `finally` must estimate what THIS attempt sent.
        # Issue #148: `append_user_content_suffix`, as in run_primary_pass, so
        # a retry correction on the cached block-list form never rewrites the
        # cached document block.
        attempt_user_prompt = pp.append_user_content_suffix(
            user_prompt, pp.render_retry_correction_block(correction)
        )
        try:
            # Issue #418: same "only when set" kwarg-threading as
            # run_primary_pass -- see that function's identical comment.
            invoke_kwargs: dict[str, Any] = dict(  # noqa: C408
                model_id=model_id,
                # Issue #143: the block list when this model caches, so the
                # playbook block's `cache_control` reaches the wire -- the
                # same system blocks the primary sent, so a critic on the
                # primary's model reads the cache the primary just wrote.
                system_prompt=system_blocks if prompt_caching_enabled else system_prompt_text,
                user_prompt=attempt_user_prompt,
                max_output_tokens=attempt_max_output_tokens,
            )
            if tool_spec is not None:
                invoke_kwargs["tool_spec"] = tool_spec
            # Issue #567: same "only when set" kwarg-threading as tool_spec
            # above, independently resolved.
            if output_schema is not None:
                invoke_kwargs["output_schema"] = output_schema
            raw_response = model_client.invoke(**invoke_kwargs)
            attempt_duration_ms = int((time.monotonic() - attempt_started_monotonic) * 1000)
            is_valid, parsed_or_error = pp.validate_model_response(
                raw_response,
                issue_provenance="critic-added",
                schema_path=output_schema_path,
                # Issue #643: same "only when a caller asked" wiring as
                # run_primary_pass.
                schema_error_sink=(
                    None if attempt_diagnostic_write is None else schema_errors.append
                ),
                schema_location_sink=schema_locations.append,
                # Owner decision 2026-12-02 (issue #24): an unknown topic id
                # is a schema-class rejection on this same retry path.
                known_topic_ids=known_topic_ids,
            )
            if is_valid:
                # Issue #137: two cross-response checks the JSON Schema cannot
                # make. Each failure is treated exactly like a validator
                # rejection -- same `last_error` -> `correction` -> retry path
                # below -- so the critic gets one informed retry and the
                # terminal classification is unchanged.
                post_validation_rejection = critic_delta_rejection(
                    primary_output,
                    parsed_or_error,
                    pp.load_output_schema(output_schema_path),
                    location_sink=schema_locations.append,
                    hard_ledger_rule_ids=ledger_rule_ids,
                )
                if post_validation_rejection is None:
                    post_validation_rejection = pp._reject_block_transcript(
                        parsed_or_error, block_map
                    )
                if post_validation_rejection is not None:
                    is_valid = False
                    parsed_or_error = post_validation_rejection
            if is_valid:
                # Issue #293 scope item 6: same post-validation
                # replacement-text enforcement as the primary pass, reusing
                # the SAME bounded-retry budget -- retry once, then demote
                # the violating issue(s) to flag-only on the final attempt.
                rt_failures = (
                    []
                    if pass_time_replacement_text_enforcement_off
                    else _rte.check_issues_replacement_text(
                        _rte.collect_checkable_issues(parsed_or_error), pen_rules_bundle
                    )
                )
                if rt_failures and attempt < attempts_allowed:
                    replacement_text_failures = [result.failure for _issue, result in rt_failures]
                    last_error = f"replacement_text_violation: {replacement_text_failures}"
                    correction = last_error
                    outcome = "retry"
                    continue
                if rt_failures:
                    replacement_text_failures = [result.failure for _issue, result in rt_failures]
                    for issue, _result in rt_failures:
                        _rte.demote_issue_to_flag_only(issue)
                outcome = "success"
                return {
                    "status": "OK",
                    "response": parsed_or_error,
                    "attempts": attempt,
                    # Issue #40: which dossiers this pass actually sent.
                    "dossiers": dossier_report,
                    # Issue #514, same seam as the primary pass: what the
                    # provider served on the attempt that produced THIS
                    # result. Absent, never a null placeholder, when the
                    # client cannot report it.
                    **(
                        {"served_model_id": served}
                        if (served := getattr(model_client, "last_served_model", None))
                        else {}
                    ),
                    # Issue #562: plumbed-only, same as run_primary_pass.
                    **(
                        {"model_capabilities": model_capabilities}
                        if model_capabilities is not None
                        else {}
                    ),
                    # Issue #567: same as run_primary_pass -- always a real
                    # bool, never absent.
                    "schema_enforcement_requested": output_schema is not None,
                }
            last_error = parsed_or_error
            correction = parsed_or_error
            outcome = "retry" if attempt < attempts_allowed else "failure"
        except _model_client.ModelOutputTruncatedError as truncation_error:
            attempt_failure = truncation_error
            # Same contract as run_primary_pass's handler: widen the budget
            # and retry, re-raise on the last attempt so the review still
            # fails as `model_output_truncated` rather than as a generic
            # schema failure. No `correction` -- the critic did not get its
            # answer wrong, it ran out of room, and inviting it to shorten
            # its objections is the one thing this retry must not buy.
            # Issue #658: truncation spends its OWN allowance first, granted
            # as an extra attempt -- see run_primary_pass's identical branch.
            widened = pp.widen_output_budget(attempt_max_output_tokens, output_budget_ceiling)
            room_left = widened > attempt_max_output_tokens
            if truncation_retries_left > 0 and room_left:
                truncation_retries_left -= 1
                attempts_allowed += 1
            elif attempt >= attempts_allowed or not room_left:
                outcome = "failure"
                # Issue #573 fix round 1: set even on this raising branch --
                # see run_primary_pass's identical comment for why (the
                # `finally` below still runs on the way out, and without
                # this the ledgered error_token would misattribute an
                # EARLIER attempt's error to this one).
                last_error = "model_output_truncated: the response did not fit the output budget"
                raise
            outcome = "retry"
            last_error = "model_output_truncated: the response did not fit the output budget"
            # QA W8 item 7: an earlier attempt's correction is not re-sent
            # on a truncation retry -- see run_primary_pass.
            correction = None
            attempt_max_output_tokens = widened
            continue
        except BaseException as failure:
            # QA W8 item 1: remembered for the ledger, re-raised untouched.
            attempt_failure = failure
            raise
        finally:
            # Issue #414: same "only trust last_usage after a genuine
            # invoke() return" reasoning as run_primary_pass -- see that
            # function's identical comment.
            # QA W8 item 1: a raised-but-billed attempt ledgers the usage
            # the exception carries -- see run_primary_pass.
            actual_usage = (
                getattr(model_client, "last_usage", None)
                if raw_response is not None
                else _model_client.reported_usage_from_failure(attempt_failure)
            )
            # LEDGER every attempt -- success, retry, or terminal failure
            # alike -- via this finally path, identically to the primary
            # pass (ARCHITECTURE.md step 16 / issue #82 AC "Failure
            # semantics per #16 -- no silent single-pass results").
            ledger_write(
                _model_client.ModelInvocationRecord(
                    review_id=review_id,
                    pass_name="critic",  # noqa: S106
                    model_id=model_id,
                    attempt_number=attempt,
                    outcome=outcome,
                    # Issue #144: system, user (with any retry correction)
                    # and the schemas, at the calibrated input ratio.
                    input_tokens_est=pp.request_input_tokens_est(
                        system_prompt_text,
                        attempt_user_prompt,
                        tool_spec=tool_spec,
                        output_schema=output_schema,
                    ),
                    output_tokens_est=pp.estimate_tokens(raw_response or ""),
                    projected_playbook_hash=projected_hash,
                    replacement_text_failures=replacement_text_failures,
                    # Issue #514, same seam as the primary pass. The critic
                    # matters as much or more here: it is the pass most
                    # likely to be pointed at a cheap model, so "did the
                    # model I picked actually run it" is exactly the question
                    # a reader of this ledger will have.
                    served_model_id=getattr(model_client, "last_served_model", None) or "",
                    generation_id=getattr(model_client, "last_generation_id", None) or "",
                    # Issue #414: real usage/timing, same rationale as the
                    # primary pass -- None (not 0) when unmeasured.
                    actual_input_tokens=(actual_usage or {}).get("input_tokens"),
                    actual_output_tokens=(actual_usage or {}).get("output_tokens"),
                    duration_ms=(
                        attempt_duration_ms
                        if attempt_duration_ms is not None
                        else int((time.monotonic() - attempt_started_monotonic) * 1000)
                    ),
                    # Issue #568: same seam as the primary pass -- prompt-cache
                    # usage the provider reported for THIS attempt, if any.
                    # Since issue #148 the critic sends the primary's own
                    # cached document block too, so on the primary's model
                    # this is where the within-review saving shows up: the
                    # playbook AND the document read from cache.
                    cache_read_input_tokens=(actual_usage or {}).get("cache_read_input_tokens"),
                    cache_creation_input_tokens=(actual_usage or {}).get(
                        "cache_creation_input_tokens"
                    ),
                    # Issue #661: same seam as the primary pass -- the
                    # reasoning tokens the provider reported for THIS
                    # attempt, None (not 0) when it reported none.
                    reasoning_tokens=(actual_usage or {}).get("reasoning_tokens"),
                    # Issue #567: same seam as the primary pass.
                    schema_enforcement_requested=output_schema is not None,
                    # Issue #573 fix round 1 (Slice A): same "only THIS
                    # attempt's own error, never a stale earlier one" guard
                    # as run_primary_pass.
                    error_token=("" if outcome == "success" else pp._error_token(last_error)),
                    # Issue #157: same seam as run_primary_pass.
                    retry_reason=pp.attempt_retry_reason(outcome, last_error),
                    schema_error_location=pp.ledgered_schema_error_location(
                        outcome, last_error, schema_locations
                    ),
                )
            )
            # Issue #643: same DEBUG-ONLY companion to the ledger write as
            # run_primary_pass, with this pass's own `pass_name` -- see that
            # function's identical comment.
            if attempt_diagnostic_write is not None and outcome != "success":
                diagnostic: dict[str, Any] = {
                    "review_id": review_id,
                    "pass_name": "critic",
                    "attempt_number": attempt,
                    "outcome": outcome,
                    "error_token": pp._error_token(last_error),
                    "error_message": last_error if isinstance(last_error, str) else "",
                }
                if schema_errors:
                    diagnostic["schema_error"] = schema_errors[0]
                attempt_diagnostic_write(diagnostic)

    # Retry budget exhausted, still schema-invalid: terminal, distinct from
    # a pipeline ERROR (ARCHITECTURE.md step 17) and, critically, never a
    # silent single-pass DONE (ARCHITECTURE.md -> Two-pass review).
    return {
        "status": "ERROR",
        # Issue #670: the pass names its own diagnosis here rather than
        # returning a reason-less terminal and relying on the composition to
        # classify it downstream. `reconciliation.run_two_pass_review`
        # forwards this key and `review_spine.critic_failure_reason` keeps
        # what it finds, so the token an operator reads is unchanged.
        "reason": retry_exhausted_reason(last_error),
        "attempts": attempts_allowed,
        "last_error": last_error,
        "dossiers": dossier_report,
    }
