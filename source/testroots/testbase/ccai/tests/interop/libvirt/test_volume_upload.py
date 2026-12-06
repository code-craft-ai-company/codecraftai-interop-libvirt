"""
    .. module:: test_volume_upload
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests for ``VolumesGroup.upload_volume`` (W10, delivering
               the provisioning libvirt venue's NoCloud seed ISO, MYT-084).

    No hypervisor is reachable here.  :class:`MockVirshRunner` emulates the
    ``virsh vol-upload`` command and the host helpers upload_volume uses to
    stage the payload (``mktemp``, ``sh -c 'base64 -d >> "$1"'`` per chunk,
    or one ``sh -c 'cat > "$1"'`` / ``sh -c 'base64 -d > "$1"'`` on stdin
    when the runner declares ``private_stdin`` (W11), ``wc -c``, ``rm -f``),
    and records every argv and stdin that would go on the wire.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import base64
import inspect

from typing import List, Optional

from ccai.errors.exceptions import SkipError
from ccai.interfaces.icommandrunner import RunnerCapabilities

from ccai.interop.libvirt.apigroups.volumesgroup import UPLOAD_CHUNK_BYTES
from ccai.interop.libvirt.aspectslibvirt import AspectsNative
from ccai.interop.libvirt.connection.libvirtconnectioncredential import (
    LibvirtConnectionCredential
)
from ccai.interop.libvirt.exceptions.libvirtoperationerror import (
    LibvirtOperationError
)
from ccai.interop.libvirt.libvirtclient import LibvirtClient
from ccai.interop.libvirt.specs.libvirtvolumespec import LibvirtVolumeSpec

from .mockvirshrunner import MockVirshRunner


ASPECTS = AspectsNative(completion_interval=0.01, completion_timeout=0.2,
                        retry_interval=0.01, max_attempts=2)

SECRET_MARKER = b"SECRET-VPN-AUTHKEY-0123456789"


def _client(runner: MockVirshRunner) -> LibvirtClient:
    rtnval = LibvirtClient(
        credential=LibvirtConnectionCredential(uri="qemu:///system"),
        runner=runner)
    return rtnval


def _add_pool(runner: MockVirshRunner) -> MockVirshRunner:
    runner.pools["cloudinit"] = {"uuid": "6f1c2a3e-0000-4000-8000-00000000c1d0",
                                 "active": True, "autostart": False,
                                 "xml": "<pool type='dir'/>",
                                 "volumes": {}}
    return runner


def _runner_with_pool() -> MockVirshRunner:
    rtnval = _add_pool(MockVirshRunner())
    return rtnval


def _command(argv: List[str]) -> str:
    work = list(argv)
    if len(work) > 0 and work[0].endswith("virsh"):
        work = work[1:]
    if len(work) >= 2 and work[0] == "--connect":
        work = work[2:]
    rtnval = work[0] if len(work) > 0 else ""
    return rtnval


def _commands(runner: MockVirshRunner) -> List[str]:
    rtnval = [_command(argv) for argv in runner.calls]
    return rtnval


def _seed_image(size: int) -> bytes:
    body = bytes(range(256)) * (size // 256 + 1)
    rtnval = (SECRET_MARKER + body)[:size]
    return rtnval


def test_upload_volume_creates_missing_raw_volume_at_content_size():
    runner = _runner_with_pool()
    client = _client(runner)
    image = _seed_image(55296)

    record = client.volumes.upload_volume(
        pool_name="cloudinit", name="seed-a.iso", content=image,
        aspects=ASPECTS)

    created = runner.pools["cloudinit"]["volumes"]["seed-a.iso"]
    assert created["format"] == "raw"
    assert created["capacity"] == len(image)
    assert record.volume_format == "raw"
    assert record.capacity_bytes == len(image)
    return


def test_upload_volume_writes_the_exact_bytes():
    runner = _runner_with_pool()
    client = _client(runner)
    image = _seed_image(55296)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_sends_vol_upload_with_pool_name_and_staged_file():
    runner = _runner_with_pool()
    client = _client(runner)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=_seed_image(4096), aspects=ASPECTS)

    uploads = [argv for argv in runner.calls
               if _command(argv) == "vol-upload"]
    assert len(uploads) == 1
    tail = uploads[0][uploads[0].index("vol-upload"):]
    assert tail[:4] == ["vol-upload", "--pool", "cloudinit", "seed-a.iso"]
    assert tail[4].startswith("/tmp/ccai-libvirt-upload.")
    return


def test_upload_volume_into_volume_created_by_consumer_does_not_recreate():
    # The provisioning venue calls create_volume(raw, len(image)) and then
    # upload_volume into it (lvapplystages._build_seed_iso).
    runner = _runner_with_pool()
    client = _client(runner)
    image = _seed_image(55296)
    client.volumes.create_volume(
        pool_name="cloudinit",
        spec=LibvirtVolumeSpec(name="seed-a.iso", capacity_bytes=len(image),
                               volume_format="raw"),
        aspects=ASPECTS)
    runner.calls.clear()

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    assert "vol-create" not in _commands(runner)
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_refuses_existing_qcow2_volume():
    runner = _runner_with_pool()
    client = _client(runner)
    client.volumes.create_volume(
        pool_name="cloudinit",
        spec=LibvirtVolumeSpec(name="disk.qcow2", capacity_bytes=1 << 20,
                               volume_format="qcow2"),
        aspects=ASPECTS)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="disk.qcow2",
                                     content=_seed_image(4096),
                                     aspects=ASPECTS)

    assert "not a raw volume" in str(caught.value)
    assert "vol-upload" not in _commands(runner)
    return


def test_upload_volume_refuses_existing_volume_smaller_than_content():
    runner = _runner_with_pool()
    client = _client(runner)
    client.volumes.create_volume(
        pool_name="cloudinit",
        spec=LibvirtVolumeSpec(name="seed-a.iso", capacity_bytes=1024,
                               volume_format="raw"),
        aspects=ASPECTS)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(4096),
                                     aspects=ASPECTS)

    assert "smaller than the content" in str(caught.value)
    assert "vol-upload" not in _commands(runner)
    return


def test_upload_volume_missing_pool_raises():
    runner = MockVirshRunner()
    client = _client(runner)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="nopool", name="seed-a.iso",
                                     content=b"x", aspects=ASPECTS)

    assert "storage pool was not found" in str(caught.value)
    return


def test_upload_volume_rejects_empty_content():
    client = _client(_runner_with_pool())

    with testbase.raises(ValueError):
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso", content=b"",
                                     aspects=ASPECTS)
    return


def test_upload_volume_rejects_text_content():
    client = _client(_runner_with_pool())

    with testbase.raises(TypeError):
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso", content="text",
                                     aspects=ASPECTS)
    return


def test_upload_volume_chunks_large_content_and_preserves_binary():
    runner = _runner_with_pool()
    client = _client(runner)
    image = _seed_image(3 * UPLOAD_CHUNK_BYTES + 17)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    stage_stdins = [stdin for argv, stdin in zip(runner.calls, runner.stdins)
                    if _command(argv) == "sh"]
    assert len(stage_stdins) == 4
    for stdin in stage_stdins:
        assert len(base64.b64decode(stdin)) <= UPLOAD_CHUNK_BYTES
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_content_never_in_argv_or_plain_stdin():
    runner = _runner_with_pool()
    client = _client(runner)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=_seed_image(8192), aspects=ASPECTS)

    marker = SECRET_MARKER.decode("ascii")
    for argv in runner.calls:
        assert all(marker not in arg for arg in argv), argv
    for stdin in runner.stdins:
        assert stdin is None or marker not in stdin
    return


def test_upload_volume_removes_staged_file_after_success():
    runner = _runner_with_pool()
    client = _client(runner)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=_seed_image(8192), aspects=ASPECTS)

    assert runner.host_files == {}
    assert "rm" in _commands(runner)
    return


def test_upload_volume_removes_staged_file_when_vol_upload_fails():
    runner = _runner_with_pool()
    runner.fail_commands["vol-upload"] = "cannot upload: permission denied"
    client = _client(runner)

    with testbase.raises(LibvirtOperationError):
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(8192),
                                     aspects=ASPECTS)

    assert runner.host_files == {}
    return


def test_upload_volume_failure_message_does_not_carry_content():
    runner = _runner_with_pool()
    runner.fail_commands["vol-upload"] = "cannot upload: permission denied"
    client = _client(runner)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(8192),
                                     aspects=ASPECTS)

    assert SECRET_MARKER.decode("ascii") not in str(caught.value)
    assert base64.b64encode(SECRET_MARKER[:24]).decode("ascii") \
        not in str(caught.value)
    return


def test_upload_volume_staged_size_mismatch_raises_and_cleans_up():

    class _TruncatingRunner(MockVirshRunner):
        def _cmd_wc(self, args, stdin):
            rtnval = self._ok("1 {}\n".format(args[-1]))
            return rtnval

    runner = _TruncatingRunner()
    _add_pool(runner)
    client = _client(runner)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(8192),
                                     aspects=ASPECTS)

    assert "wrong size" in str(caught.value)
    assert "vol-upload" not in _commands(runner)
    assert runner.host_files == {}
    return


def test_upload_volume_reports_staged_file_left_behind():
    runner = _runner_with_pool()
    runner.fail_commands["rm"] = "rm: cannot remove: Read-only file system"
    client = _client(runner)

    with testbase.raises(LibvirtOperationError) as caught:
        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(8192),
                                     aspects=ASPECTS)

    assert "could not be removed" in str(caught.value)
    assert "/tmp/ccai-libvirt-upload." in str(caught.value)
    return


def test_upload_volume_bounds_every_command_by_connection_timeout():

    class _TimeoutRecordingRunner(MockVirshRunner):
        def __init__(self) -> None:
            super().__init__()
            self.timeouts: List[Optional[float]] = []
            return

        def run(self, args, **kwargs):
            self.timeouts.append(kwargs.get("timeout", None))
            rtnval = super().run(args, **kwargs)
            return rtnval

    runner = _TimeoutRecordingRunner()
    _add_pool(runner)
    client = _client(runner)
    aspects = AspectsNative(completion_interval=0.01, completion_timeout=0.2,
                            retry_interval=0.01, max_attempts=1,
                            connection_timeout=9.0)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=_seed_image(4096), aspects=aspects)

    assert len(runner.timeouts) > 0
    assert all(t == 9.0 for t in runner.timeouts), runner.timeouts
    return


def test_upload_volume_retries_connection_failure_within_aspects_budget():
    runner = _runner_with_pool()
    client = _client(runner)
    image = _seed_image(4096)
    # The first call (pool-info) fails as a connection failure; the
    # aspects budget (max_attempts=2) allows one more attempt.
    runner.fail_next_n = 1

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_matches_provisioning_consumer_probe():
    # codecraftai-provisioning lvapplystages.client_can_upload_volumes
    # probes getattr(client.volumes, "upload_volume") and calls it with
    # pool_name=, name=, content=, aspects= keywords.
    client = _client(_runner_with_pool())
    upload = getattr(getattr(client, "volumes", None), "upload_volume", None)

    assert upload is not None and callable(upload)
    parameters = inspect.signature(upload).parameters
    for keyword in ("pool_name", "name", "content", "aspects"):
        assert parameters[keyword].kind == inspect.Parameter.KEYWORD_ONLY
    return


# ------------------------------------------------------------------
# W11: private_stdin / binary_stdin runners (foundations 1.4.0)
# ------------------------------------------------------------------


class _PrivateTextStdinRunner(MockVirshRunner):
    capabilities = RunnerCapabilities(private_stdin=True)


class _PrivateBinaryStdinRunner(MockVirshRunner):
    capabilities = RunnerCapabilities(private_stdin=True, binary_stdin=True)


class _BinaryOnlyStdinRunner(MockVirshRunner):
    # binary_stdin without private_stdin: stdin may still travel on a
    # remote command line, so the chunk path must be kept.
    capabilities = RunnerCapabilities(binary_stdin=True)


class _UntypedCapabilitiesRunner(MockVirshRunner):
    # Not a RunnerCapabilities: runner_capabilities() reports no flags.
    capabilities = {"private_stdin": True, "binary_stdin": True}


def _stage_calls(runner: MockVirshRunner) -> List[tuple]:
    rtnval = [(argv, stdin) for argv, stdin in zip(runner.calls,
                                                     runner.stdins)
              if _command(argv) == "sh"]
    return rtnval


def _stdin_runner_classes() -> List[type]:
    rtnval = [_PrivateTextStdinRunner, _PrivateBinaryStdinRunner]
    return rtnval


def test_upload_volume_private_binary_stdin_sends_raw_bytes_in_one_call():
    runner = _add_pool(_PrivateBinaryStdinRunner())
    client = _client(runner)
    image = _seed_image(3 * UPLOAD_CHUNK_BYTES + 17)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    stages = _stage_calls(runner)
    assert len(stages) == 1
    argv, stdin = stages[0]
    assert argv[:3] == ["sh", "-c", 'cat > "$1"']
    assert argv[3] == "sh"
    assert argv[4].startswith("/tmp/ccai-libvirt-upload.")
    assert isinstance(stdin, bytes) and stdin == image
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_private_text_stdin_sends_base64_in_one_call():
    runner = _add_pool(_PrivateTextStdinRunner())
    client = _client(runner)
    image = _seed_image(3 * UPLOAD_CHUNK_BYTES + 17)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    stages = _stage_calls(runner)
    assert len(stages) == 1
    argv, stdin = stages[0]
    assert argv[:3] == ["sh", "-c", 'base64 -d > "$1"']
    assert isinstance(stdin, str)
    assert base64.b64decode(stdin) == image
    assert all(not isinstance(nxt, bytes) for nxt in runner.stdins)
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_binary_stdin_without_private_stdin_keeps_chunks():
    runner = _add_pool(_BinaryOnlyStdinRunner())
    client = _client(runner)
    image = _seed_image(3 * UPLOAD_CHUNK_BYTES + 17)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    stages = _stage_calls(runner)
    assert len(stages) == 4
    for argv, stdin in stages:
        assert argv[:3] == ["sh", "-c", 'base64 -d >> "$1"']
        assert isinstance(stdin, str)
        assert len(base64.b64decode(stdin)) <= UPLOAD_CHUNK_BYTES
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_untyped_capabilities_keep_chunks():
    runner = _add_pool(_UntypedCapabilitiesRunner())
    client = _client(runner)
    image = _seed_image(UPLOAD_CHUNK_BYTES + 1)

    client.volumes.upload_volume(pool_name="cloudinit", name="seed-a.iso",
                                 content=image, aspects=ASPECTS)

    stages = _stage_calls(runner)
    assert len(stages) == 2
    assert all(argv[2] == 'base64 -d >> "$1"' for argv, _ in stages)
    assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"]["content"] \
        == image
    return


def test_upload_volume_stdin_path_content_never_in_argv_or_error():
    marker = SECRET_MARKER.decode("ascii")
    encoded_marker = base64.b64encode(SECRET_MARKER[:24]).decode("ascii")
    for runner_class in _stdin_runner_classes():
        runner = _add_pool(runner_class())
        runner.fail_commands["vol-upload"] = "cannot upload: denied"
        client = _client(runner)

        with testbase.raises(LibvirtOperationError) as caught:
            client.volumes.upload_volume(pool_name="cloudinit",
                                         name="seed-a.iso",
                                         content=_seed_image(8192),
                                         aspects=ASPECTS)

        for argv in runner.calls:
            assert all(marker not in arg for arg in argv), argv
            assert all(encoded_marker not in arg for arg in argv), argv
        assert marker not in str(caught.value)
        assert encoded_marker not in str(caught.value)
        assert marker not in repr(caught.value)
    return


def test_upload_volume_stdin_path_removes_staged_file_after_success():
    for runner_class in _stdin_runner_classes():
        runner = _add_pool(runner_class())
        client = _client(runner)

        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(8192),
                                     aspects=ASPECTS)

        assert runner.host_files == {}, runner_class.__name__
        assert "rm" in _commands(runner)
    return


def test_upload_volume_stdin_path_removes_staged_file_on_failures():
    for runner_class in _stdin_runner_classes():
        for failing in ("sh", "vol-upload"):
            runner = _add_pool(runner_class())
            runner.fail_commands[failing] = "write error: No space left"
            client = _client(runner)

            with testbase.raises(LibvirtOperationError):
                client.volumes.upload_volume(pool_name="cloudinit",
                                             name="seed-a.iso",
                                             content=_seed_image(8192),
                                             aspects=ASPECTS)

            assert runner.host_files == {}, (runner_class.__name__, failing)
            assert "rm" in _commands(runner)
    return


def test_upload_volume_stdin_path_still_checks_staged_size():
    for runner_class in _stdin_runner_classes():

        class _TruncatingRunner(runner_class):
            def _cmd_wc(self, args, stdin):
                rtnval = self._ok("1 {}\n".format(args[-1]))
                return rtnval

        runner = _add_pool(_TruncatingRunner())
        client = _client(runner)

        with testbase.raises(LibvirtOperationError) as caught:
            client.volumes.upload_volume(pool_name="cloudinit",
                                         name="seed-a.iso",
                                         content=_seed_image(8192),
                                         aspects=ASPECTS)

        assert "wrong size" in str(caught.value)
        assert "vol-upload" not in _commands(runner)
        assert runner.host_files == {}
    return


def test_upload_volume_stdin_path_bounds_every_command_by_timeout():
    for runner_class in _stdin_runner_classes():

        class _TimeoutRecordingRunner(runner_class):
            def __init__(self) -> None:
                super().__init__()
                self.timeouts: List[Optional[float]] = []
                return

            def run(self, args, **kwargs):
                self.timeouts.append(kwargs.get("timeout", None))
                rtnval = super().run(args, **kwargs)
                return rtnval

        runner = _add_pool(_TimeoutRecordingRunner())
        client = _client(runner)
        aspects = AspectsNative(completion_interval=0.01,
                                completion_timeout=0.2,
                                retry_interval=0.01, max_attempts=1,
                                connection_timeout=9.0)

        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso",
                                     content=_seed_image(4096),
                                     aspects=aspects)

        assert len(runner.timeouts) > 0
        assert all(t == 9.0 for t in runner.timeouts), runner.timeouts
    return


def test_upload_volume_stdin_path_retries_connection_failure():
    for runner_class in _stdin_runner_classes():
        runner = _add_pool(runner_class())
        client = _client(runner)
        image = _seed_image(4096)
        runner.fail_next_n = 1

        client.volumes.upload_volume(pool_name="cloudinit",
                                     name="seed-a.iso", content=image,
                                     aspects=ASPECTS)

        assert runner.pools["cloudinit"]["volumes"]["seed-a.iso"][
            "content"] == image
    return


def test_manager_reports_runner_capabilities():
    declared = _client(_PrivateBinaryStdinRunner())
    plain = _client(MockVirshRunner())
    untyped = _client(_UntypedCapabilitiesRunner())

    caps = declared.volumes._connection_manager.runner_capabilities
    assert caps.private_stdin is True and caps.binary_stdin is True
    assert plain.volumes._connection_manager.runner_capabilities \
        == RunnerCapabilities()
    assert untyped.volumes._connection_manager.runner_capabilities \
        == RunnerCapabilities()
    return


def test_upload_volume_on_real_libvirt_host():
    raise SkipError("Needs a reachable libvirt host with a dir pool; "
                    "upload a NoCloud seed with upload_volume, attach it "
                    "as a cdrom and check cloud-init reads it.")


def test_upload_volume_over_private_stdin_runner_on_real_host():
    raise SkipError("Needs a reachable libvirt host and a runner that "
                    "declares private_stdin (and binary_stdin): upload a "
                    "seed with upload_volume and check vol-download returns "
                    "identical bytes and no chunk appears in the host's "
                    "process list.")
