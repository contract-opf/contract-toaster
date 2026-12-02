# Review-stage Lambda image (issue #29) -- built from the REPO ROOT context:
#
#   docker build -f infra/lambda/review_stage/Dockerfile .
#
# (CDK does this itself: pipeline-stack.ts DockerImageFunction ->
# DockerImageCode.fromImageAsset(<repo root>, { file: ... }).)
#
# The review chain (scripts/review_spine.py::run_review, driven by
# backend/src/model_client.py::LiveBedrockModelClient) imports across
# backend/src and scripts/ and reads playbooks/ and model-policy/ relative to
# the repo root, so this image mirrors the repo tree under /var/task -- the
# same layout backend/Dockerfile mirrors under /app -- and handler.py sits at
# the top of it. Nothing else ships: no tests, eval or tooling scripts.
#
# The scripts/ list below is the SAME closure backend/Dockerfile carries (the
# backend imports the whole chain, review_spine included).
# tests/test_real_review_lambda.py fails if the two lists ever diverge, and
# tests/test_aws_image_runtime_scripts.py holds backend/Dockerfile's to the
# import graph.
FROM public.ecr.aws/lambda/python:3.12

# The same pinned dependencies the backend runs this chain with in-process
# (python-docx-family / docx-editor, jsonschema, boto3, ...). fastapi/uvicorn
# come along (pipeline_runner imports the backend modules); a single
# requirements file is the one place the pins live.
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend/src backend/src

COPY scripts/bind_bundle.py \
     scripts/block_transcript.py \
     scripts/canonicalize.py \
     scripts/clause_boundaries.py \
     scripts/confusables.py \
     scripts/cover_note_pass.py \
     scripts/critic_dossiers.py \
     scripts/critic_review_pass.py \
     scripts/deal_aliases.py \
     scripts/detector_common.py \
     scripts/document_injection_scan.py \
     scripts/docx_parts.py \
     scripts/entity_normalize.py \
     scripts/extraction_normalization_stage.py \
     scripts/floor_judge.py \
     scripts/footnote_audience.py \
     scripts/hard_ledger.py \
     scripts/leakage_scan.py \
     scripts/model_output_schema.py \
     scripts/normalize_input.py \
     scripts/ooxml_util.py \
     scripts/opf_canonicalize.py \
     scripts/opf_html.py \
     scripts/opf_integrity.py \
     scripts/opf_injection_scan.py \
     scripts/opf_load.py \
     scripts/opf_prompt.py \
     scripts/playbook_registry.py \
     scripts/playbook_validation.py \
     scripts/policy_load.py \
     scripts/precedent_citations.py \
     scripts/preflight_pass.py \
     scripts/primary_review_pass.py \
     scripts/reconciliation.py \
     scripts/redline_block_apply.py \
     scripts/redline_generate.py \
     scripts/redline_projections.py \
     scripts/regex_safety.py \
     scripts/replacement_text_enforcement.py \
     scripts/review_knowledge.py \
     scripts/review_spine.py \
     scripts/seed_active_bundle.py \
     scripts/signature_block.py \
     scripts/text_fold.py \
     scripts/

# Repo-root data the chain reads at runtime (see backend/Dockerfile): the
# playbook registry + checked-in release bundles + output schemas, and the
# pinned Bedrock model matrix.
COPY playbooks playbooks
COPY model-policy model-policy

COPY infra/lambda/review_stage/handler.py handler.py

# `handler.handler` -> /var/task/handler.py::handler (the base image's
# LAMBDA_TASK_ROOT is /var/task, which is the WORKDIR above).
CMD ["handler.handler"]
