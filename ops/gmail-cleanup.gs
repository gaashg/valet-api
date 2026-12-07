// valet — Copyright (C) 2026 Gaash
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as published
// by the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version. See <https://www.gnu.org/licenses/>.
//
// Additional terms under Section 7(b): see the NOTICE file.

/**
 * Deletes sent mail older than 7 days from the system Gmail account (design 6.6,
 * design review DR-3). Notification emails carry spot numbers and first names, and they
 * would otherwise stay in "Sent" for ever.
 *
 * Install it ONLY in the system's Gmail account (GMAIL_ADDRESS), never in a personal
 * one: it gets full access to the mailbox it runs in.
 *
 * Setup, once, signed in as the system account. The Gmail service is turned on in the
 * manifest, so the editor's Services (+) button isn't needed:
 * 1. https://script.google.com -> New project. Paste this file over the sample code.
 * 2. Project settings (the gear) -> tick Show "appsscript.json" manifest file in editor.
 * 3. Back in the editor, open appsscript.json and replace all of it with:
 *      {
 *        "timeZone": "Asia/Jerusalem",
 *        "dependencies": {
 *          "enabledAdvancedServices": [
 *            { "userSymbol": "Gmail", "serviceId": "gmail", "version": "v1" }
 *          ]
 *        },
 *        "oauthScopes": ["https://mail.google.com/"],
 *        "exceptionLogging": "STACKDRIVER",
 *        "runtimeVersion": "V8"
 *      }
 *    Save. (Deleting for good needs the mail.google.com scope.)
 * 4. Pick cleanSent in the function list, Run, and approve the permissions. The log
 *    shows "removed N".
 * 5. Triggers (the clock) -> Add trigger -> cleanSent, time-driven, day timer, 3am-4am.
 *
 * It deletes for good. Moving to Trash would keep the mail 30 more days. The log holds
 * only a count: never a subject or a recipient.
 *
 * Fallback, only if step 3 or 4 fails with an error about the Gmail service: use
 * cleanSentToTrash in step 5 instead. It needs no service, but Gmail empties the Trash
 * only after 30 days, so sent mail stays up to about 37 days, not 7. That's a change to
 * design 4.1 and the privacy policy: tell the developer before using it.
 */

const QUERY = "in:sent older_than:7d";
const PAGE = 500; // batchDelete takes up to 1000 ids
const MAX_PER_RUN = 5000; // far below the daily quota; the next day takes the rest

function cleanSent() {
  let removed = 0;
  while (removed < MAX_PER_RUN) {
    const page = Gmail.Users.Messages.list("me", { q: QUERY, maxResults: PAGE });
    const ids = (page.messages || []).map((message) => message.id);
    if (ids.length === 0) break;
    Gmail.Users.Messages.batchDelete({ ids: ids }, "me");
    removed += ids.length;
  }
  console.log("removed " + removed);
}

const TRASH_PAGE = 100; // moveThreadsToTrash takes up to 100 threads

function cleanSentToTrash() {
  let moved = 0;
  while (moved < MAX_PER_RUN) {
    const threads = GmailApp.search(QUERY, 0, TRASH_PAGE);
    if (threads.length === 0) break;
    GmailApp.moveThreadsToTrash(threads);
    moved += threads.length;
  }
  console.log("moved to trash " + moved);
}
