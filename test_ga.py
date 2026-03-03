"""Unit tests for the PythonGATrainer genetic algorithm components."""

from __future__ import annotations

import math
import queue
import threading
import time
import unittest

# The main module requires tkinter at module level for GUI code, but
# the GA trainer classes are plain Python. We selectively import them.
import types
import sys

# Minimal stubs so we can import the GA classes without tkinter.
_tk_stub = types.ModuleType("tkinter")
_tk_stub.Variable = type("Variable", (), {})
_tk_stub.StringVar = type("StringVar", (), {})
_tk_stub.IntVar = type("IntVar", (), {})
_tk_stub.DoubleVar = type("DoubleVar", (), {})
_tk_stub.BooleanVar = type("BooleanVar", (), {})
_tk_stub.Frame = type("Frame", (), {"__init__": lambda *a, **kw: None})
_tk_stub.Tk = type("Tk", (), {"__init__": lambda *a, **kw: None})
_tk_stub.Toplevel = type("Toplevel", (), {})
_tk_stub.Label = type("Label", (), {})
_tk_stub.Button = type("Button", (), {})
_tk_stub.Entry = type("Entry", (), {})
_tk_stub.Text = type("Text", (), {})
_tk_stub.Canvas = type("Canvas", (), {})
_tk_stub.Checkbutton = type("Checkbutton", (), {})
_tk_stub.Scrollbar = type("Scrollbar", (), {})
_tk_stub.OptionMenu = type("OptionMenu", (), {})
_tk_stub.NORMAL = "normal"
_tk_stub.DISABLED = "disabled"
_tk_stub.END = "end"
_tk_stub.LEFT = "left"
_tk_stub.RIGHT = "right"
_tk_stub.TOP = "top"
_tk_stub.BOTTOM = "bottom"
_tk_stub.BOTH = "both"
_tk_stub.X = "x"
_tk_stub.Y = "y"
_tk_stub.W = "w"
_tk_stub.E = "e"
_tk_stub.N = "n"
_tk_stub.S = "s"
_tk_stub.NW = "nw"
_tk_stub.NE = "ne"
_tk_stub.SW = "sw"
_tk_stub.SE = "se"
_tk_stub.HORIZONTAL = "horizontal"
_tk_stub.VERTICAL = "vertical"
_tk_stub.WORD = "word"
_tk_stub.GROOVE = "groove"
_tk_stub.RIDGE = "ridge"
_tk_stub.SUNKEN = "sunken"
_tk_stub.RAISED = "raised"
_tk_stub.FLAT = "flat"
_tk_stub.CENTER = "center"
_tk_stub.messagebox = types.ModuleType("tkinter.messagebox")
_tk_stub.messagebox.showerror = lambda *a, **kw: None
_tk_stub.messagebox.showinfo = lambda *a, **kw: None
_tk_stub.messagebox.askyesno = lambda *a, **kw: False

_ttk_stub = types.ModuleType("tkinter.ttk")
_ttk_stub.Notebook = type("Notebook", (), {"__init__": lambda *a, **kw: None})
_ttk_stub.Frame = type("Frame", (), {"__init__": lambda *a, **kw: None})
_ttk_stub.Label = type("Label", (), {})
_ttk_stub.Button = type("Button", (), {})
_ttk_stub.Combobox = type("Combobox", (), {})
_ttk_stub.Progressbar = type("Progressbar", (), {})
_ttk_stub.Separator = type("Separator", (), {})
_ttk_stub.Treeview = type("Treeview", (), {})
_ttk_stub.Scrollbar = type("Scrollbar", (), {})

sys.modules.setdefault("tkinter", _tk_stub)
sys.modules.setdefault("tkinter.messagebox", _tk_stub.messagebox)
sys.modules.setdefault("tkinter.ttk", _ttk_stub)

# Now import the main module
import main as main_mod

GAConfig = main_mod.GAConfig
PythonGATrainer = main_mod.PythonGATrainer
CandidateMetrics = main_mod.CandidateMetrics
GlobalBest = main_mod.GlobalBest


