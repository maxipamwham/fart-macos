# Processing and queue controls

Active shows running jobs first, then waiting jobs in submission order unless you promote a file with **Move to top**. Select a filename for its archive item or the batch link for per-file details. Batch progress counts successful files against the files actually queued. Skipped items appear separately on the batch page. Completed also includes individual processing stages.

The active queue and running batch pages refresh every five seconds while visible. Refresh waits while you select text or focus a control in the panel. Use Refresh status for a manual update. Elapsed time is measured from job start. Short inputs go directly to an archive card. Longer inputs are summarized in sections, then combined in groups when needed. Use custom extraction for deeper questions. Saved transcripts and frame descriptions remain available. Frame, section and group counters describe the current stage only.

Pause after current job lets the running item finish. Cancel pause request keeps processing going. Resume processing releases the waiting queue. Pausing while idle also holds newly submitted jobs. Pausing does not unload a model. Before a planned restart, pause and wait for the current file to finish.

## Restart recovery

On normal startup with the same active database, waiting batches and individual jobs return paused in their original order. Open **Processing** to review them and select **Resume processing**. No special launch setting is needed. An empty queue starts enabled.

If the server stopped during a job, that job is marked **Interrupted** and is never replayed automatically. Check its saved results and use **Review retry** if needed. A retry creates a separate run. Completed and cancelled jobs stay in history. Waiting files from the interrupted batch can still resume.

## Batch outcomes

**View batches** lists the results and counts for each batch. Older batches are available in groups of 50. **Nothing to process** means all selected files were skipped. **Completed with skipped items** means every queued file succeeded and some selections were skipped. Errors, interruptions and partial or full cancellations appear separately. Select a batch for per-file reasons and retry options.

## Cancellation

Use **Cancel this waiting job** for one file, **Cancel waiting jobs in this batch** for the rest of one batch, or **Cancel all waiting jobs** for the entire database. Review the filenames and confirm. If the selected waiting jobs change, review the list again. Running work, existing results and originals are preserved. Cancelling while paused leaves processing paused.

Needs attention includes failed, interrupted, held and cancelled runs. Check the error and the source before retrying. Review retry is available when the original settings are recorded for a supported job. It creates a new job against currently available inputs. To change settings, open the archive item. For an individual substage, retry the parent analysis from the item.

## Ordering and batch choices

Use **Move to top** to run one waiting file next, even across batches. The current job finishes first. Other jobs keep their relative order. A paused queue stays paused.

- **Process missing analyses** is the default. Previously saved video stages can be reused.
- **Run fresh analyses** repeats the selected work, including selected video stages. This can be expensive. Existing working cards and earlier results stay available.
- **Custom extraction** applies shared instructions to each selected file. Choose a vision model for images and a text model for other items. Audio and video use already saved sources. Check the batch details for files skipped due to missing inputs.

Use **Save prompt to archive** to name instructions without starting a job. Prompts belong to the active database and are included in its backup. Reuse them in individual or batch extraction forms. Save a different version under a new name. Model choices are separate from saved instructions.

Archive and Recently Added can filter by **Processed** or **Unprocessed**. A saved analysis, including a transcript, frame analysis, custom result or generated document or PDF card, counts as processed. Review status and registration metadata alone do not count. Processed video may still have stages left to run.

For Markdown and plain text, **View text** opens the registered original as read-only text in a separate tab. Markdown formatting remains visible. The viewer checks the file against its registered checksum.
