"""The first-token budget estimate `plan` makes before any GPU work."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from narwhal.deployment import deploy, feasibility
from narwhal.deployment.feasibility import ModelShape, Settings, estimate
from narwhal.profiling import calibration
from tests.deployment import test_deploy, test_deploy_init
from tests.deployment.kubernetes_cluster import NODES
from tests.deployment.test_deploy_init import SETTINGS, fill, model_dir, node

# A small dense model: 48 KiB of KV per token over every layer, about a billion active weights.
CONFIG = {
    "hidden_size": 2048,
    "num_hidden_layers": 24,
    "num_attention_heads": 16,
    "num_key_value_heads": 4,
    "intermediate_size": 5632,
    "vocab_size": 32000,
    "max_position_embeddings": 32768,
    "torch_dtype": "bfloat16",
}


def one_node(
    lengths: tuple[int, ...], context: int, transport: str = "ucx_tcp", ttft: float = 2.0
) -> Settings:
    """The walkthrough's one-node fleet: a 2 s TTFT, 0.1 s margin and 0.05 s overhead."""
    return Settings(ttft, 0.05, 0.1, lengths, transport, 1, context)


class ShapeTests(unittest.TestCase):
    def test_the_shape_counts_every_layers_kv_and_the_active_weights(self):
        shape = ModelShape.of(CONFIG)
        self.assertEqual(shape.kv_bytes_per_token, 2 * 24 * 4 * 128 * 2)
        self.assertEqual(shape.context, 16384)
        attention = 2 * 2048 * 2048 + 2 * 2048 * 512
        self.assertEqual(shape.active_parameters, 24 * (attention + 3 * 2048 * 5632))

    def test_an_expert_model_counts_the_experts_each_token_uses(self):
        moe = {**CONFIG, "num_experts_per_tok": 2, "moe_intermediate_size": 1024}
        dense = ModelShape.of(CONFIG).active_parameters
        self.assertLess(ModelShape.of(moe).active_parameters, dense)

    def test_a_latent_attention_model_counts_its_compressed_kv(self):
        mla = {**CONFIG, "kv_lora_rank": 512, "qk_rope_head_dim": 64}
        self.assertEqual(ModelShape.of(mla).kv_bytes_per_token, 24 * 576 * 2)

    def test_a_config_without_layers_is_named(self):
        with self.assertRaisesRegex(ValueError, "num_hidden_layers"):
            ModelShape.of({"hidden_size": 8})

    def test_the_deadline_follows_calibrations_rule(self):
        shape = ModelShape.of(CONFIG)
        found = feasibility.terms(shape, one_node((1000,), 16384), 1000)
        fixed, rate = feasibility.TRANSFER["ucx_tcp"]
        first = fixed + 1000 * shape.kv_bytes_per_token / rate
        _, _, candidate = calibration.candidate_deadline([first] * 100)
        self.assertAlmostEqual(found.deadline_s, candidate + 0.1)


