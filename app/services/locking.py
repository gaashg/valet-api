# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.


"""The order in which a transaction locks rows (CR-5).

Two transactions that lock the same rows in opposite orders deadlock: each waits for a
row the other holds, and PostgreSQL ends one of them (SQLSTATE 40P01). So every service
that locks rows, explicitly (``FOR UPDATE``) or by updating them, takes them in this
order, and several rows of one table in id order:

1. the person's profile (account deletion)
2. the invite (``members.accept_invite``), or the floor plan (``maps``)
3. building requests: parking requests and "my spot is taken" reports
   (``parking_requests.offer``, ``book_published``, ``lock_open``; ``occupied``)
4. spots (``spots.building_spots(for_update=True)``, ``bookings.lock_spots``,
   ``spots.get_spot(for_update=True)``)
5. roles (``bookings.book``, ``parking_requests.create``, ``members._lock_role``)
6. everything else: bookings, guest links, windows, rules, notifications

A transaction may skip a step, but never goes back to an earlier one. The paths where a
resident leaves lock the leaver's open requests before the spots, because ``departure``
closes them.

What the order can't cover, such as the tick's bulk updates or a request created while
its owner is leaving, ends in a deadlock that PostgreSQL breaks at once. The API answers
409 ``TRY_AGAIN`` (``app.errors``), and the tick retries on its next run.
"""
