import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "pi-cctv-server-update.py"
SPEC = importlib.util.spec_from_file_location("pi_cctv_server_update", MODULE_PATH)
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)


class ServerUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        (self.repo / "docker-compose.yml").write_text("services: {}\n")
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"project_dir": str(self.repo)}))
        self.request_id = "a" * 32
        (self.state / "request.json").write_text(json.dumps({"id": self.request_id, "action": "update"}))
        self.constants = patch.multiple(
            updater,
            STATE_DIR=self.state,
            CONFIG=self.config,
            REQUEST=self.state / "request.json",
            STATUS=self.state / "status.json",
            LOCK=self.root / "lock",
        )
        self.constants.start()

    def tearDown(self):
        self.constants.stop()
        self.tmp.cleanup()

    def test_update_uses_only_fast_forward_git_and_compose_commands(self):
        responses = [
            (0, ""), (0, "main"), (0, "Fetched"), (0, "a" * 40),
            (0, "b" * 40), (0, "__version__ = '0.1.1'"), (0, "__version__ = '0.1.2'"),
            (0, "Fast-forward"), (0, "Rebuilt"), (0, "b" * 12),
        ]
        with patch.object(updater, "run", side_effect=responses) as run, \
                patch.object(updater, "publish_software", return_value={"commit": "b" * 40}), \
                patch.object(updater, "mirror_relay", return_value=[]):
            self.assertEqual(updater.main(), 0)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(["git", "merge", "--ff-only", "origin/main"], commands)
        self.assertIn(["docker", "compose", "up", "-d", "--build"], commands)
        self.assertTrue(all(isinstance(command, list) for command in commands))
        self.assertFalse((self.state / "request.json").exists())
        status = json.loads((self.state / "status.json").read_text())
        self.assertEqual(status["state"], "succeeded")
        self.assertEqual(status["updated_commit"], "b" * 12)
        self.assertEqual((status["progress"], status["stage"]), (100, "Update complete"))

    def test_progress_is_reported_through_each_stage(self):
        seen = []
        real_write = updater.write_status
        def record(value):
            seen.append((value.get("progress"), value.get("stage")))
            real_write(value)
        responses = [
            (0, ""), (0, "main"), (0, "Fetched"), (0, "a" * 40),
            (0, "b" * 40), (0, "__version__ = '0.1.1'"), (0, "__version__ = '0.1.2'"),
            (0, "Fast-forward"), (0, "Rebuilt"), (0, "b" * 12),
        ]
        with patch.object(updater, "run", side_effect=responses), patch.object(updater, "write_status", side_effect=record), \
                patch.object(updater, "publish_software", return_value={"commit": "b" * 40}), \
                patch.object(updater, "mirror_relay", return_value=[]):
            self.assertEqual(updater.main(), 0)
        stages = [stage for _, stage in seen]
        for stage in ("Checking the server checkout", "Downloading the update", "Applying the update",
                      "Building server services", "Preparing software for the Pis", "Update complete"):
            self.assertIn(stage, stages)
        percents = [percent for percent, _ in seen if percent is not None]
        self.assertEqual(percents, sorted(percents), "the bar never moves backwards")

    def test_compose_build_output_moves_the_bar(self):
        status = {"progress": 0}
        updater.set_stage(status, "building")
        with patch.object(updater, "write_status") as write:
            progress = updater.ComposeProgress(status)
            for line in ["#1 [internal] load local bake definitions", "#5 [management 1/4] FROM python",
                         "#6 [management 2/4] RUN apt-get install ffmpeg"]:
                progress(line)
            self.assertEqual(status["progress"], 50, "two of four steps of the only service seen so far")
            for line in ["#7 [apt-cache 1/2] FROM debian", "#8 [management 4/4] COPY . .", "#9 [apt-cache 2/2] RUN true"]:
                progress(line)
            self.assertEqual(status["progress"], 80)
            progress(" Container pi-cctv-management-1  Recreated")
            self.assertEqual(status["stage"], "Restarting server services")
            self.assertEqual(status["progress"], 82)
            progress("#10 [management 1/4] FROM python")
            self.assertEqual(status["progress"], 82, "the bar never moves backwards")
        self.assertTrue(write.called)

    def test_streamed_commands_pass_each_line_on(self):
        import sys
        lines = []
        code, output = updater.run([sys.executable, "-c", "print('first'); print('second')"], on_line=lines.append)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["first", "second"])
        self.assertEqual(output, "first\nsecond")

    def test_update_follows_configured_release_branch_and_packages_pi_software(self):
        self.config.write_text(json.dumps({"project_dir": str(self.repo), "branch": "stable"}))
        responses = [
            (0, ""), (0, "stable"), (0, "Fetched"), (0, "a" * 40),
            (0, "b" * 40), (0, "__version__ = '0.1.1'"), (0, "__version__ = '0.1.2'"),
            (0, "Fast-forward"), (0, "Rebuilt"), (0, "b" * 12),
        ]
        with patch.object(updater, "run", side_effect=responses) as run, \
                patch.object(updater, "mirror_relay", return_value=[]), \
                patch.object(updater, "publish_software", return_value={"commit": "b" * 40}) as publish:
            self.assertEqual(updater.main(), 0)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(["git", "fetch", "--prune", "origin", "stable"], commands)
        self.assertIn(["git", "merge", "--ff-only", "origin/stable"], commands)
        publish.assert_called_once_with(self.repo.resolve())
        status = json.loads((self.state / "status.json").read_text())
        self.assertEqual(status["branch"], "stable")
        self.assertEqual(status["pi_software_commit"], "b" * 12)

    def test_refuses_checkout_on_a_different_branch(self):
        self.config.write_text(json.dumps({"project_dir": str(self.repo), "branch": "stable"}))
        with patch.object(updater, "run", side_effect=[(0, ""), (0, "main")]):
            self.assertEqual(updater.main(), 1)
        self.assertIn("stable branch", json.loads((self.state / "status.json").read_text())["error"])

    def test_reports_running_before_git_work_starts(self):
        def run(command, **kwargs):
            status = json.loads((self.state / "status.json").read_text())
            self.assertEqual(status["state"], "running")
            self.assertEqual(status["request_id"], self.request_id)
            return (0, " M README.md")

        with patch.object(updater, "run", side_effect=run):
            self.assertEqual(updater.main(), 1)
        self.assertEqual(json.loads((self.state / "status.json").read_text())["state"], "failed")

    def test_refuses_dirty_checkout_without_running_compose(self):
        with patch.object(updater, "run", side_effect=[(0, " M README.md")]) as run:
            self.assertEqual(updater.main(), 1)
        self.assertEqual(run.call_count, 1)
        status = json.loads((self.state / "status.json").read_text())
        self.assertEqual(status["state"], "failed")
        self.assertIn("local changes", status["error"])
