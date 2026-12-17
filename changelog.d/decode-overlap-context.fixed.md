`narwhal-profile --limits` skips decode concurrency points whose streams overlap only past the context limit, recording them in `decode_skipped` instead of failing.
