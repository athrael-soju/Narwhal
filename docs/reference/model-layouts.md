---
description: The config.json fields that the first-token budget estimate reads, and how it counts each kind of layer.
type: reference
---

# Model layouts

`narwhal deploy plan` and `narwhal deploy run` use a model's `config.json` to estimate how much KV a prompt needs and how long its prefill takes. [First-token budget estimate](../concepts/profiles.md#first-token-budget-estimate) explains the formula and the verdicts.

## Layout fields

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type` or `hybrid_override_pattern` |
| Linear-attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding-window hybrid | `sliding_window` with `sliding_window_pattern` |
| Compressed attention | `compress_ratios` with `sliding_window` |

If the config has none of these fields, the estimate treats the model as full attention. [Unrecognized layouts](#unrecognized-layouts) lists the exceptions.

## Layer kinds

Each entry in a per-layer list describes one layer:

| Kind | `layer_types` and `layers_block_type` | `hybrid_override_pattern` |
| --- | --- | :---: |
| Full attention | `full_attention`, `attention` | `*` |
| Sliding window | `sliding_attention` | |
| Chunked attention | `chunked_attention` | |
| Linear attention or Mamba | `linear_attention`, `mamba` | `M` |
| No KV | `mlp`, `moe` | `-`, `E` |

The KV column shows what each layer stores for a prompt. The last column shows how many tokens each prompt token attends to during prefill:

| Kind | KV | Tokens attended to |
| --- | --- | --- |
| Full attention | Every token | Every token |
| Sliding window | The last `sliding_window` tokens | At most `sliding_window` |
| Chunked attention | The last `attention_chunk_size` tokens | At most `attention_chunk_size` |
| Compressed attention | The last `sliding_window` tokens, plus one compressed entry for every N tokens, where N is the layer's value in `compress_ratios`. If N is 0, the layer keeps only the window. | At most `sliding_window`, plus the compressed entries |
| Linear attention or Mamba | A fixed-size state | None |

## Fields that change the KV size

| Field | Effect |
| --- | --- |
| `swa_num_key_value_heads`, `swa_head_dim` | Set the number and size of the KV heads in sliding-window layers. |
| `num_kv_shared_layers` | The last `num_kv_shared_layers` layers reuse KV from earlier layers and store none of their own. |
| `index_head_dim` | Adds an index key for each token in full-attention layers. The key takes `index_head_dim` bytes, plus 4 bytes for every 128 dimensions. In compressed layers with a ratio of 4, each compressed entry adds `index_head_dim` values in the model's data type. |

## LongCat models

A model counts as LongCat if its `model_type` or one of its `architectures` starts with `Longcat` or `longcat`. Each decoder layer has two attention layers, two dense networks (`ffn_hidden_size`) and one expert layer with `moe_topk` active experts (`expert_ffn_hidden_size`).

`num_layers` counts decoder layers. `num_hidden_layers`, if present, counts attention layers.

## Unrecognized layouts

The estimate cannot read these layouts:

- A per-layer list that has the wrong number of entries or a value not shown in [Layer kinds](#layer-kinds).
- A `linear_attn_config` in which `full_attn_layers` and `kda_layers` do not cover every layer exactly once, counting from 1.
- A `compress_ratios` list that is too short or contains anything other than 0 and positive integers.
- Any layout with a missing window size, chunk size or state field.

If the config has no layout fields, any of these also makes it unreadable:

- `sliding_window`, unless `use_sliding_window` is `false`.
- A value other than 1 in `attn_type_list`.
- A field name that starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru`, `attn_layer_`, `attention_chunk`, `attention_window`, `block_types`, `hybrid_layer` or `swa_`.

In these cases, the estimate treats every layer as full attention and includes any `index_head_dim` keys. If the config has both regular and `swa_` values for the KV heads, it uses the larger number of heads and the larger head size.

The result is normally an upper bound. It might be too low for a model with recurrent layers, because it does not include their state. The command warns you about this if it finds any of the following:

- A field name that starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru` or `conv`.
- `full_attention_interval`.
- A value other than 1 in `attn_type_list`.
- `linear_attention`, `mamba`, `M`, `conv`, `recurrent` or `hybrid` in a per-layer list or in `block_types`.