class WalkthroughTests(unittest.TestCase):
    """The one-node walkthrough's fleet: lengths up to 8,190 tokens over ucx_tcp, or up to
    16,382 with a context of 16,384."""

    def test_long_tcp_lengths_fail_a_short_target_naming_the_deadline_and_the_longest_fit(self):
        found = estimate(ModelShape.of(CONFIG), one_node((256, 8192, 16382), 16384, ttft=1.75))
        self.assertEqual(found.verdict, "exceeds")
        self.assertIn("The first-token deadline does not fit", found.message)
        self.assertIn("crosses ucx_tcp", found.message)
        self.assertIsNotNone(found.longest_fit)
        assert found.longest_fit is not None
        self.assertGreater(found.longest_fit, 8190)
        self.assertLess(found.longest_fit, 16382)
        self.assertIn(f"fits is {found.longest_fit}", found.message)
        at_fit = feasibility.terms(ModelShape.of(CONFIG), found.settings, found.longest_fit)
        self.assertLessEqual(at_fit.total_s, 1.75)

    def test_the_fixed_one_node_lengths_fit(self):
        found = estimate(ModelShape.of(CONFIG), one_node((256, 4096, 8190), 8192))
        self.assertEqual(found.verdict, "fits", found.message)
        self.assertEqual(found.longest_fit, 8190)

    def test_the_same_lengths_fit_over_rdma(self):
        found = estimate(ModelShape.of(CONFIG), one_node((256, 8192, 16382), 16384, "ucx_rdma"))
        self.assertEqual(found.verdict, "fits", found.message)

    def test_an_estimate_within_the_margin_warns(self):
        shape = ModelShape.of(CONFIG)
        total = feasibility.terms(shape, one_node((8190,), 8192), 8190).total_s
        close = Settings(total * 0.9, 0.05, 0.1, (256, 8190), "ucx_tcp", 1, 8192)
        found = estimate(shape, close)
        self.assertEqual(found.verdict, "close")
        self.assertIn("within its 25% margin", found.message)

    def test_a_long_prefill_is_the_term_that_does_not_fit(self):
        big = {
            **CONFIG,
            "hidden_size": 8192,
            "num_attention_heads": 64,
            "num_key_value_heads": 1,
            "intermediate_size": 28672,
            "num_hidden_layers": 80,
        }
        found = estimate(ModelShape.of(big), one_node((256, 16382), 16384, "ucx_rdma"))
        self.assertEqual(found.verdict, "exceeds")
        self.assertIn("The prefill of 16382 tokens does not fit", found.message)

    def test_names_follow_the_caller(self):
        fields = {
            "NARWHAL_TTFT_S": "spec.slo.ttftS",
            "NARWHAL_CALIBRATION_INPUT_TOKENS": "spec.calibration.inputTokens",
        }
        found = estimate(ModelShape.of(CONFIG), one_node((256, 16382), 16384), fields.__getitem__)
        self.assertIn(
            "end spec.calibration.inputTokens there, or raise spec.slo.ttftS", found.message
        )

    def test_nothing_fits_a_target_below_the_fixed_terms(self):
        found = estimate(
            ModelShape.of(CONFIG), Settings(0.5, 0.05, 0.1, (256,), "ucx_tcp", 1, None)
        )
        self.assertIsNone(found.longest_fit)
        self.assertIn("No calibration length fits", found.message)


# The small hybrid model of the qualification layouts, as its config.json gives the fields the
# estimate reads.
QUALIFIED = {
    "hidden_size": 1024,
    "num_hidden_layers": 24,
    "num_attention_heads": 8,
    "num_key_value_heads": 2,
    "head_dim": 256,
    "intermediate_size": 3584,
    "max_position_embeddings": 262144,
    "dtype": "bfloat16",
}
TCP_LENGTHS, RDMA_LENGTHS = (256, 4096, 8190), (256, 8192, 16382)


class MeasuredBandTests(unittest.TestCase):
    """Preflight's measured budget on each layout lies between the estimate divided by
    1 + MARGIN and the estimate, with a 2 s TTFT, 0.1 s margin, 0.05 s overhead and two GPUs
    an engine."""

    MEASURED = (
        ("one node, two engines, ucx_tcp", TCP_LENGTHS, "ucx_tcp", 8192, 1.154),
        ("two nodes, four engines, ucx_tcp", TCP_LENGTHS, "ucx_tcp", 8192, 1.264),
        ("two nodes, four engines, ucx_rdma", RDMA_LENGTHS, "ucx_rdma", 16384, 0.829),
        ("two nodes, two engines, ucx_rdma", RDMA_LENGTHS, "ucx_rdma", 16384, 0.840),
        ("one node, two engines, ucx_tcp to 16,382", RDMA_LENGTHS, "ucx_tcp", 16384, 1.554),
        ("two nodes, four engines, ucx_tcp to 4,096", (256, 4096), "ucx_tcp", 16384, 1.135),
        ("two nodes, four engines, ucx_tcp to 14,394", (256, 8192, 14394), "ucx_tcp", 16384, 1.608),
        ("two nodes, four engines, ucx_tcp to 16,382", RDMA_LENGTHS, "ucx_tcp", 16384, 1.682),
    )

    def test_each_measured_budget_lies_in_the_band(self):
        shape = ModelShape.of(QUALIFIED)
        for name, lengths, transport, context, measured in self.MEASURED:
            with self.subTest(name):
                found = estimate(shape, Settings(2.0, 0.05, 0.1, lengths, transport, 2, context))
                total = found.terms.total_s
                self.assertLessEqual(total / (1 + feasibility.MARGIN), measured, found.message)
                self.assertLessEqual(measured, total, found.message)