def _make_trainer(**overrides) -> PythonGATrainer:
    """Create a PythonGATrainer for testing without starting a thread."""
    defaults = dict(
        track="summer1",
        config=GAConfig(population=10, generations=2, real_mode=False),
        resume_snapshot=None,
        update_queue=queue.Queue(),
        log_queue=queue.Queue(),
        stop_event=threading.Event(),
        live_evaluator=None,
    )
    defaults.update(overrides)
    return PythonGATrainer(**defaults)


def _make_metrics(fitness: float = 0.0, max_checkpoint: int = 0) -> CandidateMetrics:
    return CandidateMetrics(
        fitness=float(fitness),
        max_checkpoint=int(max_checkpoint),
        track_progress_pct=0.0,
        first_checkpoint_progress_pct=0.0,
        distance_to_first_checkpoint=0.0,
        checkpoints_cleared=0,
        next_checkpoint_index=1,
        checkpoint_leg_progress_pct=0.0,
        distance_to_next_checkpoint_pct=0.0,
        finish_frame=None,
        avg_speed=0.0,
        max_speed=0.0,
        progress_reward=0.0,
        speed_reward=0.0,
        checkpoint_reward=0.0,
        finish_reward=0.0,
        stability_reward=0.0,
        penalty_total=0.0,
        collision_cost=0.0,
        airborne_frames=0,
        off_track_frames=0,
        fall_events=0,
        min_y=0.0,
        reset_frames=0,
        stall_frames=0,
        hard_fail=False,
    )


class TestGenomeConstants(unittest.TestCase):
    def test_genome_size_matches_policy(self):
        self.assertEqual(PythonGATrainer.FEATURE_COUNT, 12)
        self.assertEqual(PythonGATrainer.OUTPUT_COUNT, 5)
        self.assertEqual(PythonGATrainer.STRIDE, 13)
        self.assertEqual(PythonGATrainer.GENOME_SIZE, 65)

    def test_genome_size_consistent(self):
        self.assertEqual(
            PythonGATrainer.GENOME_SIZE,
            PythonGATrainer.OUTPUT_COUNT * PythonGATrainer.STRIDE,
        )


class TestRandomGenome(unittest.TestCase):
    def test_length(self):
        t = _make_trainer()
        g = t._random_genome()
        self.assertEqual(len(g), PythonGATrainer.GENOME_SIZE)

    def test_bounds(self):
        t = _make_trainer()
        for _ in range(5):
            g = t._random_genome()
            for v in g:
                self.assertGreaterEqual(v, -1.0)
                self.assertLessEqual(v, 1.0)


class TestSanitizeGenome(unittest.TestCase):
    def test_valid_genome(self):
        t = _make_trainer()
        g = [0.5] * PythonGATrainer.GENOME_SIZE
        result = t._sanitize_genome(g)
        self.assertIsNotNone(result)
        self.assertEqual(len(result), PythonGATrainer.GENOME_SIZE)

    def test_too_short(self):
        t = _make_trainer()
        result = t._sanitize_genome([0.0] * 10)
        self.assertIsNone(result)

    def test_too_long_truncated(self):
        t = _make_trainer()
        g = [1.0] * (PythonGATrainer.GENOME_SIZE + 20)
        result = t._sanitize_genome(g)
        self.assertIsNotNone(result)
        self.assertEqual(len(result), PythonGATrainer.GENOME_SIZE)

    def test_non_list(self):
        t = _make_trainer()
        self.assertIsNone(t._sanitize_genome("not a list"))
        self.assertIsNone(t._sanitize_genome(42))

    def test_clamping(self):
        t = _make_trainer()
        g = [10.0] * PythonGATrainer.GENOME_SIZE
        result = t._sanitize_genome(g)
        self.assertIsNotNone(result)
        for v in result:
            self.assertLessEqual(v, PythonGATrainer.GENE_CLAMP)

    def test_nan_rejected(self):
        t = _make_trainer()
        g = [0.0] * PythonGATrainer.GENOME_SIZE
        g[5] = float("nan")
        self.assertIsNone(t._sanitize_genome(g))


