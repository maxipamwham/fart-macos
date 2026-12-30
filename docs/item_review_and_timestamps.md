# Item review status and analysis time

Each archive item has a user-controlled review status: Preliminary, Needs further review, or Reviewed. Saving a status also synchronizes existing original and OCR card flags so media processing can protect reviewed cards. An item does not need a card to have a status. Automated processing does not change the item status. Machine-generated content still needs human correction.

The index card displays the stored card generation time and model when a card is present. Image analysis and video/audio outputs display their own stored creation times and model names. Times are read-only, stored as UTC, and displayed using the Mac's local time zone. Missing, invalid, or zone-less times are indicated instead of guessed. Clock accuracy depends on the system clock.

## Processing status

Use the separate processing filter in Archive or Recently Added. A transcript, custom extraction, frame analysis or other saved analysis counts as processed. A generated document or PDF card also counts, including a linked OCR card. Preliminary registration metadata alone does not. Review status remains independent. See [saved analyses](saved_analyses.md).

Processed lists show the latest completed results first. A new result on a linked OCR copy counts toward the original PDF. Editing a working card leaves the processing time unchanged. See [Review a filtered list](FART_User_Guide.html#card-review) for navigation and saving.
