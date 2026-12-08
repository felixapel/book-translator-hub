"""ADR-023: operator selection of the versioned bt-admin image ABI."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from btctl_compose import ComposeInstaller, InstallError, _require_runtime_engine
from btctl_docker import DockerCLI, runtime_image_contract
from btctl_hub import HubInstaller
from btctl_reconfigure import ProviderReconfigurer

IMAGE = "local/book-translator-hub:2.5.3-abcdef012345"
IMAGE_ID = "sha256:" + "a" * 64
DATA = Path("/srv/book-translator-hub/data")
LABELS = {
    "io.book-translator.engine": "python",
    "io.book-translator.admin-abi": "1",
}


def completed(stdout=""):
    return mock.Mock(returncode=0, stdout=stdout, stderr="")


def inspected(payload):
    return completed(json.dumps([payload]))


def image_payload(labels, identifier=IMAGE_ID):
    return {"Id": identifier, "Config": {"Labels": labels}}


class RuntimeImageContractTests(unittest.TestCase):
    def test_unlabeled_images_are_legacy_python_without_an_admin_abi(self):
        self.assertEqual(runtime_image_contract(None), ("python", ()))
        self.assertEqual(runtime_image_contract({}), ("python", ()))
        self.assertEqual(
            runtime_image_contract({"io.book-translator.version": "2.1.4"}),
            ("python", ()),
        )

    def test_declared_engines_and_abi_lists_are_parsed_exactly(self):
        self.assertEqual(runtime_image_contract(LABELS), ("python", ("1",)))
        self.assertEqual(
            runtime_image_contract(
                {"io.book-translator.engine": "rust", "io.book-translator.admin-abi": "1 2"}
            ),
            ("rust", ("1", "2")),
        )

    def test_partial_unknown_or_malformed_contracts_are_rejected(self):
        for labels in (
            {"io.book-translator.engine": "python"},
            {"io.book-translator.admin-abi": "1"},
            {"io.book-translator.engine": "go", "io.book-translator.admin-abi": "1"},
            {"io.book-translator.engine": "Python", "io.book-translator.admin-abi": "1"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": ""},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "01"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "1,2"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "1  2"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": " 1"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "1 1"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "1\n"},
            {"io.book-translator.engine": "python", "io.book-translator.admin-abi": 1},
        ):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                runtime_image_contract(labels)


class AdminPathSelectionTests(unittest.TestCase):
    def docker_with(self, labels, *, container=None):
        docker = DockerCLI()
        responses = [inspected(image_payload(labels))]
        if container is not None:
            responses.append(inspected({"Id": "container-id", "Image": container}))
        with mock.patch("subprocess.run", side_effect=responses):
            docker.inspect_image(IMAGE)
            if container is not None:
                docker.inspect_container("book-translator-hub")
        return docker

    def run_operations(self, docker):
        """Every image ABI operation's argv, in declaration order."""
        calls = []

        def record(arguments, **kwargs):
            calls.append((arguments, kwargs["timeout"]))
            # Only inspect_hub_data_credentials reads stdout.
            return completed('{"cwa":true,"kavita":false}\n')

        with mock.patch("subprocess.run", side_effect=record), mock.patch(
            "btctl_docker.os.getgid", return_value=4242
        ):
            docker.prepare_data_directory(IMAGE, DATA)
            docker.prepare_hub_data_directory(IMAGE, DATA, ("cwa", "kavita"))
            docker.remove_hub_data_credentials(IMAGE, DATA, ("cwa", "kavita"))
            docker.inspect_hub_data_credentials(IMAGE, DATA, ("cwa", "kavita"))
            docker.verify_hub_data_directory(IMAGE, DATA, ("cwa", "kavita"))
            docker.remove_data_credential(IMAGE, DATA, "reader_session_key")
            docker.probe_image_version(IMAGE, "2.5.3")
            docker.probe_http("book-translator-hub", "http://127.0.0.1:8080/bt-api/ping")
            docker.probe_auth("book-translator-hub", "http://cwa:8083/ajax/emailstat")
            docker.probe_reader_auth("book-translator-hub", "cwa", "http://cwa:8083/")
            docker.probe_sqlite("book-translator-hub", "/app/data/cwa/translations.db")
            docker.probe_providers("book-translator-hub")
            docker.probe_hub_providers("book-translator-hub")
        return calls

    def test_inspected_admin_images_run_bt_admin_by_immutable_id(self):
        docker = self.docker_with(LABELS, container=IMAGE_ID)
        calls = self.run_operations(docker)
        expected = [
            (["docker", "run", "--rm", "--user", "0:0", "--entrypoint", "/app/bt-admin",
              "--mount", f"type=bind,src={DATA},dst=/data", IMAGE_ID,
              "1", "prepare-data", "/data", "101", "4242"], 60),
            (["docker", "run", "--rm", "--network", "none", "--user", "0:0",
              "--entrypoint", "/app/bt-admin", "--mount", f"type=bind,src={DATA},dst=/data",
              IMAGE_ID, "1", "prepare-hub-data", "/data", "101", "4242", "cwa", "kavita"], 60),
            (["docker", "run", "--rm", "--network", "none", "--user", "101:102",
              "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
              "--entrypoint", "/app/bt-admin", "--mount", f"type=bind,src={DATA},dst=/data",
              IMAGE_ID, "1", "remove-hub-keys", "/data", "cwa", "kavita"], 60),
            (["docker", "run", "--rm", "--network", "none", "--user", "101:102",
              "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
              "--entrypoint", "/app/bt-admin", "--mount",
              f"type=bind,src={DATA},dst=/data,readonly",
              IMAGE_ID, "1", "inspect-hub-keys", "/data", "101", "cwa", "kavita"], 60),
            (["docker", "run", "--rm", "--network", "none", "--user", "101:102",
              "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
              "--entrypoint", "/app/bt-admin", "--mount",
              f"type=bind,src={DATA},dst=/data,readonly",
              IMAGE_ID, "1", "verify-hub-data", "/data", "cwa", "kavita"], 60),
            (["docker", "run", "--rm", "--network", "none", "--user", "101:102",
              "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
              "--entrypoint", "/app/bt-admin", "--mount", f"type=bind,src={DATA},dst=/data",
              IMAGE_ID, "1", "remove-credential", "/data", "reader_session_key"], 30),
            (["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop",
              "ALL", "--security-opt", "no-new-privileges:true",
              "--entrypoint", "/app/bt-admin", IMAGE_ID, "1", "image-version", "2.5.3"], 30),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1", "probe-http",
              "http://127.0.0.1:8080/bt-api/ping"], 15),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1", "probe-auth",
              "http://cwa:8083/ajax/emailstat"], 15),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1",
              "probe-reader-auth", "cwa", "http://cwa:8083/"], 15),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1", "probe-sqlite",
              "/app/data/cwa/translations.db"], 30),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1",
              "probe-providers"], 120),
            (["docker", "exec", "book-translator-hub", "/app/bt-admin", "1",
              "probe-hub-providers"], 240),
        ]
        self.assertEqual(calls, expected)

    def test_unlabeled_or_uninspected_objects_keep_the_byte_identical_legacy_argv(self):
        legacy = self.run_operations(DockerCLI())
        self.assertTrue(all("/app/bt-admin" not in arguments for arguments, _ in legacy))
        self.assertEqual(self.run_operations(self.docker_with({}, container=IMAGE_ID)), legacy)
        # A rejected contract is never treated as an admin image.
        malformed = {"io.book-translator.engine": "python"}
        self.assertEqual(self.run_operations(self.docker_with(malformed)), legacy)

    def test_container_needs_its_exact_admin_image_to_have_been_inspected(self):
        other = "sha256:" + "b" * 64
        calls = self.run_operations(self.docker_with(LABELS, container=other))
        exec_calls = [arguments for arguments, _ in calls if arguments[1] == "exec"]
        self.assertTrue(exec_calls)
        self.assertTrue(all("/app/bt-admin" not in arguments for arguments in exec_calls))
        # Image operations still target the inspected immutable ID.
        self.assertIn(IMAGE_ID, calls[0][0])

    def test_reinspecting_a_tag_that_lost_its_contract_returns_to_legacy(self):
        docker = self.docker_with(LABELS)
        with mock.patch("subprocess.run", return_value=inspected(image_payload({}))):
            docker.inspect_image(IMAGE)
        self.assertEqual(self.run_operations(docker), self.run_operations(DockerCLI()))

    def test_a_rust_engine_image_also_selects_bt_admin(self):
        rust = {"io.book-translator.engine": "rust", "io.book-translator.admin-abi": "1"}
        calls = self.run_operations(self.docker_with(rust, container=IMAGE_ID))
        self.assertTrue(all("/app/bt-admin" in arguments for arguments, _ in calls))

    def test_an_image_without_abi_1_keeps_the_legacy_argv(self):
        future = {"io.book-translator.engine": "python", "io.book-translator.admin-abi": "2"}
        self.assertEqual(
            self.run_operations(self.docker_with(future, container=IMAGE_ID)),
            self.run_operations(DockerCLI()),
        )

    def test_missing_or_rebuilt_objects_must_be_inspected_again(self):
        legacy = self.run_operations(DockerCLI())
        docker = self.docker_with(LABELS, container=IMAGE_ID)
        missing = mock.Mock(
            returncode=1, stdout="", stderr="Error: No such container: book-translator-hub\n"
        )
        with mock.patch("subprocess.run", return_value=missing):
            self.assertIsNone(docker.inspect_container("book-translator-hub"))
        exec_calls = [a for a, _ in self.run_operations(docker) if a[1] == "exec"]
        self.assertEqual(exec_calls, [a for a, _ in legacy if a[1] == "exec"])

        rebuilt = self.docker_with(LABELS)
        archive = mock.Mock(returncode=0, stdout=b"tar", stderr=b"")
        with mock.patch("subprocess.run", side_effect=[archive, completed()]):
            rebuilt.build_image(
                Path("/srv/checkout"), IMAGE, {"io.book-translator.revision": "f" * 40}
            )
        run_calls = [a for a, _ in self.run_operations(rebuilt) if a[1] == "run"]
        self.assertEqual(run_calls, [a for a, _ in legacy if a[1] == "run"])

    def test_failure_on_the_admin_path_never_retries_the_legacy_argv(self):
        docker = self.docker_with(LABELS)
        failed = mock.Mock(returncode=3, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=failed) as run:
            with self.assertRaises(Exception):
                docker.probe_image_version(IMAGE, "2.5.3")
        self.assertEqual(run.call_count, 1)