class TestTournamentSelect(unittest.TestCase):
    def test_returns_genome(self):
        t = _make_trainer()
        results = [
            ([float(i)] * PythonGATrainer.GENOME_SIZE, CandidateMetrics(
                fitness=float(i), max_checkpoint=0, track_progress_pct=0.0,
                first_checkpoint_progress_pct=0.0, distance_to_first_checkpoint=0.0,
                checkpoints_cleared=0, next_checkpoint_index=1,
                checkpoint_leg_progress_pct=0.0, distance_to_next_checkpoint_pct=0.0,
                finish_frame=None, avg_speed=0.0, max_speed=0.0,
                progress_reward=0.0, speed_reward=0.0, checkpoint_reward=0.0,
                finish_reward=0.0, stability_reward=0.0, penalty_total=0.0,
                collision_cost=0.0, airborne_frames=0, off_track_frames=0,
                fall_events=0, min_y=0.0, reset_frames=0, stall_frames=0,
                hard_fail=False,
            ))
            for i in range(10)
        ]
        genome, idx = t._tournament_select(results, k=3)
        self.assertEqual(len(genome), PythonGATrainer.GENOME_SIZE)
        self.assertIsInstance(idx, int)
        self.assertGreaterEqual(idx, 0)
        self.assertLess(idx, len(results))

    def test_exclude_index(self):
        t = _make_trainer()
        # Only 2 candidates: index 0 (low fitness) and index 1 (high fitness)
        results = [
            ([0.0] * PythonGATrainer.GENOME_SIZE, CandidateMetrics(
                fitness=1.0, max_checkpoint=0, track_progress_pct=0.0,
                first_checkpoint_progress_pct=0.0, distance_to_first_checkpoint=0.0,
                checkpoints_cleared=0, next_checkpoint_index=1,
                checkpoint_leg_progress_pct=0.0, distance_to_next_checkpoint_pct=0.0,
                finish_frame=None, avg_speed=0.0, max_speed=0.0,
                progress_reward=0.0, speed_reward=0.0, checkpoint_reward=0.0,
                finish_reward=0.0, stability_reward=0.0, penalty_total=0.0,
                collision_cost=0.0, airborne_frames=0, off_track_frames=0,
                fall_events=0, min_y=0.0, reset_frames=0, stall_frames=0,
                hard_fail=False,
            )),
            ([1.0] * PythonGATrainer.GENOME_SIZE, CandidateMetrics(
                fitness=100.0, max_checkpoint=0, track_progress_pct=0.0,
                first_checkpoint_progress_pct=0.0, distance_to_first_checkpoint=0.0,
                checkpoints_cleared=0, next_checkpoint_index=1,
                checkpoint_leg_progress_pct=0.0, distance_to_next_checkpoint_pct=0.0,
                finish_frame=None, avg_speed=0.0, max_speed=0.0,
                progress_reward=0.0, speed_reward=0.0, checkpoint_reward=0.0,
                finish_reward=0.0, stability_reward=0.0, penalty_total=0.0,
                collision_cost=0.0, airborne_frames=0, off_track_frames=0,
                fall_events=0, min_y=0.0, reset_frames=0, stall_frames=0,
                hard_fail=False,
            )),
        ]
        # With exclude_index=1, should always pick index 0
        _, idx = t._tournament_select(results, k=3, exclude_index=1)
        self.assertEqual(idx, 0)


class TestCrossover(unittest.TestCase):
    def test_length(self):
        t = _make_trainer()
        a = [1.0] * PythonGATrainer.GENOME_SIZE
        b = [2.0] * PythonGATrainer.GENOME_SIZE
        child = t._crossover(a, b)
        self.assertEqual(len(child), PythonGATrainer.GENOME_SIZE)

    def test_values_from_parents(self):
        t = _make_trainer()
        a = [1.0] * PythonGATrainer.GENOME_SIZE
        b = [2.0] * PythonGATrainer.GENOME_SIZE
        child = t._crossover(a, b)
        for v in child:
            self.assertIn(v, [1.0, 2.0])


