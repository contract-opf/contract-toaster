export type Status =
  | "EMPTY"
  | "LOADED"
  | "SUBMITTING"
  | "PENDING"
  | "RUNNING"
  | "DONE"
  | "ERROR"
  | "MANUAL_REVIEW_REQUIRED"
  | "ERROR_MANUAL_REVIEW_REQUIRED"
  | "CANCELLED";
export type Stage =
  | "primary_pass"
  | "critic_pass"
  | "reconciliation"
  | "redline";
export type Intensity = "light" | "medium" | "dark";
export type NotesMode = "none" | "external" | "internal" | "both";
export type Disposition = "ACCEPTED" | "EDITED" | "REJECTED";
export interface Playbook {
  playbook_id: string;
  display_name: string;
  status: string;
}
export interface Preferences {
  playbookId: string;
  intensity: Intensity;
  notesMode: NotesMode;
  instructions: string;
  dispositionNote: string;
}
export interface Message {
  id: string;
  /** Explicit success confirmations may stay local; unknown/error messages are never silently discarded. */
  tone?: "info" | "success" | "error";
  scope:
    | "submit"
    | "catalog"
    | "preference"
    | "download"
    | "disposition"
    | "poll"
    | "cancel"
    | "cover"
    | "receipt"
    | "support";
  title: string;
  detail?: string;
  action?: Action["type"];
  actionLabel?: string;
}
export interface Preflight {
  state: "checking" | "ready" | "unavailable";
  wordCount?: number;
  pageEstimate?: number;
  paragraphCount?: number;
  summary?: string;
  /** The document's own title, as extracted — deterministic, not a guess. */
  title?: string;
  match?: "likely" | "unclear" | "unlikely";
  classification?: "ok" | "unavailable";
  recommendedPlaybookId?: string;
  recommendedPlaybookName?: string;
  injectionCount?: number;
  injectionRuleIds?: string[];
  /**
   * Issue #55. Present ONLY when the app has something to say: the backend
   * looked for our configured legal entities and found none. Absent both
   * when they were found and when there was nothing to look for, so the
   * panel's render check is a plain presence test.
   */
  partyUnrecognised?: boolean;
  /**
   * "This reads like a Master Services Agreement on your own paper." —
   * composed by the panel (issue #733), because the article, the
   * unclassified-type special case and the neutral paper-side phrasing are
   * product wording with their own reasons, not something to re-derive here.
   */
  readsLike?: string;
  /** The mismatch sentence, naming the type AND the selected playbook. */
  mismatchNote?: string;
  /**
   * "Marcus Hall LLC (the Educational Institution). This is a guess. ..." —
   * who the review is against and in what role, composed by the panel
   * (issues #48 / #176). Present whenever the classification was ok: when no
   * party was identified it says so rather than staying silent.
   */
  reviewingAs?: string;
  /** True when the reading is a guess or nothing was identified. */
  reviewingAsIsGuess?: boolean;
}
export interface Cost {
  kind: "unavailable" | "estimated" | "held" | "settled";
  cents?: number;
  holdCents?: number;
  basis?: "typical" | "document-model";
  /**
   * The low and high end of an `estimated` figure's range, in cents. Present
   * only when the app handed over a range that brackets the estimate; absent
   * for the document-blind typical figure and for every other kind.
   */
  lowCents?: number;
  highCents?: number;
  /**
   * On a `settled` cost: the estimate the review was quoted at (when one was
   * recorded) so the receipt can show estimated against final, and whether the
   * review FAILED — a failed attempt still spends, and its final cost says so.
   */
  estimatedCents?: number;
  failed?: boolean;
  coverCents?: number;
  settlementComplete?: boolean;
  adminDaily?: {
    settledCents: number;
    reservedCents: number;
    capCents: number;
    utcDate: string;
  };
}
export interface Result {
  outcome: string;
  decision?: string;
  copy?: string;
  confidenceBand?: string;
  issueCount?: number;
  /**
   * Issue #196: the precedent behind each finding that carries a verdict, as
   * plain lines (`Precedent: alias@version §path`, or an honest "could not be
   * verified"). Escaped text only; absent on a non-OPF review.
   */
  precedent?: { position: number; text: string; resolved: boolean }[];
  criticContested?: number;
  criticAdded?: number;
  /**
   * Issue #167: the `critic_delta.overrides` counts, each present only when
   * non-zero -- an override (a replaced edit or a change the critic stated),
   * an issue the critic dropped, a hard rejection the critic dropped and
   * guard 1 put back. `criticAdded` is shared; `criticContested` is the
   * deprecated-array fallback only.
   */
  criticOverrides?: number;
  criticDropped?: number;
  criticRetained?: number;
  criticDetails?: string[];
  /**
   * The quiet meta line (issue #492 redesign item 3, wired through in #733):
   * filename · contract type · finished-at, whichever this review has. Each
   * part keeps the id the existing assertions read it by, and the panel
   * composes them — "never invent precision" is its rule, not the console's.
   */
  meta?: { id: string; text: string }[];
  metadata?: { label: string; value: string }[];
  appliedGuidance?: string;
  failureCause?: string;
  failureFix?: string;
  reason?: string;
  /**
   * `normalization_notes` (issue #530): the per-paragraph disclosure saying
   * WHICH tracked change could not be read and why. Wired through in #733 —
   * without it a refusal fell back to the generic reason copy, which is the
   * exact regression #530 fixed.
   */
  normalizationNotes?: string;
  failingStage?: string;
}
export interface ReviewModel {
  status: Status;
  fileSelected: boolean;
  // eslint-disable-next-line @typescript-eslint/no-redundant-type-constituents
  stage?: Stage | string | null;
  reviewId?: string;
  filename?: string;
  fileBytes?: number;
  hasInput?: boolean;
  hasOutput?: boolean;
  preferences: Preferences;
  /** Provenance supplied by the adapter; automatic choices never override a user selection. */
  playbookSelection?: "automatic" | "user";
  playbooks: Playbook[];
  internalNotesAvailable: boolean;
  browningReadback: string;
  /**
   * The readback, in its two parts (issue #733): the note the app writes about
   * the current intensity, and the EXACT sentence that will be injected. They
   * are separate because the promise is "what you see is what is sent" — the
   * sentence is quoted verbatim and compared character-for-character against
   * the submitted `toaster_guidance`, so it has to be readable on its own
   * rather than embedded in a composed line. `browningReadback` stays as the
   * one-line form for the title and the screen-reader readback.
   */
  browningNote: string;
  browningSentence?: string;
  notesDisclosure?: string;
  /** Follow-up to PR #225: fixed copy, a count only, when proposed edits
   *  could not be applied (`refusedEditsNote`). Absent otherwise. */
  refusedEditsNote?: string;
  /**
   * How free-text instructions relate to the playbook (issue #733). Supplied
   * by the adapter for the same reason `browningReadback` is: the wording is
   * the app's promise about what the model is INSTRUCTED to do, not a caption
   * the console gets to phrase — ARCHITECTURE.md's guidance-precedence model
   * enforces it by instruction, never mechanically, so a paraphrase that
   * dropped "which nothing can override" would overstate the guarantee.
   */
  guidancePrecedence: string;
  /**
   * The completion-handoff live-region text (issues #448/#492, wired through
   * in #733). The panel composes it and the console prints it verbatim: it is
   * the ONLY channel that tells someone who cannot see the screen whether the
   * redline was saved, why it was not, or that the critic flagged the review,
   * and a console-authored "Your review is ready." replaced all of that with
   * the one fact they could already infer.
   */
  readyAnnouncement?: string;
  /**
   * The measured time-remaining line for a review in flight (issue #71):
   * "About 4 minutes", or "Taking longer than usual" once it has outrun the
   * sample's p90. Absent means "say nothing" — no sample, or nothing running.
   * Printed verbatim: the console holds no clock and no estimate of its own.
   */
  timeRemaining?: string;
  /**
   * The same fact as a sentence for the polite region (issue #71). The host
   * changes it exactly twice per review, so it is announced twice rather
   * than once per tick. The completion handoff outranks it.
   */
  timeAnnouncement?: string;
  preflight?: Preflight;
  cost: Cost;
  result?: Result;
  receiptLines?: readonly string[];
  cover?: {
    state: "idle" | "loading" | "ready" | "error";
    draft?: string;
    cached?: boolean;
    error?: string;
    retryable?: boolean;
    /**
     * The last NON-cached generation's cost (issue #499 fix round 1, wired
     * through in #733). Not `cost.coverCents`, which is zero while a cached
     * draft is on screen: a "Regenerate" key beside a figure of $0.00 invites
     * a billed press under a false price.
     */
    lastCostCents?: number;
  };
  disposition?: { saving: boolean; recorded?: Disposition };
  downloading?: boolean;
  downloadStarted?: boolean;
  cancelRequested?: boolean;
  muted: boolean;
  notification: "unsupported" | "off" | "granted" | "denied";
  messages?: Message[];
  history?: {
    reviewId: string;
    filename: string;
    outcome: string;
    hasInput: boolean;
  }[];
  runAgainAvailable?: boolean;
  /**
   * The reviewer pressed "Run again": the controls below were restored from a
   * stored review and NO document came with them (issue #70, owner ruling
   * 2026-09-13 — settings only, the file is always chosen again). True only
   * while the picker is still empty, so the sentence it prints disappears the
   * moment it stops being the answer to "why is nothing loaded?".
   */
  prefilledFromReview?: boolean;
  odometer?: number;
  resumed?: boolean;
  motionEvent?: { id: string; type: MotionEvent };
}
export type Action =
  | {
      type:
        | "submit"
        | "cancel"
        | "retry"
        | "download"
        | "download-input"
        | "copy-id"
        | "receipt-copy"
        | "receipt-save"
        | "butter"
        | "cover-copy"
        | "cover-regenerate"
        | "cover-retry"
        | "preference-retry"
        /**
         * The two channel retries added by #726, so every entry in the one
         * status window carries its own key: re-poll the review now, and
         * re-fetch the contract-type catalog. Both hand off to the app's
         * existing loaders — the console starts no request of its own.
         */
        | "poll-retry"
        | "catalog-retry"
        | "sound-toggle"
        | "notification-toggle"
        | "history"
        | "run-again"
        | "switch-recommended";
      reviewId?: string;
    }
  | { type: "disposition"; outcome: Disposition; note: string };
