# Job Search program

This folder is the search program behind the **Job Tracker** app. The app put it here and keeps it up to date.
You don't need to open or edit anything in it.

- **Run a search:** open the Job Tracker app and click **Run search now**.
- **Daily search:** it runs every day at 5:00 AM. On Windows that's the task "Job Search" in Task Scheduler,
  which runs as soon as the computer is on if it was off. On a Mac it's a background job
  (~/Library/LaunchAgents/com.jobtracker.search.plist), which runs when the Mac wakes if it was asleep.
  New matches show up in the app.
- **Your settings** (places, kinds of jobs, pay, resume) live in the app's Settings. The app copies them into
  `settings.json` here before each search.
- **Updates:** each search checks for a newer version first and downloads it (program and app screen).
- **What's kept here:** only the program files, `settings.json`, and `output\jobs.json` (the latest results,
  which the app reads). Everything else lives in your Claude account.

Needs Python 3.9 or newer. On Windows the app installs it for you the first time. On a Mac it uses the
python3 that comes with Apple's free developer tools (the app opens Apple's installer if they're missing).
On a Mac this folder is ~/JobSearch; on Windows it's on the Desktop.
