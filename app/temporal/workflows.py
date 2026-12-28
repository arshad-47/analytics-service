import asyncio
from datetime import timedelta
from typing import Dict, Any, List, Optional
from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from temporalio.common import RetryPolicy
    from app.temporal.activities import (
        update_status_activity,
        fetch_pending_submissions_activity,
        trigger_bulk_retry_activity,
    )
    from app.temporal.deface_blur_activity import deface_blur_activity
    from app.temporal.pii_and_abusive_activity import pii_and_abusive_language_detection_activity
    from app.temporal.environment_activity import environment_detection_activity
    from app.temporal.thematic_activity import thematic_classification_activity
    from app.temporal.story_rating_activity import story_rating_activity
    from app.temporal.statement_category_activity import statement_category_activity
    from app.temporal.migration_activity import run_migration_activity
    from app.temporal.feedback_extraction_activity import (
        feedback_metadata_extraction_activity,
        feedback_metadata_reextraction_activity,
        feedback_termination_backfill_activity,
    )
    from app.services.feedback_extraction_constants import extraction_activity_timeout_seconds
    from app.services.feedback_config_validation import FEEDBACK_PROCESS_STEP_NAMES
    from app.config import settings

def _failure_stages(error: BaseException) -> Optional[list]:
    """The stage list the extraction activity attached to its failure (ApplicationError details `{"stages": [...]}`,
    reached through the ActivityError's cause), or None when the failure carries none."""
    details = getattr(getattr(error, "cause", None), "details", None)
    if isinstance(details, (list, tuple)) and len(details) > 0 and isinstance(details[0], dict):
        stages = details[0].get("stages")
        if isinstance(stages, list):
            return stages
    return None