class EngineGateTests(unittest.TestCase):
    def compose_config(self):
        identity = SimpleNamespace(version="2.5.3", sha="f" * 40)
        return SimpleNamespace(identity=identity, reader_type="kavita")

    def compose_image(self, extra):
        return image_payload({
            "io.book-translator.version": "2.5.3",
            "io.book-translator.revision": "f" * 40,
            **extra,
        })

    def test_python_and_legacy_images_pass_and_other_engines_are_refused(self):
        installer = ComposeInstaller(docker=None)
        config = self.compose_config()
        for extra in ({}, LABELS):
            self.assertEqual(
                installer._verify_image(config, self.compose_image(extra)), IMAGE_ID
            )
        rust = {"io.book-translator.engine": "rust", "io.book-translator.admin-abi": "1"}
        with self.assertRaisesRegex(InstallError, "engine is not supported"):
            installer._verify_image(config, self.compose_image(rust))
        with self.assertRaisesRegex(InstallError, "contract labels are invalid"):
            installer._verify_image(
                config, self.compose_image({"io.book-translator.engine": "python"})
            )

    def test_the_hub_installer_applies_the_same_engine_gate(self):
        labels = {
            "io.book-translator.version": "2.5.3",
            "io.book-translator.revision": "f" * 40,
            "io.book-translator.topology": "hub",
        }
        config = SimpleNamespace(
            image=IMAGE, identity=SimpleNamespace(version="2.5.3", sha="f" * 40)
        )
        for extra, error in (({}, None), (LABELS, None),
                             ({"io.book-translator.engine": "rust",
                               "io.book-translator.admin-abi": "1"}, "built hub image")):
            docker = SimpleNamespace(
                inspect_image=lambda _name, extra=extra: image_payload({**labels, **extra})
            )
            installer = HubInstaller(docker)
            with self.subTest(extra=extra):
                if error is None:
                    self.assertEqual(installer._verify_image(config), IMAGE_ID)
                else:
                    with self.assertRaisesRegex(InstallError, "engine is not supported"):
                        installer._verify_image(config)

    def test_reconfigure_refuses_a_non_python_engine(self):
        rust = {"io.book-translator.engine": "rust", "io.book-translator.admin-abi": "1"}
        reconfigurer = ProviderReconfigurer(
            SimpleNamespace(inspect_image=lambda _name: image_payload(rust))
        )
        container = {"Image": IMAGE_ID, "Config": {"Labels": {}}}
        with mock.patch("btctl_reconfigure._labels", return_value={}):
            with self.assertRaisesRegex(InstallError, "engine is not supported"):
                reconfigurer._verify_api(
                    SimpleNamespace(image=IMAGE), None,
                    SimpleNamespace(install_id="install"), container, {},
                )

    def test_the_gate_helper_reports_no_label_values(self):
        with self.assertRaises(InstallError) as caught:
            _require_runtime_engine(
                SimpleNamespace(), {"io.book-translator.engine": "secret-value"}, IMAGE_ID
            )
        self.assertNotIn("secret-value", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
