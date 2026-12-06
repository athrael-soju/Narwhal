---
description: The config.json fields from which the first-token budget estimate reads the layers of a model, and how it counts each kind of layer.
type: reference
---

# Model layouts

`narwhal deploy plan` and `narwhal deploy run` read these `config.json` fields to estimate the KV size and prefill time of a prompt. For the formula and the verdicts, see [First-token budget estimate](../concepts/profiles.md#first-token-budget-estimate).

## Layout fields

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type` or `hybrid_override_pattern` |
| Linear-attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding-window hybrid | `sliding_window` with `sliding_window_pattern` |
| Compressed attention | `compress_ratios` with `sliding_window` |

A config without these fields is full attention unless it matches an entry in [Unrecognized layouts](#unrecognized-layouts).

## Layer kinds

In a per-layer list, each value or character gives the kind of one layer:

| Kind | `layer_types` and `layers_block_type` | `hybrid_override_pattern` |
| --- | --- | :---: |
| Full attention | `full_attention`, `attention` | `*` |
| Sliding window | `sliding_attention` | |
| Chunked attention | `chunked_attention` | |
| Linear attention or Mamba | `linear_attention`, `mamba` | `M` |
| No KV | `mlp`, `moe` | `-`, `E` |

The kind sets what the layer adds to the KV of a prompt, and how many tokens each prompt token attends over in the prefill time:

| Kind | KV | Tokens attended over |
| --- | --- | --- |
| Full attention | Every token | Every token |
| Sliding window | The last `sliding_window` tokens | At most `sliding_window` |
| Chunked attention | The last `attention_chunk_size` tokens | At most `attention_chunk_size` |
| Compressed attention | The last `sliding_window` tokens, and one entry for each group of tokens. The layer's value in `compress_ratios` is the group size. A value of 0 keeps only the window. | At most `sliding_window`, plus the number of entries |
| Linear attention or Mamba | A state of fixed size | None |

## Fields that change the KV size

| Field | Effect |
| --- | --- |
| `swa_num_key_value_heads`, `swa_head_dim` | Set the number and the size of the KV heads in a sliding-window layer. |
| `num_kv_shared_layers` | Sets how many layers at the end of the model reuse the KV of earlier layers. These layers store no KV. |
| `index_head_dim` | Adds an index key for each token in a full-attention layer: `index_head_dim` bytes, plus 4 bytes for every 128 dimensions. In a compressed layer with a ratio of 4, each entry adds `index_head_dim` values in the data type of the model. |

## LongCat models

The estimate treats a model as LongCat when its `model_type` or an entry in `architectures` starts with `Longcat` or `longcat`. Each decoder layer then has two attention layers, two dense networks of `ffn_hidden_size` and `moe_topk` active experts of `expert_ffn_hidden_size`.

`num_layers` is the number of decoder layers. If the config sets `num_hidden_layers`, that field is the number of attention layers.

## Unrecognized layouts

The estimate does not recognize a config that has one of these:

- A per-layer list whose length differs from the number of layers, or that has a value missing from [Layer kinds](#layer-kinds).
- A `linear_attn_config` whose `full_attn_layers` and `kda_layers` together do not list every layer once, counting from 1.
- A `compress_ratios` list that is shorter than the number of layers, or that has a value other than 0 or a positive integer.
- A layout without its window size, chunk size or state fields.

Without layout fields, it also does not recognize a config that has one of these:

- `sliding_window`, unless `use_sliding_window` is `false`.
- A value other than 1 in `attn_type_list`.
- A field whose name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru`, `attn_layer_`, `attention_chunk`, `attention_window`, `block_types`, `hybrid_layer` or `swa_`.

The estimate then counts every layer as full attention. It uses the larger of `num_key_value_heads` and `swa_num_key_value_heads`, and the larger of `head_dim` and `swa_head_dim`. It also adds the index keys of `index_head_dim` to each layer.

The result is an upper bound if the model has no recurrent layers. The estimate can be too low if the config has one of these signs of a recurrent layer, because it leaves out the recurrent state:

- A field whose name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru` or `conv`.
- `full_attention_interval`.
- A value other than 1 in `attn_type_list`.
- `linear_attention`, `mamba`, `M`, `conv`, `recurrent` or `hybrid` in a per-layer list or in `block_types`.