class TestMutate(unittest.TestCase):
    def test_no_mutation(self):
        t = _make_trainer()
        g = [0.5] * PythonGATrainer.GENOME_SIZE
        original = list(g)
        t._mutate(g, 0.0, 0.5)
        self.assertEqual(g, original)

    def test_full_mutation(self):
        t = _make_trainer()
        g = [0.5] * PythonGATrainer.GENOME_SIZE
        t._mutate(g, 1.0, 0.5)
        changed = sum(1 for a, b in zip(g, [0.5] * PythonGATrainer.GENOME_SIZE) if a != b)
        self.assertGreater(changed, 0)

    def test_clamping(self):
        t = _make_trainer()
        g = [PythonGATrainer.GENE_CLAMP] * PythonGATrainer.GENOME_SIZE
        t._mutate(g, 1.0, 10.0)
        for v in g:
            self.assertGreaterEqual(v, -PythonGATrainer.GENE_CLAMP)
            self.assertLessEqual(v, PythonGATrainer.GENE_CLAMP)


class TestPolicyControls(unittest.TestCase):
    def test_output_structure(self):
        genome = [0.0] * PythonGATrainer.GENOME_SIZE
        features = [0.0] * PythonGATrainer.FEATURE_COUNT
        controls = PythonGATrainer._policy_controls(genome, features)
        self.assertIn("up", controls)
        self.assertIn("right", controls)
        self.assertIn("down", controls)
        self.assertIn("left", controls)
        self.assertIn("reset", controls)
        for v in controls.values():
            self.assertIsInstance(v, bool)

    def test_bias_drives_up(self):
        """A genome with positive bias for 'up' output should produce up=True."""
        genome = [0.0] * PythonGATrainer.GENOME_SIZE
        # Bias for output 0 (up) is at index FEATURE_COUNT = 12
        genome[PythonGATrainer.FEATURE_COUNT] = 1.0  # positive bias -> up
        features = [0.0] * PythonGATrainer.FEATURE_COUNT
        controls = PythonGATrainer._policy_controls(genome, features)
        self.assertTrue(controls["up"])


class TestGenerateWaypoints(unittest.TestCase):
    def test_deterministic(self):
        t = _make_trainer()
        wp1 = t._generate_waypoints("summer1")
        wp2 = t._generate_waypoints("summer1")
        self.assertEqual(wp1, wp2)

    def test_different_tracks(self):
        t = _make_trainer()
        wp1 = t._generate_waypoints("summer1")
        wp2 = t._generate_waypoints("winter1")
        self.assertNotEqual(wp1, wp2)

    def test_length(self):
        t = _make_trainer()
        wp = t._generate_waypoints("summer1")
        self.assertEqual(len(wp), 120)


class TestEvaluate(unittest.TestCase):
    def test_returns_metrics(self):
        t = _make_trainer()
        waypoints = t._generate_waypoints("summer1")
        genome = t._random_genome()
        metrics = t._evaluate(genome, waypoints)
        self.assertIsInstance(metrics, CandidateMetrics)
        self.assertTrue(math.isfinite(metrics.fitness))

    def test_better_genome_has_higher_fitness(self):
        """A genome that does nothing should score better than one that only resets."""
        t = _make_trainer()
        waypoints = t._generate_waypoints("summer1")

        # Zero genome: car sits idle, accumulates only stall penalty (24/frame).
        idle_genome = [0.0] * PythonGATrainer.GENOME_SIZE

        # Reset genome: car constantly resets, accumulates stall + reset penalty.
        reset_genome = [0.0] * PythonGATrainer.GENOME_SIZE
        stride = PythonGATrainer.STRIDE
        reset_genome[4 * stride + PythonGATrainer.FEATURE_COUNT] = 3.0  # reset bias

        idle_metrics = t._evaluate(idle_genome, waypoints)
        reset_metrics = t._evaluate(reset_genome, waypoints)
        self.assertGreater(idle_metrics.fitness, reset_metrics.fitness)

    def test_checkpoint_progress(self):
        t = _make_trainer()
        waypoints = t._generate_waypoints("summer1")
        genome = t._random_genome()
        metrics = t._evaluate(genome, waypoints)
        self.assertGreaterEqual(metrics.max_checkpoint, 0)
        self.assertGreaterEqual(metrics.track_progress_pct, 0.0)
        self.assertLessEqual(metrics.track_progress_pct, 100.0)


