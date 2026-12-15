# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Every Hebrew text the server sends: error messages, emails and notifications.

One file, so that other languages can be added later. Texts avoid grammatical gender
where Hebrew allows it (design 11.2).
"""

ERRORS: dict[str, str] = {
    "UNAUTHENTICATED": "צריך להתחבר מחדש.",
    "SESSION_EXPIRED": "עברו 30 יום מההתחברות, וצריך להתחבר שוב.",
    "INVALID_CREDENTIALS": "המייל או הסיסמה לא נכונים.",
    "EMAIL_NOT_CONFIRMED": "עוד לא אישרת את כתובת המייל. הקישור נשלח אליך במייל.",
    "INVALID_LINK": "הקישור או הקוד לא תקפים, או שפג תוקפם.",
    "WEAK_PASSWORD": "הסיסמה צריכה להיות באורך 10 תווים לפחות.",
    "SAME_PASSWORD": "הסיסמה החדשה זהה לסיסמה הנוכחית.",
    "COMMON_PASSWORD": "זו סיסמה נפוצה שקל לנחש. כדאי לבחור אחרת, למשל כמה מילים יחד.",
    "RESET_LINK_REQUIRED": (
        "הקישור לאיפוס הסיסמה כבר נוצל או שפג תוקפו. אפשר לבקש קישור חדש במסך הכניסה."
    ),
    "INVALID_EMAIL": "כתובת המייל לא תקינה.",
    "SAME_EMAIL": "זו כבר כתובת המייל של החשבון.",
    "EMAIL_TAKEN": "לכתובת הזו כבר יש חשבון אחר בשכנייה.",
    "EMAIL_CHANGE_LOCKED": (
        "כתובת המייל הוחלפה בשבוע האחרון. אפשר להחליף אותה שוב 7 ימים אחרי ההחלפה."
    ),
    "EMAIL_LINK_NOT_ALLOWED": "את הקישור להחלפת המייל של מנהל אפשר לקבל רק ממנהל המערכת.",
    "ACCOUNT_BLOCKED": (
        'החשבון חסום, כי אחרי החלפת המייל דווח מהכתובת הקודמת "זה לא אני". '
        "כדי לפתוח אותו, צריך לפנות לוועד."
    ),
    "MFA_REQUIRED": "הפעולה הזו דורשת אימות דו-שלבי.",
    "MFA_INVALID_CODE": "הקוד לא נכון. אפשר לנסות שוב.",
    "MFA_STALE": "עברו שעתיים מהקוד האחרון. כדי להמשיך בניהול צריך קוד חדש מאפליקציית האימות.",
    "MFA_FRESH_REQUIRED": "לפעולה הזו צריך קוד חדש מאפליקציית האימות.",
    "NOT_ACTIVE_MEMBER": "החשבון עוד לא פעיל בבניין.",
    "NO_BUILDING": "החשבון לא משויך לבניין.",
    "ADULT_REQUIRED": "המערכת מיועדת לבני 18 ומעלה.",
    "CONSENT_REQUIRED": "מדיניות הפרטיות עודכנה. צריך לקרוא ולאשר אותה כדי להמשיך.",
    "PRIVACY_CHANGED": "מדיניות הפרטיות עודכנה בינתיים. צריך לטעון את הדף מחדש ולקרוא אותה.",
    "BUILDING_REQUIRED": "צריך לבחור בניין.",
    "FORBIDDEN": "אין הרשאה לפעולה הזו.",
    "INVALID_JOIN_CODE": "קוד הבניין לא נכון.",
    "ALREADY_MEMBER": "החשבון כבר רשום בבניין הזה.",
    "ACCOUNT_EXISTS": "למייל הזה כבר יש חשבון. אפשר להיכנס, ולבקש להצטרף מתוך האפליקציה.",
    "SPOT_NOT_FOUND": "החנייה לא נמצאה.",
    "INVITE_INVALID": "ההזמנה לא תקפה: היא כבר נוצלה, בוטלה או שפג תוקפה.",
    "MEMBER_NOT_FOUND": "הדייר לא נמצא.",
    "CANNOT_CHANGE_SELF": "אי אפשר לשנות את הסטטוס של עצמך.",
    "SYSTEM_ADMIN_ACCOUNT": "את החשבון של מנהל המערכת אפשר למחוק רק אחרי שמעבירים את ההרשאה.",
    "INVALID_STATUS_CHANGE": "אי אפשר לבצע את הפעולה הזו במצב הנוכחי של הדייר.",
    "REPLACE_NEEDS_SPOT": "בהזמנה של דייר מחליף צריך לבחור לפחות חנייה אחת.",
    "INVITE_TOO_MANY_SPOTS": "בהזמנה יש יותר חניות ממה שהגדרות הבניין מאפשרות.",
    "SPOT_HELD_BY_ADMIN": "החנייה משויכת למנהל של הבניין. רק מנהל המערכת יכול להחליף מנהל.",
    "LAST_ADMIN": "אי אפשר להחליף את המנהל האחרון של הבניין. קודם צריך למנות מנהל נוסף.",
    "SPOT_NUMBER_TAKEN": "כבר יש בבניין חנייה עם המספר הזה.",
    "SETTING_LOCKED": "ההגדרה הזו נקבעה לכל הבניינים, ואי אפשר לשנות אותה כאן.",
    "IMAGE_INVALID": "צריך לבחור תמונה מסוג PNG‏, JPEG או WebP.",
    "IMAGE_TOO_LARGE": "התמונה גדולה מדי. הגודל המרבי הוא 4MB.",
    "MAP_NOT_FOUND": "השרטוט לא נמצא.",
    "BUILDING_NOT_FOUND": "הבניין לא נמצא.",
    "ACCOUNT_NOT_FOUND": "אין חשבון עם המייל הזה. צריך להירשם קודם.",
    "NOT_YOUR_SPOT": "החנייה הזו לא משויכת לחשבון שלך.",
    "SPOT_INACTIVE": "החנייה הזו לא פעילה כרגע.",
    "SPOT_HAS_BOOKINGS": (
        "יש על החנייה הזמנות שעוד לא התחילו. כדי להשבית אותה צריך לאשר את הביטול שלהן."
    ),
    "INVALID_RANGE": "שעת הסיום צריכה להיות אחרי שעת ההתחלה.",
    "IN_THE_PAST": "הזמן שנבחר כבר עבר.",
    "WINDOW_TOO_SHORT": "זמן פנוי צריך להיות באורך 30 דקות לפחות.",
    "TOO_FAR_AHEAD": "אי אפשר לבחור זמן רחוק כל כך קדימה.",
    "BOOKING_TOO_LONG": "הזמן שנבחר ארוך מהמרבי שמותר בבניין.",
    "HAS_BOOKINGS": "יש הזמנה בחלק מהזמן הזה. כדי לבטל אותה, צריך לבחור סיבה.",
    "RULE_NOT_FOUND": "התבנית לא נמצאה.",
    "SPOT_TAKEN": "החנייה כבר לא פנויה בזמן הזה.",
    "OUTSIDE_AVAILABILITY": "החנייה לא פורסמה כפנויה בזמן הזה.",
    "BOOKING_NOT_FOUND": "ההזמנה לא נמצאה.",
    "NOT_YOUR_BOOKING": "את זה אפשר לעשות רק מהחשבון שהזמין.",
    "BOOKING_CLOSED": "ההזמנה כבר הסתיימה או בוטלה.",
    "BOOKING_STARTED": "ההזמנה כבר התחילה, ולכן אי אפשר לבטל אותה.",
    "NOT_STARTED": "ההזמנה עוד לא התחילה. אפשר לבטל אותה.",
    "CANT_THANK": "אפשר להודות רק על הזמנה שהתחילה ולא בוטלה.",
    "REASON_REQUIRED": "צריך לבחור סיבה לביטול.",
    "LIMIT_REACHED": "אי אפשר להוסיף עוד: הגעת למספר המרבי.",
    "RATE_LIMITED": "יותר מדי ניסיונות. אפשר לנסות שוב בעוד כמה דקות.",
    "TOO_MANY_REPORTS": "אפשר לדווח עד 5 פעמים בשעה. אפשר לנסות שוב מאוחר יותר.",
    "REPORT_NOT_FOUND": "הדיווח לא נמצא.",
    "REPORT_CLOSED": "הדיווח הזה כבר נסגר.",
    "TOO_MANY_REQUESTS": "אפשר לפתוח עד 5 בקשות בו-זמנית.",
    "TOO_MANY_MESSAGES": ("אפשר לשלוח ביממה עד 3 הודעות לכל הבניין, ועד 10 הודעות לאותו דייר."),
    "REQUEST_NOT_FOUND": "הבקשה לא נמצאה.",
    "PASS_INVALID": "הקישור הזה כבר לא בתוקף. אם צריך, אפשר לבקש קישור חדש ממי ששלח אותו.",
    "PASS_NOT_FOUND": "הקישור לא נמצא.",
    "ALREADY_CLAIMED": "החנייה הזו כבר סומנה. אפשר לבחור חנייה אחרת מהרשימה.",
    "NOT_YOUR_CLAIM": (
        'רק הדפדפן שסימן "חניתי כאן" יכול לסמן "פיניתי". מי ששלח את הקישור יכול לשחרר את החנייה.'
    ),
    "GUEST_NOT_STARTED": 'אפשר לסמן "פיניתי" רק מתחילת ההזמנה.',
    "REQUEST_CLOSED": "כבר הסתדר, תודה!",
    "REQUEST_STARTED": "בקשה צריכה להתחיל בעתיד. לחנייה עכשיו אפשר לחפש חניות פנויות.",
    "SPOTS_AVAILABLE": "יש חניות פנויות בזמן הזה. אפשר להזמין אותן מיד.",
    "SPOT_REQUIRED": "צריך לבחור חנייה.",
    "CHANNEL_UNAVAILABLE": "הערוץ הזה עוד לא זמין. אפשר לנסות ערוץ אחר.",
    "SERVICE_UNAVAILABLE": "השירות לא זמין כרגע. אפשר לנסות שוב בעוד כמה דקות.",
    "MAINTENANCE": "המערכת בעדכון. אפשר לנסות שוב בעוד כמה דקות.",
    "TRY_AGAIN": "מישהו אחר שינה את אותם הפרטים באותו רגע. אפשר לנסות שוב.",
    # The framework's own answers, and a failure nothing else caught (CR-14).
    "NOT_FOUND": "הכתובת לא נמצאה.",
    "METHOD_NOT_ALLOWED": "הפעולה הזו לא אפשרית בכתובת הזו.",
    "BAD_REQUEST": "הבקשה לא תקינה.",
    "INTERNAL_ERROR": "משהו השתבש אצלנו. אפשר לנסות שוב בעוד רגע.",
    "VALIDATION_ERROR": "חלק מהפרטים חסרים או לא תקינים.",
}

# Emails. {link} is the confirmation link, {code} the one-time code, {building} the
# building's name. The code is there because a link from an email may open in the
# browser instead of the installed app.
EMAILS: dict[str, dict[str, str]] = {
    # A join request from someone with no account (open issue 13).
    "join_code": {
        "subject": "קוד לבקשת ההצטרפות לשכנייה",
        "body": (
            "הקוד לבקשת ההצטרפות: {code}\n\n"
            "הקוד תקף ל-10 דקות.\n\n"
            "אם לא ביקשת להצטרף לשכנייה, אפשר להתעלם מהמייל הזה."
        ),
    },
    "join_has_account": {
        "subject": "כבר יש לך חשבון בשכנייה",
        "body": (
            "ביקשת קוד כדי להצטרף לשכנייה, אבל למייל הזה כבר יש חשבון.\n\n"
            "אפשר להיכנס מהקישור, ולבקש להצטרף לבניין מתוך האפליקציה:\n{link}\n\n"
            "אם לא ביקשת קוד, אפשר להתעלם מהמייל הזה."
        ),
    },
    "join_approved": {
        "subject": "ברוכים הבאים לשכנייה של {building}",
        "body": (
            "הבקשה להצטרף לשכנייה של {building} אושרה, והחשבון שלך מוכן.\n\n"
            "לבחירת סיסמה, יש ללחוץ על הקישור:\n{link}\n\n"
            "הקישור תקף לשעה. אחר כך אפשר להיכנס עם קוד שנשלח למייל, במסך הכניסה: {login}"
        ),
    },
    "join_rejected": {
        "subject": "הבקשה להצטרף לשכנייה של {building}",
        "body": (
            "הבקשה להצטרף לשכנייה של {building} לא אושרה, והפרטים שמסרת נמחקו.\n\n"
            "לשאלות, אפשר לפנות לוועד הבית."
        ),
    },
    "signup": {
        "subject": "אישור כתובת המייל בשכנייה",
        "body": (
            "כדי לסיים את ההרשמה לשכנייה, יש ללחוץ על הקישור:\n{link}\n\n"
            "או להקליד באפליקציה את הקוד: {code}\n\n"
            "אם לא נרשמת לשכנייה, אפשר להתעלם מהמייל הזה."
        ),
    },
    "magiclink": {
        "subject": "כניסה לשכנייה",
        "body": (
            "לכניסה לשכנייה, יש ללחוץ על הקישור:\n{link}\n\n"
            "או להקליד באפליקציה את הקוד: {code}\n\n"
            "אם לא ביקשת להיכנס, אפשר להתעלם מהמייל הזה."
        ),
    },
    "recovery": {
        "subject": "איפוס הסיסמה בשכנייה",
        "body": (
            "לבחירת סיסמה חדשה, יש ללחוץ על הקישור:\n{link}\n\n"
            "או להקליד באפליקציה את הקוד: {code}\n\n"
            "אם לא ביקשת לאפס את הסיסמה, אפשר להתעלם מהמייל הזה. הסיסמה לא השתנתה."
        ),
    },
    "reauthentication": {
        "subject": "קוד אימות לשכנייה",
        "body": "קוד האימות: {code}\n\nאם לא ביקשת קוד, אפשר להתעלם מהמייל הזה.",
    },
    "member_approved": {
        "subject": "ברוכים הבאים לשכנייה של {building}",
        "body": (
            "הבקשה להצטרף לשכנייה של {building} אושרה.\n\nאפשר להיכנס לאפליקציה מהקישור:\n{link}"
        ),
    },
    "building_invite": {
        "subject": "הזמנה להצטרף לשכנייה של {building}",
        "body": (
            "הוועד של {building} מזמין אותך להצטרף לשכנייה, המערכת לשיתוף החניות "
            "בבניין.\n\n"
            "להרשמה, יש ללחוץ על הקישור:\n{link}\n\n"
            "הקישור תקף לשבוע."
        ),
    },
    # Tenant change (design 7.3 items 7-8), for someone without push or Telegram.
    "member_left": {
        "subject": "החשבון בשכנייה של {building} נותק",
        "body": (
            "החשבון שלך בשכנייה של {building} נותק, בעקבות חילופי דיירים או לבקשת הוועד.\n\n"
            "ההזמנות העתידיות שלך בוטלו, וקישורי האורח שלך כבר לא עובדים. "
            "לשאלות אפשר לפנות לוועד הבית."
        ),
    },
    # A message from the building admin (design 7.2 item 7): only a notice and a link,
    # so the admin's text stays in the app and not in the mailboxes (design review DR-3).
    "building_message": {
        "subject": "הודעה מהוועד של {building}",
        "body": "יש הודעה חדשה מהוועד: {link}",
    },
    # Changing the email address (decision 30): a code to each address, then a notice to
    # each. Never the other address in the email.
    "email_change_old": {
        "subject": "קוד להחלפת כתובת המייל בשכנייה",
        "body": (
            "ביקשת להחליף את כתובת המייל של החשבון בשכנייה.\n\n"
            "הקוד לאישור מהכתובת הנוכחית: {code}\n\n"
            "הקוד תקף ל-10 דקות.\n\n"
            "אם לא ביקשת, אין למסור את הקוד לאף אחד, וכדאי להחליף סיסמה."
        ),
    },
    "email_change_new": {
        "subject": "קוד לאישור כתובת המייל החדשה בשכנייה",
        "body": (
            "הקוד לאישור הכתובת החדשה של החשבון בשכנייה: {code}\n\n"
            "הקוד תקף ל-10 דקות.\n\n"
            "אם לא ביקשת, אפשר להתעלם מהמייל הזה."
        ),
    },
    "email_changed_old": {
        "subject": "כתובת המייל של החשבון בשכנייה הוחלפה",
        "body": (
            "כתובת המייל של החשבון שלך בשכנייה הוחלפה, וכל החיבורים לחשבון נותקו. "
            "מעכשיו המיילים מהמערכת יישלחו לכתובת החדשה.\n\n"
            "אם זה לא היה ביוזמתך, צריך לפנות מיד לוועד."
        ),
    },
    # The same, after a change that the old address may still block (decision 31).
    "email_changed_old_not_me": {
        "subject": "כתובת המייל של החשבון בשכנייה הוחלפה",
        "body": (
            "כתובת המייל של החשבון שלך בשכנייה הוחלפה, וכל החיבורים לחשבון נותקו. "
            "מעכשיו המיילים מהמערכת יישלחו לכתובת החדשה.\n\n"
            "אם זה לא היה ביוזמתך, אפשר לחסום את החשבון מהקישור הזה, עד 7 ימים מעכשיו:\n"
            "{link}\n\n"
            "החסימה מנתקת את כל החיבורים, ואף אחד לא יוכל להיכנס לחשבון עד שהוועד יפתח "
            "אותו. אחרי החסימה צריך לפנות לוועד."
        ),
    },
    "email_changed_new": {
        "subject": "זו הכתובת החדשה של החשבון בשכנייה",
        "body": (
            "מעכשיו זו כתובת המייל של החשבון שלך בשכנייה. "
            "כל החיבורים לחשבון נותקו, ואפשר להיכנס מחדש מהקישור:\n{link}\n\n"
            "את הכתובת אפשר להחליף שוב רק אחרי 7 ימים."
        ),
    },
    # The person's data was downloaded (DR-12), for someone without push or Telegram.
    "data_exported": {
        "subject": "המידע שלך הורד מהחשבון בשכנייה",
        "body": (
            "המידע מהחשבון שלך בשכנייה הורד עכשיו.\n\n"
            "אם זה לא היה ביוזמתך, כדאי להחליף סיסמה ולפנות לוועד."
        ),
    },
}

# Shown in authenticator apps next to the two-factor code.
APP_NAME = "שכנייה"

# The last sentence of an overstay's repeat when the spot's next booking starts within 2
# hours ("soon"), and from 30 minutes before it ("now"). The owner's words (open issue 1).
OVERSTAY_NEXT = {
    "soon": "ישנה הזמנה נוספת שמתחילה בקרוב עבור חנייה זו. נבקש לפנות את החנייה בהקדם.",
    "now": "ישנה הזמנה נוספת שמתחילה בקרוב עבור חנייה זו. נבקש לפנות את החנייה מיד.",
}

# Notifications (design 10.2). Lock-screen safe: no phones, emails or car plates, and
# no names. {spot} is a spot number, {when} a period such as "היום 13:00–17:00", {time}
# an hour such as "17:00", {building} the building's name.
NOTIFICATIONS: dict[str, dict[str, str]] = {
    "booking_reminder": {
        "title": "חנייה {spot} מתפנה ב-{time}",
        "body": 'עוד {minutes} דקות. אם כבר יצאת מהחנייה, אפשר לסמן "פיניתי".',
    },
    "guest_reminder": {
        "title": "החנייה שהוזמנה לאורח (חנייה {spot}) מסתיימת ב-{time}",
        "body": "כדאי להזכיר לאורח לפנות אותה בזמן.",
    },
    "spot_booked": {
        "title": "חנייה {spot} הוזמנה ל{when}",
        "body": "",
    },
    "booking_cancelled": {
        "title": "ההזמנה לחנייה {spot} בוטלה",
        "body": "{when}. {reason}",
    },
    "spot_booking_cancelled": {
        "title": "הוועד ביטל הזמנה של חנייה {spot}",
        "body": "{when}. {reason}",
    },
    "spot_booking_undone": {
        "title": "ההזמנה של חנייה {spot} בוטלה",
        "body": "{when}. היא בוטלה מיד אחרי שנעשתה, והחנייה פנויה שוב.",
    },
    # "תודה" from the booker (design 11.1.5). The name is only in NOTIFICATIONS_IN_APP.
    "spot_thanks": {
        "title": "תודה על חנייה {spot}!",
        "body": "{when}",
    },
    "join_request": {
        "title": "בקשת הצטרפות חדשה ממתינה לאישור",
        "body": "אפשר לאשר אותה במסך הדיירים.",
    },
    "member_approved": {
        "title": "הבקשה להצטרף לשכנייה של {building} אושרה",
        "body": "ברוכים הבאים! אפשר להתחיל לחפש ולפרסם חניות.",
    },
    "test": {
        "title": "התראת בדיקה",
        "body": "ההתראות מגיעות לכאן.",
    },
    # Module 6: the end of a booking (design 7.7, 8.3).
    # At the end, and every 15 minutes while it overstays (open issue 1). {tail} is
    # "tail", or OVERSTAY_NEXT when the spot's next booking starts soon.
    "booking_ended": {
        "title": "הזמן בחנייה {spot} נגמר",
        "body": "ההזמנה הסתיימה ב-{time}. {tail}",
        "tail": 'אם כבר יצאת מהחנייה, אפשר לסמן "פיניתי".',
    },
    "guest_ended": {
        "title": "הזמן של האורח בחנייה {spot} נגמר",
        "body": "ההזמנה הסתיימה ב-{time}. {tail}",
        "tail": "כדאי לבקש מהאורח לפנות את החנייה.",
    },
    # To the spot's holders, once (open issue 1).
    "spot_overstay": {
        "title": "חנייה {spot} עדיין תפוסה אחרי סוף ההזמנה",
        "body": 'ההזמנה הסתיימה ב-{time}, ועוד לא סומן "פיניתי".',
    },
    # To the next booker: once while it overstays, and on "פיניתי" (open issue 1).
    "next_booking_at_risk": {
        "title": "החנייה שהזמנת עדיין תפוסה עקב הזמנה קודמת",
        "body": 'חנייה {spot}, {when}. ההזמנה הקודמת הסתיימה ב-{ended}, ועוד לא סומן "פיניתי".',
    },
    "next_booking_free": {
        "title": "החנייה שהזמנת פנויה",
        "body": "חנייה {spot}, {when}.",
    },
    "spot_vacated": {
        "title": "חנייה {spot} התפנתה",
        "body": 'המזמין סימן "פיניתי" ב-{ended}.',
    },
    # Module 7: "my spot is taken" (design 7.8, 10.2).
    "spot_occupied": {
        "title": "חנייה {spot} תפוסה",
        "body": "הבעלים של חנייה {spot} הגיעו ומחכים. אפשר לפנות?",
    },
    # To every resident, so it says nothing about who is home (design review DR-1).
    "spot_occupied_all": {
        "title": "רכב חונה בחנייה {spot} בלי הזמנה",
        "body": "אם הרכב שלך שם, אפשר לפנות?",
    },
    # The answers to a report. The lock screen shows the body too, so neither has the
    # name: only the notification center does, from NOTIFICATIONS_IN_APP (DR-13).
    "occupied_coming": {
        "title": "חנייה {spot}: מפנים תוך 5 דקות",
        "body": "אפשר לראות באפליקציה מי עונה.",
    },
    "occupied_not_me": {
        "title": "חנייה {spot}: זה לא הרכב של המזמין",
        "body": "ההודעה על חנייה {spot} נשלחה לכל הדיירים בבניין.",
    },
    # Parking requests (design 7.9, 10.2). The only kind with a name on the lock screen.
    # {spots} is "חנייה" or "2 חניות"; {progress} is ", אחת מתוך שתיים" or empty.
    "parking_request": {
        "title": "אשמח למצוא {spots} - {name}",
        "body": "{when}. האם החנייה שלך פנויה בזמן הזה? תודה :)",
    },
    "request_progress": {
        "title": "קיבלת את חנייה {spot}{progress}",
        "body": "{when}",
    },
    "request_spot_found": {
        "title": "נמצאה חנייה",
        "body": "חנייה {spot} פנויה {when}. אפשר להזמין אותה עכשיו.",
    },
    # Module 9: guests (design 7.10, 10.2).
    "guest_parked": {
        "title": "חנייה {spot} נתפסה{progress}",
        "body": 'האורח סימן "חניתי כאן".',
    },
    "guest_vacated": {
        "title": "האורח פינה את חנייה {spot}",
        "body": 'האורח סימן "פיניתי" ב-{ended}.',
    },
    # Tenant change and the building admin (design 7.3, 7.2 item 7, 10.2).
    "tenant_change_cancelled": {
        "title": "ההזמנה לחנייה {spot} בוטלה בגלל חילופי דיירים",
        "body": "{when}. אפשר לחפש חנייה אחרת.",
    },
    # The building admin turned a spot off or on (CR-17).
    "spot_deactivated": {
        "title": "הוועד השבית את חנייה {spot}",
        "body": (
            "עד שהיא תופעל שוב אי אפשר לפרסם אותה או להזמין אותה."
            " הזמן הפנוי שפורסם בוטל, וגם הזמנות שעוד לא התחילו."
        ),
    },
    "spot_reactivated": {
        "title": "חנייה {spot} פעילה שוב",
        "body": "אפשר לפרסם אותה שוב. זמנים קבועים חוזרים לבד.",
    },
    # A "replace" invite took one of several spots (open issue 3, design 7.3 item 7).
    "spot_passed": {
        "title": "חנייה {spot} עברה לדייר חדש",
        "body": "היא כבר לא משויכת אליך, והזמנים שפרסמת לה בוטלו. שאר החניות שלך נשארות.",
    },
    "member_left": {
        "title": "החשבון בשכנייה של {building} נותק",
        "body": "ההזמנות העתידיות שלך בוטלו. לשאלות אפשר לפנות לוועד הבית.",
    },
    "building_message": {
        "title": "הודעה מהוועד",
        "body": "{text}",
    },
    # To the system admin (design 13, "operations"); {jobs} are the jobs' code names.
    "tick_failed": {
        "title": "משימה מתוזמנת נכשלה",
        "body": "נכשלו: {jobs}. הפרטים במסך מנהל המערכת.",
    },
    # To the system admin when a threshold is crossed (DR-8); {alert} is SECURITY_ALERTS'.
    "security_alert": {
        "title": "פעילות חריגה בשכנייה",
        "body": "{alert} הפרטים במסך מנהל המערכת.",
    },
    # To the system admin once a day while the database is over 60% of the free 500 MB
    # (design review DR-14).
    "database_size": {
        "title": "בסיס הנתונים מתמלא",
        "body": "{used} MB מתוך {limit} MB ({percent}%). הטבלאות הגדולות במסך מנהל המערכת.",
    },
    # To the system admin when a building changes how long it keeps data (DR-4).
    "retention_changed": {
        "title": "שינוי בזמני השמירה",
        "body": "{building}: {retention}",
    },
    # To the building admins: an active resident changed their name (DR-12). The names
    # are only in the notification center (NOTIFICATIONS_IN_APP).
    "member_renamed": {
        "title": "שינוי שם של דייר",
        "body": "השם החדש מופיע במסך הדיירים.",
    },
    # To the building admins: the old address's "not me" blocked a member's account
    # (decision 31). The name is only in the notification center (NOTIFICATIONS_IN_APP).
    "member_blocked": {
        "title": "חשבון של דייר נחסם",
        "body": 'אחרי החלפת המייל דווח "זה לא אני". הפרטים במסך הדיירים.',
    },
    # To the person: someone downloaded the data in their account (DR-12).
    "data_exported": {
        "title": "המידע שלך הורד מהחשבון",
        "body": "אם זה לא היה ביוזמתך, כדאי להחליף סיסמה ולפנות לוועד.",
    },
}
# The security alerts' bodies, for the last hour (DR-8). {n} is a count.
SECURITY_ALERTS = {
    "failed_logins": "{n} כניסות שנכשלו בשעה האחרונה.",
    "mfa_codes": "{n} קודים שגויים של אימות דו-שלבי בחשבון אחד בשעה האחרונה.",
    "search_limit": "{n} פעמים שמשתמשים הגיעו למגבלת החיפוש בשעה האחרונה.",
    "guest_links": "{n} ניסיונות עם קישור אורח שגוי בשעה האחרונה.",
    "deletion_lines": "שורות מיומן המחיקות לא נשלחו לטלגרם, והשרת ינסה שוב.",
    "account_blocked": 'חשבון נחסם מהקישור "זה לא אני" שנשלח לכתובת הקודמת אחרי החלפת מייל.',
    "auth_hold": (
        "Supabase Auth עצר כניסות בגלל עומס {n} פעמים בשעה האחרונה, וכל הדיירים חיכו."
        " אם זה חוזר, כדאי להעלות את המגבלות בהגדרות של Supabase."
    ),
}
# How "retention_changed" names each setting; {n} is the new value.
RETENTION_FIELDS = {
    "retention_bookings_days": "הזמנות {n} ימים",
    "retention_requests_days": "בקשות {n} ימים",
    "retention_notifications_days": "התראות {n} ימים",
    "retention_guest_passes_days": "קישורי אורח {n} ימים",
}
# The notification center's text for kinds where it may say more than the lock screen:
# a first name. Push and Telegram always use NOTIFICATIONS (design 6.2, DR-13).
NOTIFICATIONS_IN_APP = {
    "occupied_coming": {"title": "{name}: מפנה תוך 5 דקות", "body": "חנייה {spot}"},
    "occupied_not_me": {
        "title": "{name}: זה לא אני",
        "body": "ההודעה על חנייה {spot} נשלחה לכל הדיירים בבניין.",
    },
    "member_renamed": {"title": "שינוי שם של דייר", "body": "השם הקודם: {old}. השם החדש: {name}."},
    "member_blocked": {
        "title": "החשבון נחסם: {name}",
        "body": (
            'אחרי החלפת המייל דווח מהכתובת הקודמת "זה לא אני". כדאי להיפגש עם הדייר, '
            "ואז לשלוח קישור להחלפת מייל, שגם פותח את החשבון."
        ),
    },
    "spot_thanks": {"title": "{name}: תודה על חנייה {spot}!", "body": "{when}"},
}
# A stored notification that no longer renders, in the notification center.
NOTIFICATION_UNREADABLE = {"title": "התראה", "body": "אי אפשר להציג את התוכן של ההתראה הזו."}

# Counts in words, for "אחת מתוך שתיים". Larger counts are written as digits.
COUNT_WORDS = ("אחת", "שתיים", "שלוש", "ארבע", "חמש", "שש", "שבע", "שמונה", "תשע", "עשר")
ONE_SPOT = "חנייה"
SPOTS = "{count} חניות"
PROGRESS = ", {found} מתוך {count}"

# Buttons on a notification (push actions, Telegram link buttons).
ACTIONS: dict[str, str] = {
    "vacate": "פיניתי",
    "extend": "להאריך",
    "contact": "ליצור קשר",
    "coming": "מפנה עכשיו",
    "not_me": "זה לא אני",
    "offer": "החנייה שלי פנויה",
    "remind_guest": "לשלוח תזכורת לאורח",
    "search": "לחפש חלופה",
}

# A person whose first name is unknown, as the reporter of an occupied spot reads it.
SOMEONE = "דייר מהבניין"

# Why a booking was cancelled, as the booker reads it.
CANCEL_REASONS: dict[str, str] = {
    "owner_needs_spot": "החנייה נחוצה לבעלים.",
    "maintenance": "יש עבודות תחזוקה בחניון.",
    "tenant_change": "בגלל חילופי דיירים.",
    "other": "",
}

DAY_WORDS = {"today": "היום", "tomorrow": "מחר"}
# A date further away: "יום ה׳ 12.12"
WEEKDAYS = ["יום ב׳", "יום ג׳", "יום ד׳", "יום ה׳", "יום ו׳", "שבת", "יום א׳"]

TELEGRAM = {
    "open": "לפתוח את שכנייה",
    "linked": "מעולה, החשבון מחובר. ההתראות של שכנייה יגיעו לכאן.",
    "link_invalid": "הקישור לא תקף או שפג תוקפו. אפשר ליצור קישור חדש בהגדרות של שכנייה.",
    "hello": "זה הבוט של שכנייה. כדי לקבל כאן התראות, יש לחבר את טלגרם מהגדרות האפליקציה.",
}
