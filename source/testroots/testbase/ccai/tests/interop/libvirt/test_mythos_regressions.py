"""
    Regression tests for the Mythos 2026-12 findings (MYT-370, MYT-371,
    MYT-372, MYT-564, MYT-565).

    No hypervisor is reachable here; MockVirshRunner (and the subclasses
    below) model the documented virsh/libvirt behaviour each finding
    depends on (cited inline).
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import re

from typing import List
from xml.etree import ElementTree


from ccai.interop.libvirt.aspectslibvirt import AspectsNative
from ccai.interop.libvirt.connection.libvirtconnectioncredential import (
    LibvirtConnectionCredential
)
from ccai.interop.libvirt.exceptions.libvirtoperationerror import (
    LibvirtOperationError
)
from ccai.interop.libvirt.libvirtclient import LibvirtClient
from ccai.interop.libvirt.specs.libvirtdiskspec import LibvirtDiskSpec
from ccai.interop.libvirt.specs.libvirtdomainspec import LibvirtDomainSpec
from ccai.interop.libvirt.specs.libvirtnetworkspec import (
    LibvirtNetworkSpec
)
from ccai.interop.libvirt.specs.libvirtnicspec import LibvirtNicSpec
from ccai.interop.libvirt.specs.libvirtvolumespec import LibvirtVolumeSpec
from ccai.interop.libvirt.xml.domainxmlcomposer import DomainXmlComposer

from .mockvirshrunner import MockVirshRunner


ASPECTS = AspectsNative(completion_interval=0.01, completion_timeout=0.2,
                        retry_interval=0.01, max_attempts=2)


def _domain_spec(name: str) -> LibvirtDomainSpec:
    disk = LibvirtDiskSpec(source_path="/var/lib/libvirt/images/d.qcow2",
                           target_dev="vda")
    nic = LibvirtNicSpec(network_name="default")
    rtnval = LibvirtDomainSpec(name=name, disks=[disk], nics=[nic])
    return rtnval


def _client(runner: MockVirshRunner) -> LibvirtClient:
    rtnval = LibvirtClient(
        credential=LibvirtConnectionCredential(uri="qemu:///system"),
        runner=runner)
    return rtnval


def _subcommands(runner: MockVirshRunner) -> List[str]:
    out: List[str] = []
    for argv in runner.calls:
        work = list(argv)
        if len(work) > 0 and work[0].endswith("virsh"):
            work = work[1:]
        if len(work) >= 2 and work[0] == "--connect":
            work = work[2:]
        if len(work) > 0:
            out.append(work[0])
    return out


def _paused_domain(runner: MockVirshRunner, client: LibvirtClient) -> None:
    client.domains.define_domain(spec=_domain_spec("vm1"), aspects=ASPECTS)
    client.domains.create_domain(name="vm1", aspects=ASPECTS)
    client.domains.suspend_domain(name="vm1", aspects=ASPECTS)
    assert runner.domains["vm1"]["state"] == "paused"
    return


# MYT-370 -------------------------------------------------------------------

def test_myt370_destroy_domain_stops_a_paused_domain():
    runner = MockVirshRunner()
    client = _client(runner)
    _paused_domain(runner, client)

    client.domains.destroy_domain(name="vm1", aspects=ASPECTS)

    assert runner.domains["vm1"]["state"] == "shutoff", \
        _subcommands(runner)
    return


def test_myt370_undefine_domain_destroys_a_paused_domain_first():
    runner = MockVirshRunner()
    client = _client(runner)
    _paused_domain(runner, client)
    runner.calls.clear()

    client.domains.undefine_domain(name="vm1", aspects=ASPECTS)

    commands = _subcommands(runner)
    assert "destroy" in commands, commands
    assert commands.index("destroy") < commands.index("undefine")
    return


def test_myt370_create_domain_resumes_a_paused_domain():
    runner = MockVirshRunner()
    client = _client(runner)
    _paused_domain(runner, client)
    runner.calls.clear()

    client.domains.create_domain(name="vm1", aspects=ASPECTS)

    commands = _subcommands(runner)
    assert "resume" in commands and "start" not in commands, commands
    assert runner.domains["vm1"]["state"] == "running"
    return


def test_myt370_destroy_shutoff_domain_is_noop():
    runner = MockVirshRunner()
    client = _client(runner)
    client.domains.define_domain(spec=_domain_spec("vm1"), aspects=ASPECTS)
    runner.calls.clear()

    client.domains.destroy_domain(name="vm1", aspects=ASPECTS)

    assert "destroy" not in _subcommands(runner)
    return


# MYT-371 -------------------------------------------------------------------

def test_myt371_raw_volume_is_reported_as_raw():
    runner = MockVirshRunner()
    runner.pools["images"] = {
        "uuid": "pool-uuid", "active": True, "xml": "",
        "volumes": {"base.img": {"path": "/var/lib/libvirt/images/base.img",
                                 "capacity": 1024, "allocation": 1024,
                                 "format": "raw"}}}
    client = _client(runner)

    volumes = client.volumes.list_volumes(pool_name="images",
                                          aspects=ASPECTS)

    assert len(volumes) == 1
    assert volumes[0].volume_format == "raw", volumes[0]
    return


def test_myt371_created_qcow2_volume_is_reported_as_qcow2():
    runner = MockVirshRunner()
    runner.pools["images"] = {"uuid": "pool-uuid", "active": True,
                              "xml": "", "volumes": {}}
    client = _client(runner)
    spec = LibvirtVolumeSpec(name="disk.qcow2", capacity_bytes=1024,
                             volume_format="qcow2")

    volume = client.volumes.create_volume(pool_name="images", spec=spec,
                                          aspects=ASPECTS)

    assert volume.volume_format == "qcow2", volume
    return


def test_myt371_pool_type_is_read_from_pool_xml():
    runner = MockVirshRunner()
    runner.pools["lvm"] = {"uuid": "pool-uuid", "active": True,
                           "xml": "<pool type='logical'>\n"
                                  "  <name>lvm</name>\n</pool>\n",
                           "volumes": {}}
    client = _client(runner)

    pools = client.storage_pools.list_storage_pools(aspects=ASPECTS)

    assert [p.pool_type for p in pools] == ["logical"], pools
    return


def test_myt371_network_forward_mode_is_read_from_network_xml():
    runner = MockVirshRunner()
    client = _client(runner)
    client.networks.define_network(
        spec=LibvirtNetworkSpec(name="routed", forward_mode="route"),
        aspects=ASPECTS)
    client.networks.define_network(
        spec=LibvirtNetworkSpec(name="isolated", forward_mode="none"),
        aspects=ASPECTS)

    modes = {n.name: n.forward_mode
             for n in client.networks.list_networks(aspects=ASPECTS)}

    assert modes == {"routed": "route", "isolated": "none"}, modes
    return


# MYT-372 -------------------------------------------------------------------

class _TimeoutRecordingRunner(MockVirshRunner):

    def __init__(self) -> None:
        super().__init__()
        self.timeouts: List[tuple] = []
        return

    def run(self, args, **kwargs):
        self.timeouts.append((list(args), kwargs.get("timeout", None)))
        rtnval = super().run(args, **kwargs)
        return rtnval


def test_myt372_probe_passes_connection_timeout():
    runner = _TimeoutRecordingRunner()
    client = _client(runner)
    client.domains.define_domain(spec=_domain_spec("vm1"), aspects=ASPECTS)
    aspects = AspectsNative(completion_interval=0.01, completion_timeout=0.2,
                            retry_interval=0.01, max_attempts=2,
                            connection_timeout=7.0)
    runner.timeouts.clear()

    client.domains.get_domain_info(name="vm1", aspects=aspects)

    dominfo = [t for a, t in runner.timeouts if "dominfo" in a]
    assert len(dominfo) >= 1
    assert all(t == 7.0 for t in dominfo), runner.timeouts
    return


def test_myt372_timed_out_probe_raises_connection_error():

    class _HangingRunner(MockVirshRunner):
        def run(self, args, **kwargs):
            from ccai.interfaces.icommandrunner import RunResult
            self.calls.append(list(args))
            rtnval = RunResult(exit_code=None, stdout="", stderr="",
                               timed_out=True)
            return rtnval

    client = _client(_HangingRunner())
    aspects = AspectsNative(completion_interval=0.01, completion_timeout=0.2,
                            retry_interval=0.01, max_attempts=1,
                            connection_timeout=0.5)
    # run_with_retry reports the exhausted budget as LibvirtOperationError
    # carrying the probe's connection failure.
    with testbase.raises(LibvirtOperationError) as caught:
        client.domains.get_domain_info(name="vm1", aspects=aspects)
    assert "could not reach the hypervisor" in str(caught.value)
    return


# MYT-564 -------------------------------------------------------------------

class _LowerMacVirshRunner(MockVirshRunner):
    """
        libvirt formats every MAC in domain XML with "%02x:..." (lower case;
        libvirt src/util/virmacaddr.c virMacAddrFormat) and matches
        detach-device by MAC value, not text.
    """

    @staticmethod
    def _lower_macs(text: str) -> str:
        rtnval = re.sub(r"address=(['\"])([0-9A-Fa-f:]{17})\1",
                        lambda m: "address={0}{1}{0}".format(
                            m.group(1), m.group(2).lower()), text)
        return rtnval

    def _cmd_attach_device(self, args, stdin):
        text = self._lower_macs(stdin if stdin is not None else "")
        return super()._cmd_attach_device(args, text)

    def _cmd_detach_device(self, args, stdin):
        text = self._lower_macs(stdin if stdin is not None else "")
        return super()._cmd_detach_device(args, text)


def test_myt564_detach_nic_with_upper_case_mac_detaches():
    runner = _LowerMacVirshRunner()
    client = _client(runner)
    client.domains.define_domain(spec=_domain_spec("vm1"), aspects=ASPECTS)
    client.domains.attach_nic(
        domain_name="vm1",
        spec=LibvirtNicSpec(network_name="default",
                            mac_address="52:54:00:aa:bb:cc"),
        aspects=ASPECTS)

    client.domains.detach_nic(domain_name="vm1", mac="52:54:00:AA:BB:CC",
                              aspects=ASPECTS)

    assert runner.domains["vm1"]["attached"] == [], \
        runner.domains["vm1"]["attached"]
    return


def test_myt564_attach_nic_with_upper_case_mac_is_idempotent():
    runner = _LowerMacVirshRunner()
    client = _client(runner)
    client.domains.define_domain(spec=_domain_spec("vm1"), aspects=ASPECTS)
    nic = LibvirtNicSpec(network_name="default",
                         mac_address="52:54:00:AA:BB:CC")
    client.domains.attach_nic(domain_name="vm1", spec=nic, aspects=ASPECTS)

    client.domains.attach_nic(domain_name="vm1", spec=nic, aspects=ASPECTS)

    assert len(runner.domains["vm1"]["attached"]) == 1
    return


def test_myt564_mac_in_unrelated_element_is_not_an_interface():
    runner = MockVirshRunner()
    client = _client(runner)
    spec = _domain_spec("vm1")
    spec.metadata_xml = "<note address='52:54:00:aa:bb:cc'/>"
    client.domains.define_domain(spec=spec, aspects=ASPECTS)
    runner.calls.clear()

    client.domains.detach_nic(domain_name="vm1", mac="52:54:00:aa:bb:cc",
                              aspects=ASPECTS)

    assert "detach-device" not in _subcommands(runner)
    return


# MYT-565 -------------------------------------------------------------------

def test_myt565_composed_domain_enables_acpi():
    document = DomainXmlComposer().compose(spec=_domain_spec("vm1"))

    root = ElementTree.fromstring(document)

    assert root.find("./features/acpi") is not None, document
    return


def test_myt565_acpi_can_be_turned_off():
    spec = _domain_spec("vm1")
    spec.acpi = False
    document = DomainXmlComposer().compose(spec=spec)

    root = ElementTree.fromstring(document)

    assert root.find("./features") is None, document
    return