class TestSyntheticTraining(unittest.TestCase):
    def test_training_completes(self):
        """Run a short synthetic training and verify it completes."""
        update_q: queue.Queue = queue.Queue()
        log_q: queue.Queue = queue.Queue()
        stop = threading.Event()

        trainer = PythonGATrainer(
            track="summer1",
            config=GAConfig(population=6, generations=2, real_mode=False),
            resume_snapshot=None,
            update_queue=update_q,
            log_queue=log_q,
            stop_event=stop,
        )
        trainer.start()
        trainer.join(timeout=30.0)
        self.assertFalse(trainer.is_alive(), "Trainer did not finish in time")

        # Collect updates
        updates = []
        while not update_q.empty():
            updates.append(update_q.get_nowait())
        self.assertGreater(len(updates), 0)

        # Should have a 'finished' update
        final_kinds = [u.kind for u in updates]
        self.assertIn("finished", final_kinds)

        # Best genome should exist
        finished = [u for u in updates if u.kind == "finished"][0]
        self.assertIsNotNone(finished.best)
        self.assertEqual(len(finished.best.genome), PythonGATrainer.GENOME_SIZE)

    def test_fitness_improves_over_generations(self):
        """Over multiple generations, the best fitness should generally improve or stay stable."""
        update_q: queue.Queue = queue.Queue()
        log_q: queue.Queue = queue.Queue()
        stop = threading.Event()

        trainer = PythonGATrainer(
            track="summer1",
            config=GAConfig(population=12, generations=5, real_mode=False),
            resume_snapshot=None,
            update_queue=update_q,
            log_queue=log_q,
            stop_event=stop,
        )
        trainer.start()
        trainer.join(timeout=60.0)
        self.assertFalse(trainer.is_alive())

        gen_updates = []
        while not update_q.empty():
            u = update_q.get_nowait()
            if u.kind == "generation":
                gen_updates.append(u)

        self.assertGreater(len(gen_updates), 0)
        # Best fitness should be non-negative for at least some generations
        best_fitnesses = [u.best.metrics.fitness for u in gen_updates if u.best]
        self.assertGreater(len(best_fitnesses), 0)
        # Last best should be >= first best (GA should not regress with elitism)
        self.assertGreaterEqual(best_fitnesses[-1], best_fitnesses[0])


class TestRealModeParallelTraining(unittest.TestCase):
    def test_parallel_pool_uses_multiple_evaluators(self):
        update_q: queue.Queue = queue.Queue()
        log_q: queue.Queue = queue.Queue()
        stop = threading.Event()

        calls = [0, 0]
        call_lock = threading.Lock()

        def make_eval(slot: int, fitness_base: float):
            def _eval(genome, _cfg, _stop_event):
                time.sleep(0.01)
                with call_lock:
                    calls[slot] += 1
                return _make_metrics(fitness=fitness_base + float(sum(genome[:3])))

            return _eval

        trainer = PythonGATrainer(
            track="summer1",
            config=GAConfig(population=8, generations=1, real_mode=True, eval_seconds=1.0, time_scale=30.0),
            resume_snapshot=None,
            update_queue=update_q,
            log_queue=log_q,
            stop_event=stop,
            live_evaluator_pool=[make_eval(0, 10.0), make_eval(1, 20.0)],
        )
        trainer.start()
        trainer.join(timeout=30.0)
        self.assertFalse(trainer.is_alive(), "Trainer did not finish in time")
        self.assertEqual(sum(calls), 8)
        self.assertGreater(calls[0], 0)
        self.assertGreater(calls[1], 0)

        updates = []
        while not update_q.empty():
            updates.append(update_q.get_nowait())
        self.assertTrue(any(u.kind == "finished" for u in updates))

        logs = []
        while not log_q.empty():
            logs.append(str(log_q.get_nowait()))
        self.assertTrue(any("parallel evaluation enabled" in line.lower() for line in logs))


if __name__ == "__main__":
    unittest.main()
