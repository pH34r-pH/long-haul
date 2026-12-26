from long_haul.discovery.windows import GenericWindowsDiscovery


class FixtureWindowsDiscovery(GenericWindowsDiscovery):
    def _powershell_json(self, expression: str) -> object:
        if "Win32_Processor" in expression:
            return {
                "Name": "AMD Ryzen 9 7900X 12-Core Processor",
                "NumberOfCores": 12,
                "NumberOfLogicalProcessors": 24,
            }
        if "Win32_PhysicalMemory" in expression:
            return {
                "DeviceLocator": "DIMMB2",
                "BankLabel": "P0 CHANNEL B",
                "Capacity": 25769803776,
                "ConfiguredClockSpeed": 5200,
            }
        if "Win32_DiskDrive" in expression:
            return [
                {
                    "Model": "Samsung SSD 980 PRO 2TB",
                    "FirmwareRevision": "5B2QGXA7",
                    "Size": 2000396321280,
                    "InterfaceType": "SCSI",
                },
                {
                    "Model": "Samsung SSD 850 EVO 500GB",
                    "FirmwareRevision": "EMT02B6Q",
                    "Size": 500105249280,
                    "InterfaceType": "IDE",
                },
            ]
        if "ComputeAccelerator" in expression:
            return {"devices": {"Name": "NPU Compute Accelerator Device", "Manufacturer": "AMD", "Status": "OK"}}
        if "Win32_VideoController" in expression:
            return {"adapters": [
                {"Name": "NVIDIA GeForce GTX 1070", "DriverVersion": "1", "PNPDeviceID": "PCI\\VEN_10DE&DEV_1B81"},
                {"Name": "AMD Radeon(TM) Graphics", "DriverVersion": "2", "PNPDeviceID": "PCI\\VEN_1002&DEV_164E"},
                {"Name": "Virtual Display", "DriverVersion": "3", "PNPDeviceID": "ROOT\\DISPLAY"},
            ]}
        raise AssertionError(expression)

    def _run(self, *command: str) -> str | None:
        assert command[0] == "nvidia-smi"
        return (
            "0, NVIDIA GeForce GTX 1070, 8192, 00000000:01:00.0, 580.88\n"
            "1, NVIDIA GeForce GTX 1070, 8192, 00000000:06:00.0, 580.88\n"
        )


def test_windows_discovery_preserves_observed_anchorage_asymmetry():
    vessel = FixtureWindowsDiscovery(
        "anchorage",
        "Anchorage",
        resource_prefix="ANC",
    ).discover()

    resources = {resource.id: resource for resource in vessel.resources}
    assert resources["ANC-C0"].model == "AMD Ryzen 9 7900X 12-Core Processor"
    assert resources["ANC-M0"].capacity_mib() == 24576
    assert resources["ANC-G0"].metadata["pci_bus_id"] == "00000000:01:00.0"
    assert resources["ANC-G1"].metadata["pci_bus_id"] == "00000000:06:00.0"
    assert resources["ANC-S0"].model == "Samsung SSD 980 PRO 2TB"
    assert resources["ANC-S1"].model == "Samsung SSD 850 EVO 500GB"

    gpu_links = [link for link in vessel.links if link.kind == "pcie"]
    assert {link.target for link in gpu_links} == {"ANC-G0", "ANC-G1"}
    assert {link.path for link in gpu_links} == {
        "00000000:01:00.0",
        "00000000:06:00.0",
    }
    assert all(link.measured for link in gpu_links)


def test_windows_discovery_lists_npus_and_other_graphics():
    vessel = FixtureWindowsDiscovery("desk", "Desk", resource_prefix="D").discover()

    resources = {resource.id: resource for resource in vessel.resources}
    assert resources["D-C0"].metadata["npu_probe"] == "found"
    assert resources["D-N0"].kind.value == "npu"
    assert resources["D-V0"].model == "AMD Radeon(TM) Graphics"
    assert "D-V1" not in resources


def test_windows_npu_query_that_fails_is_not_reported_as_none():
    class Broken(FixtureWindowsDiscovery):
        def _powershell_json(self, expression: str) -> object:
            return None if "ComputeAccelerator" in expression else super()._powershell_json(expression)

    vessel = Broken("desk", "Desk").discover()

    assert vessel.resources[0].metadata["npu_probe"] == "failed"
    assert not [r for r in vessel.resources if r.kind.value == "npu"]


def test_default_ids_are_vessel_qualified_repeatable_and_keep_a_legacy_crosswalk():
    from long_haul.scheduler import Scheduler

    first = FixtureWindowsDiscovery("lab-a", "Lab")
    a = first.discover()
    b = FixtureWindowsDiscovery("lab-b", "Lab").discover()
    assert a == FixtureWindowsDiscovery("lab-a", "Lab").discover()
    assert len(Scheduler([a, b]).resources) == len(a.resources) + len(b.resources)
    assert {r.id for r in a.resources}.isdisjoint({r.id for r in b.resources})
    gpu = next(resource for resource in a.resources if resource.id.endswith("-G0"))
    assert gpu.metadata["resource_identity"] == {
        "version": 2, "vessel_id": "lab-a", "legacy_id": "LAB-G0",
    }
    assert "LAB-G0" not in Scheduler([a, b]).resources
