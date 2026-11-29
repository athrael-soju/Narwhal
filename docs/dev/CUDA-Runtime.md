---
description: Install the vLLM and NIXL CUDA runtime for Narwhal dev on Ubuntu or WSL2.
---

# Installing the Narwhal dev CUDA runtime

Requirements:

- An Ubuntu shell, native or under WSL2
- Linux x86-64 for the GGUF plugin wheel
- Python 3.12
- An NVIDIA GPU and driver that support the CUDA runtime of the pinned packages

Install from a checkout on the Linux filesystem:

1. Install Narwhal and the pinned packages:

    ```bash
    python3.12 -m venv .venv-dev
    source .venv-dev/bin/activate
    python -m pip install .
    python -m pip install 'vllm==0.30.0' 'torch==2.13.0' \
      'transformers==5.17.0' 'nixl==1.4.1' 'nixl-cu13==1.4.1'
    python -m pip install \
      'https://github.com/vllm-project/vllm-gguf-plugin/releases/download/v0.0.5/vllm_gguf_plugin-0.0.5-cp310-abi3-manylinux_2_28_x86_64.whl'
    ```

2. Check the installed requirements:

    ```bash
    python -m pip check
    ```

    A consistent environment prints:

    ```text
    No broken requirements found.
    ```

3. Overwrite the wheel's Python files with the pinned GGUF plugin sources:

    ```bash
    mkdir -p runs
    git clone https://github.com/vllm-project/vllm-gguf-plugin.git runs/gguf-plugin
    git -C runs/gguf-plugin checkout d4c1f0d082fc7cd4350da56689109a01c1f29d6c
    python - <<'PY'
    from importlib.metadata import distribution
    from pathlib import Path
    import shutil

    source = Path('runs/gguf-plugin/vllm_gguf_plugin')
    target = Path(distribution('vllm-gguf-plugin').locate_file('vllm_gguf_plugin'))
    for path in source.rglob('*.py'):
        destination = target / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    PY
    ```

4. Download the model, its multimodal projector and the tokenizer into the Hugging Face cache:

    ```bash
    hf download unsloth/Qwen3.5-0.8B-GGUF \
      --revision e524882462b3f2a9fe83be967c654c4322abb2f6 \
      Qwen3.5-0.8B-Q4_K_M.gguf mmproj-F16.gguf
    hf download Qwen/Qwen3.5-0.8B \
      --revision 2fc06364715b967f1860aea9cf38778875588b17 \
      --include '*.json' --include '*.txt' --include '*.jinja'
    ```

Pinned runtime rules:

- `narwhal deploy run --target local` requires the package versions and GGUF plugin hashes of the selected template.
- Reapply the pinned plugin sources after every plugin wheel reinstall.
- The GGUF plugin reads the multimodal projector `mmproj-F16.gguf` from the directory of the GGUF file.

For a model outside the standard Hugging Face cache, set `spec.local.model` to the GGUF file and `spec.local.tokenizerDir` to the tokenizer directory in the [fleet file](../cli/Dev.md#the-fleet-file).