export type MotionEvent =
  | "file-loaded"
  | "file-removed"
  | "submit-accepted"
  | "stage"
  | "done"
  | "error"
  | "manual"
  | "cancelled"
  | "cover-ready"
  | "receipt-open"
  | "receipt-copy"
  | "receipt-save"
  | "disposition-saved"
  | "reservation-confirmed"
  | "settled"
  | "odometer"
  | "key"
  | "pad-focus"
  | "guidance-readback"
  | "refusal";
export interface OrbitDinerProps {
  model: ReviewModel;
  /**
   * Serve the material plates from this folder (`<assetBase>/toaster.webp`).
   * Omit it — as this app does — and the bundled, fingerprinted plates are
   * used instead; see plates.ts.
   */
  assetBase?: string;
  onFile: (file: File | null) => void;
  onPreferences: (patch: Partial<Preferences>) => void;
  onAction: (action: Action) => void;
  onSound?: (event: MotionEvent) => void;
  plain?: boolean;
  onPlainChange?: (plain: boolean) => void;
  /**
   * Set false when the host app owns keyboard shortcuts. Modal Escape remains
   * local. Defaults to FALSE in this copy (issue #720, owner decision H6):
   * `ReviewSubmission` owns the vocabulary, so a forgotten prop must be inert
   * rather than a second dispatcher. The supplier's copy under
   * `vendor/orbit-diner/` still defaults to true.
   */
  keyboardShortcuts?: boolean;
}
