"""The first-token budget estimate `plan` makes before any GPU work."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import yaml

from narwhal.config import SLO
from narwhal.deployment import deploy, feasibility
from narwhal.deployment.feasibility import ModelShape, Settings, estimate, slo_targets
from narwhal.diagnostics.check.profiles import gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.profiling import calibration
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.fitting import MAX_PREFILL_FIT_MAPE
from narwhal.profiling.store import ProfileStore
from tests import fixtures
from tests.deployment import layouts, test_deploy, test_kubernetes_cli
from tests.deployment.test_deploy_init import model_dir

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
    1 + MARGIN and the estimate, with a 2 s TTFT, 0.1 s margin and 0.05 s overhead: engine
    pods on Kubernetes nodes with two GPUs an engine, and engines on SSH hosts."""

    NET, HOST = feasibility.NETWORK, feasibility.ONE_HOST
    MEASURED = (
        ("pods, one node, two engines, ucx_tcp", TCP_LENGTHS, "ucx_tcp", 2, NET, 8192, 1.154),
        ("pods, two nodes, four engines, ucx_tcp", TCP_LENGTHS, "ucx_tcp", 2, NET, 8192, 1.264),
        ("pods, two nodes, four engines, ucx_rdma", RDMA_LENGTHS, "ucx_rdma", 2, NET, 16384, 0.829),
        ("pods, two nodes, two engines, ucx_rdma", RDMA_LENGTHS, "ucx_rdma", 2, NET, 16384, 0.840),
        ("pods, one node, ucx_tcp to 16,382", RDMA_LENGTHS, "ucx_tcp", 2, NET, 16384, 1.554),
        ("pods, two nodes, ucx_tcp to 4,096", (256, 4096), "ucx_tcp", 2, NET, 16384, 1.135),
        ("pods, two nodes, ucx_tcp to 14,394", (256, 8192, 14394), "ucx_tcp", 2, NET, 16384, 1.608),
        ("pods, two nodes, ucx_tcp to 16,382", RDMA_LENGTHS, "ucx_tcp", 2, NET, 16384, 1.682),
        # Host networking: one host's engines cross ucx_tcp far faster than pods do.
        ("one SSH host, two engines, ucx_tcp", TCP_LENGTHS, "ucx_tcp", 2, HOST, 8192, 0.857),
        # Each engine takes the four GPUs of its host.
        ("two SSH hosts, two engines, ucx_rdma", RDMA_LENGTHS, "ucx_rdma", 4, NET, 16384, 0.861),
    )

    def test_each_measured_budget_lies_in_the_band(self):
        shape = ModelShape.of(QUALIFIED)
        for name, lengths, transport, gpus, path, context, measured in self.MEASURED:
            with self.subTest(name):
                found = estimate(
                    shape, Settings(2.0, 0.05, 0.1, lengths, transport, gpus, context, path)
                )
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

    def test_only_engines_on_one_ssh_host_take_the_hosts_own_tcp_path(self):
        env = {
            "NARWHAL_TTFT_S": "2",
            "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,8190",
            "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp",
            "NARWHAL_NODE_1_SSH": "deploy@h1",
            "NARWHAL_NODE_2_SSH": "deploy@h1",
        }
        one_host = feasibility.settings(env)
        self.assertEqual(one_host.path, feasibility.ONE_HOST)
        self.assertEqual(one_host.transfer(), feasibility.ONE_HOST_TCP)
        two_hosts = feasibility.settings({**env, "NARWHAL_NODE_2_SSH": "deploy@h2"})
        self.assertEqual(two_hosts.path, feasibility.NETWORK)
        self.assertEqual(two_hosts.transfer(), feasibility.TRANSFER["ucx_tcp"])
        pods = {name.replace("_SSH", "_KUBERNETES_NODE"): value for name, value in env.items()}
        self.assertEqual(feasibility.settings(pods).path, feasibility.NETWORK)
        # RDMA has one price on every path.
        rdma = feasibility.settings({**env, "NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"})
        self.assertEqual(rdma.transfer(), feasibility.TRANSFER["ucx_rdma"])
        shape = ModelShape.of(QUALIFIED)
        self.assertLess(
            feasibility.terms(shape, one_host, 8190).deadline_s,
            feasibility.terms(shape, two_hosts, 8190).deadline_s,
        )

    def test_the_gpu_ids_init_writes_for_whole_hosts_price_the_prefill(self):
        env = {
            "NARWHAL_TTFT_S": "2",
            "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,16382",
            "NARWHAL_NODE_1_SSH": "deploy@h1",
            "NARWHAL_NODE_2_SSH": "deploy@h2",
        }
        self.assertEqual(feasibility.settings(env).gpus, 1)
        written = {**env, "NARWHAL_NODE_1_GPU_IDS": "0,1,2,3", "NARWHAL_NODE_2_GPU_IDS": "0,1,2,3"}
        self.assertEqual(feasibility.settings(written).gpus, 4)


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
        with patch.object(deploy.supervision, "check_docker_host") as checked:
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


