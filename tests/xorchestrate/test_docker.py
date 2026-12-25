"""Host deployment and recovery boundaries against a Docker CLI double."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.xorchestrate import docker


class DockerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.session = root / "state"
        self.work = root / "repo with spaces"
        self.session.mkdir(mode=0o700)
        self.work.mkdir()
        self.identity = str(uuid4())
        self.template = {"orchestration_id": "review-42", "actor": "controller",
                         "mercure": {"hub": "https://example.test/hub", "topic": "https://example.test/review-42"},
                         "runtime": {"sessions": {"agent": {"options": {"pass_env": ["MY_PROVIDER"]}}}}}
        self.enterContext(patch.dict(os.environ, XORGATE_XO_AGENT_ENV="MY_PROVIDER", MY_PROVIDER="secret-provider"))

    def deploy(self):
        docker.provision(self.session, self.identity, self.work, "trusted", self.template, "publish-token", "read-token")

    def test_launch_exposes_only_private_mount_and_loopback_port_and_keeps_storage_on_removal(self):
        self.deploy()
        setup = json.loads((self.session / "setup.json").read_text())
        self.assertEqual("https://example.test/" + self.identity, setup["mercure"]["topic"])
        self.assertEqual("postgres", setup["runtime"]["store"]["adapter"])
        secrets = self.session / "secrets.json"
        self.assertEqual(0, secrets.stat().st_mode & 0o077)
        with patch.object(docker, "_owned", side_effect=[None, None, None, "volume", None, "owned",
                                                         "owned", "database"]), \
                patch.object(docker, "_running", return_value=True), \
                patch.object(docker, "_docker", side_effect=lambda *args, **kw:
                             "127.0.0.1:31111" if args[0] == "port" else "created") as cli:
            self.assertEqual("http://127.0.0.1:31111", docker.start(self.session))
            docker.remove(self.session)
        calls = [call.args for call in cli.call_args_list]
        worker = next(call for call in calls if "--publish" in call)
        self.assertIn("127.0.0.1::8080", worker)
        self.assertIn(f"type=bind,src={self.work},dst=/workspace", worker)
        self.assertIn(f"type=bind,src={self.session}/setup.json,dst=/run/xo/setup.json,readonly", worker)
        self.assertIn("MY_PROVIDER", worker)
        for value in [*json.loads(secrets.read_text()).values(), "secret-provider"]:
            self.assertNotIn(value, str(calls) + str(setup))
        self.assertEqual([("rm", "owned")], [call for call in calls if "rm" in call])
        with patch.object(docker, "_owned", return_value=None), self.assertRaisesRegex(RuntimeError, "volume"):
            docker.start(self.session)

    def test_forced_removal_refuses_foreign_container_even_with_expected_name(self):
        self.deploy()
        name = "xg-" + self.identity.replace("-", "")
        def foreign(*args):
            if args[:2] == ("container", "ls"):
                return name
            if args[:2] == ("container", "inspect"):
                return "foreign-label foreign-id"
            self.fail(f"Unexpected command against foreign resources: {args[0]}")

        with patch.object(docker, "_docker", side_effect=foreign), self.assertRaisesRegex(RuntimeError, "foreign"):
            docker.remove(self.session, force=True)

    def test_rejects_shared_checkout_and_injected_deployment_credentials(self):
        with self.assertRaises(ValueError):
            docker.provision(self.session, self.identity, self.session.parent, "image", self.template, "a", "b")
        self.template["runtime"]["sessions"]["agent"]["options"]["pass_env"].append("XORCHESTRATE_HTTP_TOKEN")
        with self.assertRaises(ValueError):
            self.deploy()
        self.assertEqual([], list(self.session.iterdir()))

    def test_replace_only_exited_worker_and_keep_existing_store(self):
        self.deploy()
        with patch.object(docker, "_owned", side_effect=["old", "old", None, "database", "volume",
                                                        "network", "new"]), \
                patch.object(docker, "_running", side_effect=[True, False, True, True]), \
                patch.object(docker, "_docker", side_effect=lambda *args, **kw:
                             "127.0.0.1:32222" if args[0] == "port" else "created") as cli:
            with self.assertRaisesRegex(RuntimeError, "running worker"):
                docker.replace(self.session)
            cli.assert_not_called()
            self.assertEqual("http://127.0.0.1:32222", docker.replace(self.session))
        calls = [call.args for call in cli.call_args_list]
        self.assertEqual([("rm", "old")], [call for call in calls if call[0] in {"rm", "stop", "volume"}])
        self.assertEqual(1, sum(call[0] == "run" for call in calls))
