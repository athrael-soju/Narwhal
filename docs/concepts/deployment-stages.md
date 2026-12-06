---
description: Learn which stages narwhal deploy run repeats after a change and when it reuses earlier measurements.
type: concept
---

# Deployment stages and reuse

Learn which stages `narwhal deploy run` repeats after a change and when it reuses earlier measurements. For the steps, see [Rerunning a deployment](../deploy/rerun.md).

## Rerun conditions

`narwhal deploy run` saves the result of each stage in the run directory. The next run repeats a stage in any of these cases:

- The stage failed or was interrupted.
- A setting that the stage uses changed.
- An earlier stage returned a different result.
- An engine, router or other process that the stage started has stopped.
- A file that the stage saved is missing or changed.
- The installed Narwhal version changes the stage.

[Deployment stages](../reference/stages.md) lists the settings and results that each stage uses. It calls them facts.

On Kubernetes, the fleet controller runs the stages under the same conditions. It checks each fabric route again after 30 minutes.

## Upgrades

On Secure Shell (SSH) hosts, a new `spec.release` repeats `images` and the stages after it, except `profile` and `calibrate`. Those two stages measure the engines. They run again in these cases:

- The engine image, launch settings, model or hosts changed.
- The measurement settings in `spec.profiling`, `spec.profiles` or `spec.calibration` changed.
- The new release uses a different measurement method.

On a local fleet, a new Narwhal version repeats every stage.

## Engine and router restarts

`narwhal deploy run` checks the engines and routers that it started. It starts a stopped container again. If Docker already restarted the container, `narwhal deploy run` checks it and leaves it running.

After an engine restarts on an SSH host, `narwhal deploy run` attests the engine, repeats `preflight` and asks the router to readmit the engine. `profile` and `calibrate` keep their results.

For the state of each process, see [Checking fleet state](../operate/state.md).

## Interrupted deployments

`Ctrl+C` stops the current stage. The next `narwhal deploy run` continues from that stage.

If `narwhal deploy run` ends unexpectedly, the next run stops the processes that it left behind. If a process does not stop, the run fails and lists the process for you to stop.

Only one `narwhal deploy run` can use a run directory at a time. A second one fails.

## Measurement reuse

On SSH hosts and Kubernetes, `profile` and `calibrate` can copy their results from an earlier run. They measure the engines again if the hardware, drivers, network interfaces or settings differ.

On SSH hosts, a new run directory uses the most recent run on the same engine hosts. Both run directories must have the same parent directory. To select another run, use `--reuse-from`. On Kubernetes, always select the run with `--reuse-from` or `spec.reuseFrom`.