class PlanRig(test_kubernetes_cli.WorkstationTest):
    """`plan --target kubernetes` on a fleet file, against the stub API server."""

    def setUp(self):
        super().setUp()
        self.work = self.root / "workstation"
        self.work.mkdir(exist_ok=True)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)
        self.model = model_dir(self.work)


class KubernetesPlanTests(PlanRig):
    """`plan --target kubernetes --model` on the one-node reference layout."""

    def one_node(self, *, ttft: str, context: int, lengths: list[int]) -> Path:
        layout = layouts.BY_NAME["kubernetes-one-node"]
        filled = layouts.replace(layouts.document(layout), layouts.synthetic(layout))
        filled["spec"]["slo"] = {"ttftS": ttft, "tpotS": "0.1"}
        engines = filled["spec"]["engines"]
        engines["launch"] = [{"name": "NARWHAL_CONTEXT_LENGTH", "value": str(context)}]
        filled["spec"]["calibration"] = {"inputTokens": lengths}
        path = self.work / f"estimated-{context}.yaml"
        path.write_text(yaml.safe_dump(filled))
        return path

    def test_short_tcp_lengths_fit_and_long_ones_fail_a_short_target(self):
        path = self.one_node(ttft="2", context=8192, lengths=[256, 4096, 8190])
        code, result, err = self.deploy("plan", "--fleet", str(path), "--model", str(self.model))
        self.assertEqual(code, 0, (result, err))
        self.assertEqual(result["data"]["estimate"]["verdict"], "fits")
        path = self.one_node(ttft="1.5", context=16384, lengths=[256, 8192, 16382])
        code, result, err = self.deploy("plan", "--fleet", str(path), "--model", str(self.model))
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        message = result["errors"][0]["message"]
        self.assertIn("crosses ucx_tcp", message)
        self.assertIn("end spec.calibration.inputTokens there, or raise spec.slo.ttftS", message)
        self.assertIsNone(self.live())


