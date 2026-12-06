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
 * Setup, once, signed in as the system account:
 * 1. https://script.google.com -> New project. Paste this file.
 * 2. Services (+) -> Gmail API -> Add. Keep the identifier "Gmail".
 * 3. Project settings -> "Show appsscript.json". In it, set
 *      "oauthScopes": ["https://mail.google.com/"]
 *    (deleting for good needs this scope).
 * 4. Run cleanSent once and approve the permissions.
 * 5. Triggers (the clock) -> Add trigger -> cleanSent, time-driven, day timer, 3am-4am.
 *
 * It deletes for good. Moving to Trash would keep the mail 30 more days. The log holds
 * only a count: never a subject or a recipient.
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