@workflow.defn
class ConfigDrivenProcessingWorkflow:
    @workflow.run
    async def run(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        submission_id = payload["submission_id"]
        tenant_code = payload["tenant_code"]
        process_steps = payload.get("process_steps", [])
        existing_steps: List[dict] = payload.get("existing_steps", [])

        # Set up a generic, resilient retry policy for LLM/CV activities
        retry_policy = RetryPolicy(
            maximum_attempts=3,
            initial_interval=timedelta(seconds=2),
            backoff_coefficient=2.0
        )

        # 1. Update status to 'processing'
        await workflow.execute_activity(
            update_status_activity,
            {"submission_id": submission_id, "tenant_code": tenant_code, "status": "processing"},
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=retry_policy
        )

        # Build lookup of existing steps from previous runs
        prior_steps = {s.get("name"): s for s in existing_steps if isinstance(s, dict)}

        completed_steps = []
        steps_execution = []
        for idx, step in enumerate(process_steps):
            step_name = step.get("name")
            prior = prior_steps.get(step_name)

            # If step already succeeded and not forced to rerun, preserve and skip it
            if prior and prior.get("status") == "success":
                steps_execution.append(prior)
                completed_steps.append(step_name)
            else:
                steps_execution.append({
                    "name": step_name,
                    "status": "pending",
                    "error": None,
                    "completed_timestamp": None
                })

        try:
            for idx, step in enumerate(process_steps):
                step_name = step.get("name")

                # If this step already succeeded, skip executing it
                if steps_execution[idx].get("status") == "success":
                    workflow.logger.info(f"Skipping already successful step: '{step_name}' for submission_id: {submission_id}")
                    continue
                target_columns = step.get("columns", [])
                # Optional per-step LLM overrides; activities fall back to global .env settings if omitted
                llm_overrides = {
                    "llm_model": step.get("llm_model"),
                    "max_tokens": step.get("max_tokens"),
                    "llm_timeout_seconds": step.get("llm_timeout_seconds"),
                }

                workflow.logger.info(f"Starting workflow step {idx + 1}/{len(process_steps)}: '{step_name}' for submission_id: {submission_id}")

                if step_name == "pii_and_abusive_language_detection":
                    res = await workflow.execute_activity(
                        pii_and_abusive_language_detection_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            "target_columns": target_columns,
                            "analysis_type": step_name,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append(step_name)
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")


                elif step_name == "thematic_classification":
                    res = await workflow.execute_activity(
                        thematic_classification_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            "target_columns": target_columns,
                            "analysis_type": step_name,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append("thematic_classification")
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                elif step_name == "environment_detection":
                    res = await workflow.execute_activity(
                        environment_detection_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            "analysis_type": step_name,
                            "target_columns": target_columns,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append("environment_detection")
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                elif step_name in ("image_blur", "image_blurring"):
                    res = await workflow.execute_activity(
                        deface_blur_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code
                        },
                        start_to_close_timeout=timedelta(minutes=15),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append("image_blur")
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                elif step_name == "story_rating":
                    res = await workflow.execute_activity(
                        story_rating_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(minutes=10),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append("story_rating")
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                elif step_name == "statement_category":
                    res = await workflow.execute_activity(
                        statement_category_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            "analysis_type": step_name,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(minutes=10),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    completed_steps.append("statement_category")
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                elif step_name in FEEDBACK_PROCESS_STEP_NAMES:      # the registry the config validator uses (today: the extraction step)
                    # The activity budget follows the effective LLM timeout (the step's llm_timeout_seconds, else the
                    # global one) plus a margin, bounded (workflow code cannot read the extraction config); the activity
                    # clamps a longer `llm.timeout_seconds` of that config to the budget and logs a warning. A step
                    # that needs a longer call sets llm_timeout_seconds.
                    step_llm_timeout = llm_overrides["llm_timeout_seconds"]
                    effective_llm_timeout = step_llm_timeout if step_llm_timeout is not None else settings.LLM_TIMEOUT_SECONDS
                    res = await workflow.execute_activity(
                        feedback_metadata_extraction_activity,
                        {
                            "submission_id": submission_id,
                            "tenant_code": tenant_code,
                            "analysis_type": step_name,
                            **llm_overrides,
                        },
                        start_to_close_timeout=timedelta(
                            seconds=extraction_activity_timeout_seconds(effective_llm_timeout)),
                        retry_policy=retry_policy
                    )
                    status_val = res.get("status", "success") if isinstance(res, dict) else "success"
                    steps_execution[idx]["status"] = status_val
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    stages = res.get("stages") if isinstance(res, dict) else None
                    if isinstance(stages, list):
                        # what each LLM stage of the one activity did (termination_detection, pii_masking, metadata_extraction)
                        steps_execution[idx]["stages"] = stages
                    completed_steps.append(step_name)
                    workflow.logger.info(f"Completed workflow step: '{step_name}' with status: {status_val}")

                else:
                    unsupported_err = f"Unsupported step name: {step_name}"
                    steps_execution[idx]["status"] = "failed"
                    steps_execution[idx]["error"] = unsupported_err
                    steps_execution[idx]["completed_timestamp"] = workflow.now().isoformat()
                    raise ValueError(unsupported_err)

            final_status = "terminated" if any(s.get("status") == "terminated" for s in steps_execution) else "success"
            # Update final status with execution details
            await workflow.execute_activity(
                update_status_activity,
                {
                    "submission_id": submission_id,
                    "tenant_code": tenant_code,
                    "status": final_status,
                    "process_status": {
                        "status": final_status,
                        "steps": steps_execution,
                        "timestamp": workflow.now().isoformat()
                    }
                },
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=retry_policy
            )

        except Exception as e:
            workflow.logger.error(f"Ingestion processing failed for {submission_id}: {e}")
            
            # Locate which step failed and mark it, plus mark remaining as skipped
            if not any(s["status"] == "failed" for s in steps_execution):
                for s in steps_execution:
                    if s["status"] == "pending":
                        s["status"] = "failed"
                        s["error"] = str(e)
                        s["completed_timestamp"] = workflow.now().isoformat()
                        failed_stages = _failure_stages(e)
                        if failed_stages is not None and s["name"] in FEEDBACK_PROCESS_STEP_NAMES:
                            # the stages the extraction activity reached before it failed (it attaches them to its error)
                            s["stages"] = failed_stages
                        break

            # Mark remaining pending steps as skipped
            for s in steps_execution:
                if s["status"] == "pending":
                    s["status"] = "skipped"

            # Find the name of the first failed step for diagnostic tracking
            failed_step_name = next((s["name"] for s in steps_execution if s.get("status") == "failed"), None)

            # Carry forward the retry_attempt counter from process_status (already claimed upon dispatch)
            prior_process_status = payload.get("process_status") or {}
            retry_attempt = prior_process_status.get("retry_attempt") or 1

            # Update status to 'failed' with error details
            await workflow.execute_activity(
                update_status_activity,
                {
                    "submission_id": submission_id,
                    "tenant_code": tenant_code,
                    "status": "failed",
                    "process_status": {
                        "status": "failed",
                        "error_message": str(e),
                        "steps": steps_execution,
                        "timestamp": workflow.now().isoformat(),
                        "failed_at_step": failed_step_name,
                        "retry_attempt": retry_attempt,
                    }
                },
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=retry_policy
            )
            raise

        return {
            "submission_id": submission_id,
            "status": final_status,
            "steps": steps_execution
        }


# Once a single workflow run has processed this many submissions, it calls
# continue_as_new to reset its execution history rather than keep growing it.
# Each processed submission contributes ~3 history events to this parent workflow
# (child-workflow initiated/started/completed), so 2000 submissions is ~6000
# events — a safe margin under Temporal's default history-size warning threshold
# (~10,240 events), regardless of how large the pending queue actually is.
MAX_SUBMISSIONS_PER_RUN = 2000


@workflow.defn
class BatchProcessingWorkflow:
    @workflow.run
    async def run(self, batch_size: int, carry_over: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Runs batch execution for all pending submissions, fetching and fanning out
        child workflows in bounded chunks (batch_size) rather than loading the entire
        pending queue into memory and launching all child workflows at once — at a few
        thousand pending submissions, doing it unbounded risks OOM on the worker and
        overwhelming the Temporal cluster with concurrent starts.

        batch_size is passed in by the caller (rather than read from settings here)
        so that replaying this workflow's history stays deterministic even if worker
        configuration changes between the original run and a replay.

        carry_over holds the running totals (total_processed/total_success/
        total_failed/chunk_index) from a previous generation of this same logical
        batch run, handed off via continue_as_new — absent on the very first
        generation (the daily schedule starts this workflow with no carry_over).
        """
        carry_over = carry_over or {}
        total_processed = carry_over.get("total_processed", 0)
        total_success = carry_over.get("total_success", 0)
        total_failed = carry_over.get("total_failed", 0)
        chunk_index = carry_over.get("chunk_index", 0)

        # Tracks submissions processed by THIS generation only (unlike total_processed,
        # which carries across continue_as_new calls) — this is what continue_as_new
        # is triggered from, so the threshold is checked against fresh history each time.
        processed_this_generation = 0

        while True:
            pending_list: List[Dict[str, Any]] = await workflow.execute_activity(
                fetch_pending_submissions_activity,
                {"limit": batch_size},
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=2)
            )

            if not pending_list:
                break

            chunk_index += 1

            # Fan-out child workflows for this chunk only, then wait for all of them
            # before fetching the next chunk (so we never hold more than batch_size
            # rows or concurrent child workflows at a time).
            child_tasks = [
                workflow.execute_child_workflow(
                    ConfigDrivenProcessingWorkflow.run,
                    pending,
                    id=f"batch-child-{pending['submission_id']}-{pending['tenant_code']}"
                )
                for pending in pending_list
            ]
            results = await asyncio.gather(*child_tasks, return_exceptions=True)

            success_count = sum(1 for r in results if not isinstance(r, Exception))
            failed_count = len(results) - success_count

            total_processed += len(pending_list)
            total_success += success_count
            total_failed += failed_count
            processed_this_generation += len(pending_list)

            workflow.logger.info(
                f"BatchProcessingWorkflow chunk {chunk_index}: {len(pending_list)} submissions "
                f"({success_count} succeeded, {failed_count} failed); running total {total_processed}."
            )

            # A short chunk means the pending queue is drained
            if len(pending_list) < batch_size:
                break

            if processed_this_generation >= MAX_SUBMISSIONS_PER_RUN:
                workflow.logger.info(
                    f"BatchProcessingWorkflow processed {processed_this_generation} submissions in "
                    f"this generation (running total {total_processed}) — continuing as new to keep "
                    f"workflow history bounded. Remaining pending submissions continue in the next generation."
                )
                workflow.continue_as_new(args=[batch_size, {
                    "total_processed": total_processed,
                    "total_success": total_success,
                    "total_failed": total_failed,
                    "chunk_index": chunk_index,
                }])

        if total_processed == 0:
            return {"processed_count": 0, "message": "No pending submissions found."}

        return {
            "processed_count": total_processed,
            "success_count": total_success,
            "failed_count": total_failed,
            "chunks": chunk_index,
        }





@workflow.defn
class MigrationWorkflow:
    @workflow.run
    async def run(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Scheduled workflow that executes the ShikshaLokam -> Analytics delta migration.
        """
        params = params or {}
        return await workflow.execute_activity(
            run_migration_activity,
            params,
            start_to_close_timeout=timedelta(minutes=30),
            retry_policy=RetryPolicy(
                maximum_attempts=2,
                initial_interval=timedelta(seconds=30),
            ),
        )


@workflow.defn
class TriggerBulkRetryWorkflow:
    @workflow.run
    async def run(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Lightweight scheduled workflow that runs the bulk retry sweep
        via trigger_bulk_retry_activity.
        """
        params = params or {}
        return await workflow.execute_activity(
            trigger_bulk_retry_activity,
            {"tenant_code": params.get("tenant_code")},
            start_to_close_timeout=timedelta(hours=2),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


@workflow.defn
class FeedbackMetadataReextractionWorkflow:
    """
    One stored feedback session's metadata extraction run AGAIN (migrate-scripts/reprocess_feedback_extraction.py
    starts one per session, workflow id feedback-metadata-reextract-<tenant>-<submission_id>, so every session of a
    reprocess can be found in the Temporal UI). It runs feedback_metadata_reextraction_activity only: no PII /
    abusive-language masking call and no change to the submission's status or process_status.
    """
    @workflow.run
    async def run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        llm_timeout = params.get("llm_timeout_seconds")
        effective_llm_timeout = llm_timeout if llm_timeout is not None else settings.LLM_TIMEOUT_SECONDS
        return await workflow.execute_activity(
            feedback_metadata_reextraction_activity,
            params,
            start_to_close_timeout=timedelta(seconds=extraction_activity_timeout_seconds(effective_llm_timeout)),
            retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2), backoff_coefficient=2.0),
        )


@workflow.defn
class FeedbackTerminationBackfillWorkflow:
    """
    One stored feedback session's termination detection run ONLY (migrate-scripts/backfill_termination_detection.py
    starts one per session, workflow id feedback-termination-backfill-<tenant>-<submission_id>, so every session
    can be tracked in the Temporal UI). No pii_masking and no metadata_extraction.
    """
    @workflow.run
    async def run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        llm_timeout = params.get("llm_timeout_seconds")
        effective_llm_timeout = llm_timeout if llm_timeout is not None else settings.LLM_TIMEOUT_SECONDS
        return await workflow.execute_activity(
            feedback_termination_backfill_activity,
            params,
            start_to_close_timeout=timedelta(seconds=extraction_activity_timeout_seconds(effective_llm_timeout)),
            retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=2), backoff_coefficient=2.0),
        )