class DerivedTargetTests(unittest.TestCase):
    """`fleet-limits` derives the SLO targets a fleet leaves out from its own measurements."""

    DEADLINE, OVERHEAD, LONGEST = 1.0, 0.05, 8192

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = fixtures.fleet(Path(folder.name))
        self.cfg.first_token_timeout_s = self.DEADLINE
        self.first, self.second = (spec.iid for spec in self.cfg.engines)
        store = ProfileStore(self.cfg.profiles_path)
        # The second engine prefills and decodes slower; each target must price it.
        store.put(fixtures.profile(self.second, ttft_c=0.5, tpot_intercept=0.004))
        self.store = store
        self.fleet = {
            "engine": {"first_token_timeout_s": self.DEADLINE},
            "engines": [{"iid": spec.iid} for spec in self.cfg.engines],
        }
        self.calibration = {"input_tokens": [256, self.LONGEST]}

    def targets(self, ttft=None, tpot=None, **changes):
        arguments = {
            "ttft_s": ttft,
            "tpot_s": tpot,
            "router_overhead_s": self.OVERHEAD,
            "calibration": self.calibration,
            "profiles": self.cfg.profiles_path,
            **changes,
        }
        return slo_targets(self.fleet, **arguments)

    def gate(self, targets):
        cfg = replace(
            self.cfg,
            slo=SLO(targets.ttft_s, targets.tpot_s, targets.router_overhead_s, targets.origin),
        )
        report = Report()
        with redirect_stdout(io.StringIO()):
            gate_slo(
                cfg, self.store, report, CalibrationCheck("measured", longest_input_tokens=8192)
            )
        return report

    def test_the_headroom_covers_the_largest_prefill_fit_error_profiling_accepts(self):
        self.assertEqual(feasibility.HEADROOM, 1.25)
        self.assertAlmostEqual(feasibility.HEADROOM * (1 - MAX_PREFILL_FIT_MAPE), 1.0)

    def test_derived_targets_are_the_slowest_measured_figures_times_the_headroom(self):
        slow = self.store.get(self.second)
        assert slow is not None
        budget = self.DEADLINE + slow.prefill_time(self.LONGEST) + self.OVERHEAD
        # Its largest measured cohort: 16 requests holding 100,000 KV tokens.
        interval = slow.token_interval(100_000, 16)
        found = self.targets()
        self.assertEqual(found.origin, feasibility.DERIVED)
        self.assertEqual(found.ttft_s, round(budget * feasibility.HEADROOM, 6))
        self.assertEqual(found.tpot_s, round(interval * feasibility.HEADROOM, 6))
        self.assertEqual(
            found.fleet(),
            {
                "ttft_s": found.ttft_s,
                "tpot_s": found.tpot_s,
                "router_overhead_s": self.OVERHEAD,
                "origin": "derived",
            },
        )
        basis = found.evidence()["basis"]
        self.assertEqual((basis["prefill_engine"], basis["decode_engine"]), (self.second,) * 2)
        self.assertEqual(
            (basis["input_tokens"], basis["decode_requests"], basis["decode_kv_tokens"]),
            (self.LONGEST, 16, 100_000),
        )
        self.assertEqual(basis["first_token_budget_s"], round(budget, 6))
        self.assertIn("derived: 1.25 times the first-token budget", found.text())

    def test_derived_targets_pass_preflights_slo_gate(self):
        self.assertEqual(self.gate(self.targets()).failed, [])

    def test_an_explicit_target_is_kept_and_still_fails_the_gate(self):
        found = self.targets(ttft=1.5, tpot=0.001)
        self.assertEqual(found.fleet()["origin"], feasibility.CONFIGURED)
        self.assertEqual((found.ttft_s, found.tpot_s), (1.5, 0.001))
        self.assertEqual(found.evidence(), found.fleet())
        failed = self.gate(found).failed
        self.assertTrue(any("exceeds slo.ttft_s 1.500s" in line for line in failed), failed)
        self.assertTrue(any("exceeds the 1.0 ms target" in line for line in failed), failed)

    def test_one_target_without_the_other_is_refused(self):
        for ttft, tpot in ((2.0, None), (None, 0.1)):
            with (
                self.subTest(ttft=ttft, tpot=tpot),
                self.assertRaisesRegex(ValueError, "both spec.slo.ttftS and spec.slo.tpotS"),
            ):
                self.targets(ttft, tpot)

    def test_a_derivation_names_what_it_lacks(self):
        self.fleet["engines"].append({"iid": "e9"})
        with self.assertRaisesRegex(ValueError, "no profile for e9; set spec.slo"):
            self.targets()
        self.fleet["engines"].pop()
        with self.assertRaisesRegex(ValueError, "names no input lengths"):
            self.targets(calibration={"input_tokens": []})
        self.fleet["engine"] = {}
        with self.assertRaisesRegex(ValueError, "no first-token deadline"):
            self.targets()

    def test_plan_reports_the_target_it_expects_fleet_limits_to_derive(self):
        env = {"NARWHAL_CALIBRATION_INPUT_TOKENS": "256,8190", "NARWHAL_NODE_1_SSH": "deploy@h1"}
        settings = feasibility.settings(env)
        self.assertIsNone(settings.ttft_s)
        found = estimate(ModelShape.of(CONFIG), settings, lambda name: f"<{name}>")
        self.assertEqual(found.verdict, feasibility.DERIVED)
        self.assertIsNone(found.longest_fit)
        self.assertIsNone(found.data()["ttft_s"])
        expected = found.terms.total_s * feasibility.HEADROOM
        self.assertIn("<NARWHAL_TTFT_S> is not set, so fleet-limits derives", found.message)
        self.assertIn(f"about {expected:.3f}s", found.message)


if __name__ == "__main__":
    unittest.main()
