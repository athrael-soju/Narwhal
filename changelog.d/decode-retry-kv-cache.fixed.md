Profiling skips a decode concurrency point when its longer retry would not fit in the KV cache. Previously, the deployment stopped with `insufficient complete-cohort intervals`.
