"""Smart schedule: the rule-based "brain" behind the chat box, the Calendar hub and the planner.

No language model and no network. Every answer comes from the user's own data (events, timetable
lessons, tasks, plan blocks, reminders, goals) and from small explainable rules:

* subjects.py  - one stable key per subject ("Fizika imtahanına hazırlıq" -> "fizika").
* learning.py  - how long the user's work REALLY takes, per subject and per category, learned from
                 finished plan blocks (the same rows the phone learns from).
* goals.py     - weekly goals (cyber security, physics exam...) with progress and a "debt" score.
* slots.py     - splits free time by its length (short break, sport, review, focus, deep work).
* profile.py   - work hours as weekly events and one-day changes (staying late, leaving early, a day off)
                 stored as occurrence exceptions, so every device computes the same day offline.
* items.py     - temporary things ("X starts in 15 minutes", a mail deadline) as reminders that alert on
                 the phones, then shrink to a one-line archive once they are over.
* qa.py        - natural questions: when is X, am I free at 10, what now / next, the 9:00 work will run
                 late, what should I do, goal progress, how long does X take.
* teach.py     - phrases the user taught ("X means Y" or a fixed answer).
* reasoner.py  - the seam where a local language model can be added later; today it is rule-only.

slots.py, subjects.py and the learned ratio mirror shared/planner/planner.js; both run the shared
fixture shared/planner/fixtures/smart.json so the phone and the server give the same answer.
"""
