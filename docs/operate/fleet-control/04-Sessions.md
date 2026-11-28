---
description: Start and end a fleet control session, then read its activity log and exclusive actions.
---

# Running a test session

A session is one operator test run. Start a session before any other action.

## Start and end a session

**Start session** validates the baseline fleet configuration and copies it into a new session directory.

**End session** stops a running load job, copies the session's [journal extract](11-Run-Record.md#journal-extracts) and closes the session. The fleet keeps the session's changes, which the confirmation lists. To undo them, select [Restore baseline](07-Configuration-Changes.md#restore-the-baseline) before you end the session.

## Session strip

The session strip runs along the top of the console.

<div class="narwhal-panel-row" markdown>

![Session strip during a load job and a drain.](../../assets/fleet-control/session-strip.png#only-light)
![Session strip during a load job and a drain.](../../assets/fleet-control/session-strip-dark.png#only-dark)

</div>

| Item                   | Shows                                                                                                                                                     |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Connection             | **Connected**, **Service unreachable** or **Not connected**                                                                                               |
| **Admission**          | **Ready** when the router admits requests, otherwise **Not ready** or **Unreachable**. The tooltip holds the router's reason                              |
| **Alerts**             | Number of firing Narwhal page and warning alerts of the fleet, red when any has page severity. Requires `prometheus_url`. The names of the firing alerts follow the count. The always-firing `NarwhalWatchdog` is not counted |
| **In progress**        | Actions still running, such as `drain n7`                                                                                                                 |
| **Session**            | Short session ID and start time                                                                                                                           |
| **From session start** | Opens the dashboard with its time range starting at the session start                                                                                     |
| **Benchmark**          | The current or last job, its state and its elapsed time                                                                                                   |
| **Drain deadline**     | Deadline in seconds for drains started from this tab. Empty uses the router's default                                                                     |
| Buttons                | **Start session** or **End session**, **Dashboard**, which opens the Grafana dashboard in a new tab, **Forget token** and the theme switch                |

## Exclusive actions

Session start and end, engine joins and leaves, configuration overlays, cold restarts and baseline restores are exclusive. While one runs, the service refuses every other action with `<action> is in progress`.

The other engine actions and load jobs can run at the same time, so a drain can run during a load job.

## Activity

The **Activity** view lists the session's actions, newest first, with each action's start time, target, duration and outcome. A drain stays `in progress` until the router finishes it.

<div class="narwhal-panel-row" markdown>

![Activity view during a drain.](../../assets/fleet-control/activity.png#only-light)
![Activity view during a drain.](../../assets/fleet-control/activity-dark.png#only-dark)

</div>

**Download session log** saves the session's [run record](11-Run-Record.md) as `run-<session>.json`.
