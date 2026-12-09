`narwhal-profile` skips a decode concurrency point when its longer retry would not fit in the KV cache, instead of failing with `insufficient complete-cohort intervals`.