class SettingsTests(unittest.TestCase):
    def test_settings_take_the_slowest_transport_and_the_fewest_gpus(self):
        env = {
            "NARWHAL_TTFT_S": "2",
            "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
            "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
            "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,8192",
            "NARWHAL_NODE_1_SSH": "deploy@h1",
            "NARWHAL_NODE_2_SSH": "deploy@h2",
            "NARWHAL_NODE_1_GPU_IDS": "0,1",
            "NARWHAL_NODE_2_GPU_IDS": "0",
            "NARWHAL_CONTEXT_LENGTH": "8192",
        }
        found = feasibility.settings(env)
        self.assertEqual((found.transport, found.gpus, found.context), ("ucx_rdma", 1, 8192))
        found = feasibility.settings({**env, "NARWHAL_NODE_2_TRANSFER_TRANSPORT": "ucx_tcp"})
        self.assertEqual(found.transport, "ucx_tcp")
        one_host = {**env, "NARWHAL_NODE_2_SSH": "deploy@h1"}
        self.assertEqual(feasibility.settings(one_host).transport, "ucx_tcp")


class SshPlanTests(unittest.TestCase):
    """`plan --model` on SSH hosts estimates the budget before it reaches any host."""

    deploy = test_deploy.DeployTests.deploy

    def setUp(self):
        test_deploy.DeployTests.setUp(self)
        self.model = model_dir(self.root)

    def test_plan_fails_long_tcp_lengths_before_any_host(self):
        os.environ.update(
            {
                "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp",
                "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,8192,16382",
                "NARWHAL_TTFT_S": "1.5",
                "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
            }
        )
        with patch.object(deploy.supervision, "check_systemd_host") as checked:
            code, result = self.deploy("plan", "--model", str(self.model))
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertIn("The first-token deadline does not fit", error["message"])
        self.assertIn(
            "end spec.calibration.inputTokens there, or raise spec.slo.ttftS", error["message"]
        )
        self.assertEqual(error["context"]["verdict"], "exceeds")
        checked.assert_not_called()
        self.assertFalse(self.run.exists())

    def test_plan_notes_an_estimate_that_fits_and_one_it_could_not_make(self):
        code, result = self.deploy("plan", "--model", str(self.model))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["estimate"]["verdict"], "fits")
        self.assertTrue(any("fits slo.ttft_s" in n for n in result["data"]["notes"]))
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["data"]["estimate"])
        self.assertTrue(any("give --model" in n for n in result["data"]["notes"]))


class KubernetesPlanTests(test_deploy_init.InitRig):
    """`plan --target kubernetes --model` on the fleet init wrote for one node."""

    def one_node(self, **changes: Any) -> Path:
        _, document, _ = self.layout([node(NODES["engine-1"], 2)])
        filled = fill(document, {**SETTINGS, "spec.slo.ttftS": changes.get("ttft", "2")})
        for entry in filled["spec"]["engines"]["launch"]:
            if entry["name"] == "NARWHAL_CONTEXT_LENGTH" and "context" in changes:
                entry["value"] = str(changes["context"])
        if "lengths" in changes:
            filled["spec"]["calibration"]["inputTokens"] = changes["lengths"]
        path = self.work / "estimated.yaml"
        path.write_text(yaml.safe_dump(filled))
        return path

    def test_init_lengths_fit_and_long_tcp_lengths_fail_a_short_target(self):
        code, result, err = self.deploy(
            "plan", "--fleet", str(self.one_node()), "--model", str(self.model)
        )
        self.assertEqual(code, 0, (result, err))
        self.assertEqual(result["data"]["estimate"]["verdict"], "fits")
        (self.work / "estimated.yaml").unlink()
        (self.work / "fleet.yaml").unlink()
        (self.work / "fleet-secrets.yaml").unlink()
        path = self.one_node(context=16384, lengths=[256, 8192, 16382], ttft="1.5")
        code, result, err = self.deploy("plan", "--fleet", str(path), "--model", str(self.model))
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        message = result["errors"][0]["message"]
        self.assertIn("crosses ucx_tcp", message)
        self.assertIn("end spec.calibration.inputTokens there, or raise spec.slo.ttftS", message)
        self.assertIsNone(self.live())


if __name__ == "__main__":
    unittest.main()
