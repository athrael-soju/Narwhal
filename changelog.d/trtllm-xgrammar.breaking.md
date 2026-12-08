TensorRT-LLM engines load `xgrammar` by default and fail to start if it doesn't support the model's tokenizer. For those models, set `NARWHAL_GUIDED_DECODING` to `false` in `spec.engines.launch`.
